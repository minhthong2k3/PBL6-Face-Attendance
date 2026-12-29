"""Huấn luyện MiniFASNetV2 trên train, chọn mô hình bằng val. Điểm vào là run.py."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import math
import os

os.environ.setdefault("CUBLAS_WORKSPACE_CONFIG", ":4096:8")
import random
import sys
import time
from pathlib import Path

import cv2
import numpy as np
import torch
import torch.nn.functional as F
from torch.utils.data import DataLoader, Sampler

from .data import PADManifestDataset
from model.model import build_model
from .metrics import select_operating_point

VARIANT = "baseline"
ROOT = Path(__file__).resolve().parents[1]
RESULTS = ROOT / "results"


@contextmanager
def gpu_job_lock(root, command):
    path = Path(root).resolve().parent / ".gpu_training.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    stream = path.open("a+b")
    try:
        stream.seek(0, 2)
        if stream.tell() == 0:
            stream.write(b"0")
            stream.flush()
        stream.seek(0)
        try:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise RuntimeError(
                "A clean-package GPU job already holds the shared lock. Do not delete the lock or start a second job."
            ) from exc
        # Keep byte zero locked; adjacent metadata is only diagnostic, not liveness.
        stream.seek(1)
        stream.truncate()
        stream.write(
            json.dumps(
                {
                    "pid": os.getpid(),
                    "started_utc": datetime.now(timezone.utc).isoformat(),
                    "command": command,
                }
            ).encode()
        )
        stream.flush()
        yield
    finally:
        # Closing releases the OS lock even after exceptions or process death.
        stream.close()


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def save_json(path, value):
    path = Path(path)
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(json.dumps(value, indent=2, ensure_ascii=False, allow_nan=False), encoding="utf-8")
    os.replace(temp, path)


def save_checkpoint(path, value):
    path = Path(path)
    temp = path.with_suffix(".tmp")
    torch.save(value, temp)
    os.replace(temp, path)


def training_source_hashes(project):
    # Liệt kê đúng các thư mục mã nguồn, tránh duyệt nửa triệu ảnh trong dataset.
    return {
        path.relative_to(project).as_posix(): sha256(path)
        for directory in (project, project / "training", project / "model", project / "preprocessing")
        for path in sorted(directory.glob("*.py"))
    }


def worker_init(_):
    cv2.setNumThreads(0)
    torch.set_num_threads(1)


class EpochSampler(Sampler):
    def __init__(self, size, seed):
        self.size, self.seed, self.epoch, self.skip = size, seed, 0, 0

    def __iter__(self):
        indices = np.random.default_rng(
            np.random.SeedSequence([self.seed, self.epoch, 781])
        ).permutation(self.size)
        return iter(indices[self.skip :].tolist())

    def __len__(self):
        return max(0, self.size - self.skip)


def environment():
    return {
        "python": sys.version,
        "executable": sys.executable,
        "torch": torch.__version__,
        "opencv": cv2.__version__,
        "numpy": np.__version__,
        "cuda": torch.version.cuda,
        "gpu": torch.cuda.get_device_name(0) if torch.cuda.is_available() else None,
        "deterministic": True,
        "precision": "fp32",
    }


def local_dataset_root(project, config):
    """Đường dẫn tương đối tính từ thư mục chứa config.json của mô hình."""
    path = Path(project) / config["dataset"]
    if path.is_symlink() or path.is_junction() or not path.is_dir():
        raise ValueError(f"Dataset folder unavailable or linked: {path}")
    return path.resolve(strict=True)


def validate_resume_contract(
    ck, config, config_hash, variant, phase, source_hashes, manifest_hashes, current_environment
):
    for key, expected in (
        ("config_sha256", config_hash),
        ("config", config),
        ("variant", variant),
        ("phase", phase),
        ("source_hashes", source_hashes),
        ("dataset_id", config["dataset_id"]),
        ("manifest_hashes", manifest_hashes),
    ):
        if ck.get(key) != expected:
            raise ValueError(f"Resume mismatch: {key}")
    # Executable location can change when an identical environment is recreated;
    # numerical/runtime versions and device may not change silently.
    saved_environment = ck.get("environment", {})
    for key, value in current_environment.items():
        if key != "executable" and saved_environment.get(key) != value:
            raise ValueError(f"Resume environment mismatch: {key}")
    next_epoch, next_batch = ck.get("next_epoch"), ck.get("next_batch")
    if (
        not isinstance(next_epoch, int)
        or not isinstance(next_batch, int)
        or not 0 <= next_epoch <= config["max_epochs"]
        or next_batch < 0
        or len(ck.get("history", [])) != next_epoch
        or (next_epoch == config["max_epochs"] and next_batch != 0)
    ):
        raise ValueError("Resume epoch/batch/history state mismatch")
    if ck.get("scheduler") != {"kind": "epoch_warmup_cosine", "next_epoch": next_epoch}:
        raise ValueError("Resume scheduler state mismatch")


def stopping_boundary_reached(history, bad_epochs, config):
    """Complete interrupted finalization without accidentally adding an epoch."""
    return bool(history) and (
        len(history) >= config["max_epochs"]
        or (len(history) >= config["minimum_epochs"] and bad_epochs >= config["patience"])
    )


def lr_for(epoch, config):
    warmup = config["warmup_epochs"]
    if epoch < warmup:
        return config["learning_rate"] * (epoch + 1) / warmup
    progress = (epoch - warmup) / max(1, config["max_epochs"] - warmup - 1)
    return config["learning_rate"] * (0.01 + 0.99 * 0.5 * (1 + math.cos(math.pi * progress)))


def empty_accumulator():
    return {
        "weighted_ce_sum": 0.0,
        "weight_sum": 0.0,
        "ft_sum": 0.0,
        "correct": 0,
        "samples": 0,
        "seconds": 0.0,
    }


def accumulate(acc, logits, labels, ce_each, mse_each, weights, elapsed):
    acc["weighted_ce_sum"] += ce_each.detach().sum().item()
    acc["weight_sum"] += weights[labels].sum().item()
    acc["ft_sum"] += mse_each.detach().sum().item()
    acc["correct"] += (logits.detach().argmax(1) == labels).sum().item()
    acc["samples"] += labels.numel()
    acc["seconds"] += elapsed


def loss_summary(acc, config):
    ce = acc["weighted_ce_sum"] / max(acc["weight_sum"], 1e-12)
    ft = acc["ft_sum"] / max(acc["samples"], 1)
    return {
        **acc,
        "ce": ce,
        "fourier_mse": ft,
        "loss": config["classification_loss_weight"] * ce + config["fourier_loss_weight"] * ft,
        "classification_accuracy_secondary": acc["correct"] / max(acc["samples"], 1),
    }


@torch.inference_mode()
def validate(model, loader, weights, config):
    model.eval()
    accumulator = empty_accumulator()
    labels_all, scores_all, indices_all = [], [], []
    begin = time.perf_counter()
    for batch in loader:
        x = batch["image"].cuda(non_blocking=True)
        labels = batch["target"].cuda(non_blocking=True)
        target_ft = batch["ft_target"].cuda(non_blocking=True)
        logits, ft = model.forward_with_aux(x)
        ce = F.cross_entropy(logits, labels, weight=weights, reduction="none")
        mse = F.mse_loss(ft, target_ft, reduction="none").flatten(1).mean(1)
        if not torch.isfinite(logits).all() or not torch.isfinite(mse).all():
            raise FloatingPointError("Nonfinite validation output")
        accumulate(accumulator, logits, labels, ce, mse, weights, 0)
        labels_all.append(labels.cpu().numpy())
        scores_all.append(logits.softmax(1)[:, 1].cpu().numpy())
        indices_all.append(batch["index"].numpy())
    if not labels_all:
        raise ValueError("Validation is empty")
    accumulator["seconds"] = time.perf_counter() - begin
    labels = np.concatenate(labels_all)
    scores = np.concatenate(scores_all)
    return (
        loss_summary(accumulator, config),
        select_operating_point(labels, scores, config["target_apcer"]),
        {"labels": labels, "scores": scores, "indices": np.concatenate(indices_all)},
    )


def _run(args):
    project = ROOT
    config_path = Path(args.config).resolve()
    config = json.loads(config_path.read_text(encoding="utf-8-sig"))
    config_hash = sha256(config_path)
    dataset_root = local_dataset_root(project, config)
    ready = json.loads((dataset_root / "DATASET_READY.json").read_text(encoding="utf-8-sig"))
    if (
        ready["status"] != "DERIVED_DATA_INTEGRITY_PASS"
        or ready["derived_dataset_id"] != config["dataset_id"]
    ):
        raise ValueError("Dataset gate mismatch")
    preflight = json.loads((RESULTS / "prepared.json").read_text(encoding="utf-8"))
    if (
        preflight.get("status") != "PASS"
        or preflight.get("dataset_id") != config["dataset_id"]
        or preflight.get("config_sha256") != config_hash
    ):
        raise ValueError("Check config.json and run prepare first")
    if not torch.cuda.is_available():
        raise RuntimeError("CUDA unavailable; refusing accidental full CPU training")
    if config["precision"] != "fp32":
        raise ValueError("This locked trainer implements FP32")
    torch.set_num_threads(4)
    cv2.setNumThreads(0)
    torch.backends.cudnn.benchmark = False
    torch.backends.cudnn.deterministic = True
    torch.use_deterministic_algorithms(True)
    torch.backends.cuda.matmul.allow_tf32 = False
    torch.backends.cudnn.allow_tf32 = False
    seed = int(config["seed"])
    random.seed(seed)
    np.random.seed(seed)
    torch.manual_seed(seed)
    torch.cuda.manual_seed_all(seed)
    run_dir = Path(args.output).resolve()
    checkpoint_dir = RESULTS / "checkpoints" / run_dir.name
    if run_dir.parent != RESULTS / "logs" or checkpoint_dir.resolve() != checkpoint_dir:
        raise ValueError("Invalid output path. Start training with run.py.")
    if (run_dir.exists() or checkpoint_dir.exists()) and not args.resume:
        raise FileExistsError(f"Use another run ID or run.py resume: {run_dir}")
    if args.resume and (not run_dir.is_dir() or not (checkpoint_dir / "last.pt").is_file()):
        raise FileNotFoundError(f"No checkpoint to resume in {checkpoint_dir}")
    print("Loading train and validation manifests...", flush=True)
    train_data = PADManifestDataset(dataset_root, "train", seed=seed, augment=True)
    val_data = PADManifestDataset(dataset_root, "val", seed=seed, augment=False)
    if (
        len(train_data) != ready["splits"]["train"]["images"]
        or len(val_data) != ready["splits"]["val"]["images"]
    ):
        raise ValueError("Unexpected split lengths")
    class_counts = np.bincount(train_data.labels, minlength=2)
    weights = torch.tensor(len(train_data) / (2 * class_counts), dtype=torch.float32, device="cuda")
    sampler = EpochSampler(len(train_data), seed)
    loader_generator = torch.Generator().manual_seed(seed + 618)
    loader_args = dict(
        batch_size=config["batch_size"],
        num_workers=config["workers"],
        pin_memory=True,
        worker_init_fn=worker_init,
        persistent_workers=config["workers"] > 0,
        generator=loader_generator,
    )
    train_loader = DataLoader(train_data, sampler=sampler, **loader_args)
    val_loader = DataLoader(val_data, shuffle=False, **loader_args)
    model = build_model(seed=seed).cuda()
    optimizer = torch.optim.SGD(
        model.parameters(),
        lr=config["learning_rate"],
        momentum=config["momentum"],
        weight_decay=config["weight_decay"],
    )
    start_epoch, start_batch, accumulator, best_key, best_epoch, bad_epochs = (
        0,
        0,
        empty_accumulator(),
        None,
        0,
        0,
    )
    elapsed_prior = 0.0
    history = []
    source_hashes = training_source_hashes(project)
    manifest_hashes = {s: sha256(dataset_root / "manifests" / f"{s}.csv") for s in ("train", "val")}
    current_environment = environment()
    if preflight.get("source_hashes") != source_hashes:
        raise ValueError("Training code changed after preflight")
    if any(preflight["manifest_sha256"][key] != digest for key, digest in manifest_hashes.items()):
        raise ValueError("Manifest changed after prepare")
    initial = {k: v.detach().cpu().clone() for k, v in model.state_dict().items()}
    if args.resume:
        ck = torch.load(checkpoint_dir / "last.pt", map_location="cpu", weights_only=False)
        validate_resume_contract(
            ck, config, config_hash, VARIANT, "full", source_hashes, manifest_hashes, current_environment
        )
        if (run_dir / "summary.json").exists():
            raise ValueError("Run already completed; resume is not extra epochs. Use a new run ID.")
        # Khi đã kiểm tra checkpoint và giữ khóa GPU, resume mới được gỡ cờ dừng.
        (run_dir / "STOP_REQUESTED").unlink(missing_ok=True)
        model.load_state_dict(ck["model_state_dict"])
        optimizer.load_state_dict(ck["optimizer_state_dict"])
        start_epoch, start_batch = ck["next_epoch"], ck["next_batch"]
        if start_batch > math.ceil(len(train_data) / config["batch_size"]):
            raise ValueError("Resume batch position exceeds full epoch")
        accumulator, best_key, best_epoch, bad_epochs = (
            ck["train_accumulator"],
            ck["best_key"],
            ck["best_epoch"],
            ck["bad_epochs"],
        )
        history, elapsed_prior = ck["history"], ck["elapsed_seconds"]
        random.setstate(ck["rng"]["python"])
        np.random.set_state(ck["rng"]["numpy"])
        torch.set_rng_state(ck["rng"]["torch"])
        torch.cuda.set_rng_state_all(ck["rng"]["cuda"])
        loader_generator.set_state(ck["rng"]["loader"])
    else:
        run_dir.mkdir(parents=True, exist_ok=False)
        checkpoint_dir.mkdir(parents=True, exist_ok=False)
        save_checkpoint(
            checkpoint_dir / "initial.pt",
            {
                "model_state_dict": initial,
                "variant": VARIANT,
                "seed": seed,
                "phase": "untrained",
                "config": config,
            },
        )
    del initial
    begin = time.perf_counter()
    save_json(
        run_dir / "run_config.json",
        {
            "config": config,
            "config_sha256": config_hash,
            "variant": VARIANT,
            "phase": "full",
            "environment": current_environment,
            "source_hashes": source_hashes,
            "class_counts": class_counts.tolist(),
            "class_weights": weights.cpu().tolist(),
            "test_read": False,
            "manifest_hashes": manifest_hashes,
        },
    )

    def checkpoint(next_epoch, next_batch, acc, status):
        return {
            "schema_version": 1,
            "model_state_dict": model.state_dict(),
            "optimizer_state_dict": optimizer.state_dict(),
            "config": config,
            "config_sha256": config_hash,
            "variant": VARIANT,
            "seed": seed,
            "phase": "full",
            "source_hashes": source_hashes,
            "epoch": len(history),
            "next_epoch": next_epoch,
            "next_batch": next_batch,
            "dataset_id": config["dataset_id"],
            "manifest_hashes": manifest_hashes,
            "environment": current_environment,
            "train_accumulator": acc,
            "best_key": best_key,
            "best_epoch": best_epoch,
            "bad_epochs": bad_epochs,
            "history": history,
            "status": status,
            "elapsed_seconds": elapsed_prior + time.perf_counter() - begin,
            "scheduler": {"kind": "epoch_warmup_cosine", "next_epoch": next_epoch},
            "rng": {
                "python": random.getstate(),
                "numpy": np.random.get_state(),
                "torch": torch.get_rng_state(),
                "cuda": torch.cuda.get_rng_state_all(),
                "loader": loader_generator.get_state(),
            },
        }

    max_epochs = config["max_epochs"]
    if start_batch == 0 and stopping_boundary_reached(history, bad_epochs, config):
        max_epochs = start_epoch
    for epoch in range(start_epoch, max_epochs):
        # Xáo trộn theo seed và epoch. Khi chạy tiếp, bỏ qua các lô đã xử lý.
        if source_hashes != training_source_hashes(project) or config_hash != sha256(config_path):
            raise ValueError("Training code or configuration changed during this run")
        train_data.set_epoch(epoch)
        sampler.epoch, sampler.skip = epoch, min(len(train_data), start_batch * config["batch_size"])
        lr = lr_for(epoch, config)
        for group in optimizer.param_groups:
            group["lr"] = lr
        model.train()
        step = start_batch
        last_batch_finished = time.perf_counter()
        for batch in train_loader:
            x = batch["image"].cuda(non_blocking=True)
            labels = batch["target"].cuda(non_blocking=True)
            target_ft = batch["ft_target"].cuda(non_blocking=True)
            optimizer.zero_grad(set_to_none=True)
            logits, ft = model.forward_with_aux(x)
            ce_each = F.cross_entropy(logits, labels, weight=weights, reduction="none")
            mse_each = F.mse_loss(ft, target_ft, reduction="none").flatten(1).mean(1)
            # Trọng số lớp cân bằng hai nhóm ảnh. Fourier hỗ trợ học chi tiết bề mặt.
            loss = (
                config["classification_loss_weight"] * ce_each.sum() / weights[labels].sum()
                + config["fourier_loss_weight"] * mse_each.mean()
            )
            if not torch.isfinite(loss):
                raise FloatingPointError(f"Nonfinite training loss at epoch={epoch + 1} batch={step}")
            loss.backward()
            grad_norm = torch.nn.utils.clip_grad_norm_(
                model.parameters(), max_norm=float("inf"), error_if_nonfinite=True
            )
            optimizer.step()
            torch.cuda.synchronize()
            accumulate(
                accumulator,
                logits,
                labels,
                ce_each,
                mse_each,
                weights,
                time.perf_counter() - last_batch_finished,
            )
            last_batch_finished = time.perf_counter()
            step += 1
            if step % 50 == 0 or step == 1:
                progress = {
                    "status": "TRAINING",
                    "phase": "full",
                    "variant": VARIANT,
                    "epoch": epoch + 1,
                    "batch": step,
                    "batches_per_full_epoch": math.ceil(len(train_data) / config["batch_size"]),
                    "samples_seen_this_epoch": accumulator["samples"],
                    "lr": lr,
                    "loss": loss.item(),
                    "gradient_norm": grad_norm.item(),
                    "elapsed_seconds": elapsed_prior + time.perf_counter() - begin,
                    "gpu_peak_bytes": torch.cuda.max_memory_allocated(),
                }
                save_json(run_dir / "progress.json", progress)
                print(json.dumps(progress), flush=True)
            requested_stop = (run_dir / "STOP_REQUESTED").exists()
            if step % config["checkpoint_every_steps"] == 0 or requested_stop:
                save_checkpoint(checkpoint_dir / "last.pt", checkpoint(epoch, step, accumulator, "RUNNING"))
            if requested_stop:
                save_json(
                    run_dir / "progress.json",
                    {"status": "STOPPED_AT_CHECKPOINT", "epoch": epoch + 1, "next_batch": step},
                )
                print("STOPPED_AT_CHECKPOINT", checkpoint_dir / "last.pt", flush=True)
                return 2
        train_summary = loss_summary(accumulator, config)
        if train_summary["samples"] != len(train_data):
            raise ValueError("Full epoch did not visit all train samples")
        val_summary, metrics, predictions = validate(model, val_loader, weights, config)
        # Ưu tiên BPCER nhỏ, nếu bằng nhau chọn AUC lớn hơn rồi CE nhỏ hơn.
        candidate_key = (metrics["bpcer"], -metrics["auc"], val_summary["ce"])
        improved = best_key is None or candidate_key < tuple(best_key)
        if improved:
            best_key, best_epoch, bad_epochs = candidate_key, epoch + 1, 0
        else:
            bad_epochs += 1
        record = {
            "epoch": epoch + 1,
            "lr": lr,
            "train": train_summary,
            "val": val_summary,
            "validation_operating_point": metrics,
            "is_best": improved,
            "best_epoch": best_epoch,
            "elapsed_seconds": elapsed_prior + time.perf_counter() - begin,
        }
        history.append(record)
        save_json(run_dir / "history.json", history)
        if improved:
            save_checkpoint(
                checkpoint_dir / "best.pt", checkpoint(epoch + 1, 0, empty_accumulator(), "BEST_VALIDATION")
            )
            np.savez_compressed(run_dir / "best_val_scores.npz", **predictions)
        save_checkpoint(
            checkpoint_dir / "last.pt", checkpoint(epoch + 1, 0, empty_accumulator(), "EPOCH_COMPLETE")
        )
        save_json(run_dir / "progress.json", {"status": "EPOCH_COMPLETE", "variant": VARIANT, **record})
        print(
            json.dumps(
                {
                    "status": "EPOCH_COMPLETE",
                    "variant": VARIANT,
                    "epoch": epoch + 1,
                    "val_bpcer": metrics["bpcer"],
                    "val_auc": metrics["auc"],
                    "best_epoch": best_epoch,
                    "elapsed_seconds": record["elapsed_seconds"],
                }
            ),
            flush=True,
        )
        start_batch, accumulator = 0, empty_accumulator()
        if epoch + 1 >= config["minimum_epochs"] and bad_epochs >= config["patience"]:
            break
    status = "TRAINING_COMPLETE"
    summary = {
        "status": status,
        "variant": VARIANT,
        "phase": "full",
        "seed": seed,
        "epochs_completed": len(history),
        "best_epoch": best_epoch,
        "best_key": best_key,
        "elapsed_seconds": elapsed_prior + time.perf_counter() - begin,
        "best_checkpoint_sha256": sha256(checkpoint_dir / "best.pt"),
        "dataset_id": config["dataset_id"],
        "full_train_samples_per_epoch": len(train_data),
        "full_val_samples": len(val_data),
        "batch_limited": False,
        "test_read": False,
        "precision": "fp32",
        "gpu_peak_bytes": torch.cuda.max_memory_allocated(),
    }
    save_json(run_dir / "summary.json", summary)
    save_json(run_dir / "progress.json", summary)
    print(json.dumps(summary), flush=True)
    return 0


def run(args):
    """Mỗi lần chỉ cho một tiến trình huấn luyện của bộ này dùng GPU."""
    with gpu_job_lock(ROOT, sys.argv):
        return _run(args)


if __name__ == "__main__":
    print("Start with: python -B run.py --help")

"""Dense scratch training followed by pruning and frozen-self-teacher KD."""

import json
import math
import torch
from torch import nn
from torch.nn import functional as F
from torch.utils.data import DataLoader, Subset
from model.common import read_json, require, sha256, environment
from model.core import backbone, seed_all, restore_rng, state_digest, batches_for_epoch, learning_rate, atomic_json
from .data import WebFaceDataset
from .evaluation import classification_validation, verification_validation
from model.vendor.yakhyo.metrics import MarginCosineProduct
from model.pruning import prune_student, replay_structure, model_cost
from preprocessing.prepare import prepared
from .runtime import output_root, source_lock, run_path, checkpoint_path, gpu_lock, save, status, process_info


def build_optimizer(model, head, cfg, recovery=False):
    params = (
        [
            {"params": model.parameters(), "lr": cfg["recovery"]["backbone_lr"]},
            {"params": head.parameters(), "lr": cfg["recovery"]["head_lr"]},
        ]
        if recovery
        else list(model.parameters()) + list(head.parameters())
    )
    return torch.optim.SGD(
        params, lr=cfg["peak_lr"], momentum=cfg["momentum"], weight_decay=cfg["weight_decay"]
    )


def train_step(model, teacher, head, optimizer, images, labels, cfg):
    model.train()
    head.train()
    if teacher is not None:
        for layer in model.modules():
            if isinstance(layer, nn.modules.batchnorm._BatchNorm):
                layer.eval()
        teacher.eval()
    optimizer.zero_grad(set_to_none=True)
    # Ảnh RGB 112×112 đi qua MobileNetV2 thành một vectơ 512 số cho mỗi người.
    features = model(images)
    ce = F.cross_entropy(head(features, labels), labels)
    kd = features.new_zeros(())
    if teacher is not None:
        with torch.no_grad():
            target = teacher(images)
        # Student học hướng của vectơ teacher. Chỉ trọng số student và đầu phân loại được cập nhật.
        kd = (1 - F.cosine_similarity(features, target, dim=1)).clamp_min(0).mean()
    loss = ce + cfg["recovery"]["distill_weight"] * kd
    require(torch.isfinite(loss).item(), "Nonfinite loss")
    loss.backward()
    torch.nn.utils.clip_grad_norm_(
        list(model.parameters()) + list(head.parameters()), cfg["gradient_clip"], error_if_nonfinite=True
    )
    if teacher is not None:
        require(all(p.grad is None for p in teacher.parameters()), "Frozen teacher received gradients")
    with torch.no_grad():
        cosine = F.linear(F.normalize(features), F.normalize(head.weight))
        correct = (cosine.argmax(1) == labels).sum().item()
    optimizer.step()
    return dict(loss=float(loss.detach()), ce=float(ce.detach()), kd=float(kd.detach()), correct=correct)


@torch.no_grad()
def holdout_kd(student, teacher, dataset, rows, indices, workers):
    if teacher is None:
        return 0.0
    student.eval()
    teacher.eval()
    loader = DataLoader(
        Subset(WebFaceDataset(dataset, rows), indices),
        batch_size=128,
        num_workers=workers,
        generator=torch.Generator().manual_seed(817),
        shuffle=False,
    )
    total = 0
    loss = 0.0
    for images, _ in loader:
        images = images.cuda()
        loss += float(
            (1 - F.cosine_similarity(student(images), teacher(images), dim=1)).clamp_min(0).sum()
        )
        total += len(images)
    return loss / total


def verified_best(root, run, stage):
    folder = run / stage
    complete = read_json(folder / "complete.json")
    path = checkpoint_path(root, run.name, stage) / "best.pt"
    require(sha256(path) == complete["best_sha256"], "Selected checkpoint changed")
    payload = torch.load(path, map_location="cpu", weights_only=True)
    require(payload["schema"] == 2 and payload["provenance"]["stage"] == stage, "Wrong checkpoint stage")
    original = payload["provenance"]["code"]
    current = source_lock(root)
    if original != current:
        # Hai checkpoint lưu trữ đã được huấn luyện trước khi đổi đường dẫn đóng gói.
        # Đối chiếu mã băm của cả hai phiên bản và của chính checkpoint được chọn.
        record = run / "source_digests.json"
        require(record.is_file(), "Training source/config changed")
        digests = read_json(record)
        require(
            digests["checkpoints"][stage] == complete["best_sha256"]
            and original == digests["original"] and current == digests["portable"],
            "Training source/config changed",
        )
    return payload, complete


def train(root, name, resume=False, recovery=False):
    require(torch.cuda.is_available(), "CUDA required for real training. No silent CPU fallback.")
    cfg, dataset, rows, val, protocol, classes = prepared(root)
    require(
        cfg["batch_size"] >= 2 and cfg["epochs"] > cfg["lr_warmup_epochs"] and cfg["workers"] >= 0,
        "Invalid config",
    )
    torch.set_num_threads(cfg["cpu_threads"])
    seed_all(cfg["seed"] + (1 if recovery else 0))
    run = run_path(root, name)
    stage = "recovery" if recovery else "scratch"
    folder = run / stage
    checkpoints = checkpoint_path(root, name, stage)
    with gpu_lock(root, f"{stage}:{name}"):
        if recovery:
            require(
                (run / "scratch" / "complete.json").is_file(), "Run train to completion before optimize"
            )
        if resume:
            require(
                folder.is_dir() and (checkpoints / "last.pt").is_file(),
                "No resumable last.pt. Do not start from zero.",
            )
            require(
                not (folder / "complete.json").exists(),
                "Stage already complete; use export, not resume",
            )
        else:
            require(not folder.exists() and not checkpoints.exists(),
                    "This run already exists. Use --resume or a new --run name.")
            folder.mkdir(parents=True, exist_ok=False)
            checkpoints.mkdir(parents=True, exist_ok=False)

        atomic_json(folder / "process.json", process_info())
        teacher = None
        teacher_hash = None
        manifest = None
        baseline = None
        model = backbone()
        head = MarginCosineProduct(512, classes, s=cfg["scale"], m=cfg["margin"])
        if recovery:
            dense, done = verified_best(root, run, "scratch")
            teacher = backbone()
            teacher.load_state_dict(dense["model"], strict=True)
            teacher.eval().requires_grad_(False)
            teacher_hash = state_digest(teacher)
            head.load_state_dict(dense["head"], strict=True)
            baseline = dense["history"][-1]["verification"]
            if resume:
                previous = torch.load(checkpoints / "last.pt", map_location="cpu", weights_only=True)
                manifest = previous["pruning_manifest"]
                model = replay_structure(model, manifest)
            else:
                model, manifest = prune_student(
                    teacher, cfg["recovery"]["pruning_fraction"], cfg["recovery"]["round_to"]
                )
                costs = dict(dense=model_cost(teacher), pruned=model_cost(model))
                require(
                    costs["pruned"]["parameters"] < costs["dense"]["parameters"]
                    and costs["pruned"]["macs_per_face_112"] < costs["dense"]["macs_per_face_112"],
                    "Pruning did not reduce architecture",
                )
                atomic_json(folder / "pruning_manifest.json", manifest)
                atomic_json(folder / "costs.json", costs)
            teacher = teacher.cuda()
        model = model.cuda()
        head = head.cuda()
        optimizer = build_optimizer(model, head, cfg, recovery)
        provenance = dict(
            stage=stage,
            run=name,
            code=source_lock(root),
            config=cfg,
            protocol_sha256=sha256(output_root(root) / "data_metadata/protocol.json"),
            teacher_digest=teacher_hash,
            environment=environment(),
        )
        progress = dict(
            epoch=0,
            next_batch=0,
            global_step=0,
            images_seen=0,
            samples=0,
            sums=dict(loss=0.0, ce=0.0, kd=0.0, correct=0.0),
            best_key=None,
            best_epoch=None,
        )
        history = []
        if resume:
            previous = torch.load(checkpoints / "last.pt", map_location="cpu", weights_only=True)
            require(
                previous["schema"] == 2 and previous["provenance"] == provenance,
                "Resume mismatch in source/config/data/environment/teacher",
            )
            model.load_state_dict(previous["model"], strict=True)
            head.load_state_dict(previous["head"], strict=True)
            optimizer.load_state_dict(previous["optimizer"])
            restore_rng(previous["rng"])
            progress = previous["progress"]
            history = previous["history"]
            (folder / "STOP_REQUESTED").unlink(missing_ok=True)
        else:
            save(checkpoints / "last.pt", model, head, optimizer, progress, provenance, history, manifest)
            atomic_json(
                folder / "initialization.json",
                dict(
                    pretrained_loaded=False,
                    stage=stage,
                    initialized_from="selected scratch teacher then structural pruning"
                    if recovery
                    else "random weights",
                    initial_model_digest=state_digest(model),
                    classes=classes,
                ),
            )
        epochs = cfg["recovery"]["epochs"] if recovery else cfg["epochs"]
        try:
            for epoch in range(progress["epoch"], epochs):
                require(source_lock(root) == provenance["code"], "Source changed while training")
                batches = batches_for_epoch(
                    len(protocol["fit_indices"]), cfg["batch_size"], cfg["seed"], epoch
                )
                start = progress["next_batch"]
                data = Subset(
                    WebFaceDataset(dataset, rows, flip_seed=cfg["seed"] + epoch), protocol["fit_indices"]
                )
                loader = DataLoader(
                    data,
                    batch_sampler=batches[start:],
                    num_workers=cfg["workers"],
                    pin_memory=True,
                    generator=torch.Generator().manual_seed(cfg["seed"] + epoch),
                )
                status(folder, "TRAINING", epoch=epoch + 1, epochs=epochs, next_batch=start)
                for batch, (images, labels) in enumerate(loader, start):
                    if recovery:
                        f = cfg["recovery"]["final_lr_fraction"]
                        scale = f + (1 - f) * 0.5 * (
                            1 + math.cos(math.pi * (epoch + batch / len(batches)) / epochs)
                        )
                        for group, key in zip(optimizer.param_groups, ("backbone_lr", "head_lr")):
                            group["lr"] = cfg["recovery"][key] * scale
                    else:
                        for group in optimizer.param_groups:
                            group["lr"] = learning_rate(cfg, epoch, batch, len(batches))
                    metrics = train_step(
                        model,
                        teacher,
                        head,
                        optimizer,
                        images.cuda(non_blocking=True),
                        labels.cuda(non_blocking=True),
                        cfg,
                    )
                    n = len(images)
                    for key in ("loss", "ce", "kd"):
                        progress["sums"][key] += metrics[key] * n
                    progress["sums"]["correct"] += metrics["correct"]
                    progress.update(
                        next_batch=batch + 1,
                        samples=progress["samples"] + n,
                        global_step=progress["global_step"] + 1,
                        images_seen=progress["images_seen"] + n,
                    )
                    if progress["global_step"] % cfg["log_batches"] == 0:
                        record = dict(
                            stage=stage,
                            epoch=epoch + 1,
                            batch=batch + 1,
                            batches=len(batches),
                            global_step=progress["global_step"],
                            loss=metrics,
                            lr=[g["lr"] for g in optimizer.param_groups],
                        )
                        with (folder / "steps.jsonl").open("a", encoding="utf-8") as h:
                            h.write(json.dumps(record) + "\n")
                        print(json.dumps(record), flush=True)
                        status(folder, "TRAINING", **{k: v for k, v in record.items() if k != "stage"})
                    if progress["global_step"] % cfg["checkpoint_batches"] == 0:
                        save(
                            checkpoints / "last.pt",
                            model,
                            head,
                            optimizer,
                            progress,
                            provenance,
                            history,
                            manifest,
                        )
                    if (folder / "STOP_REQUESTED").exists():
                        save(
                            checkpoints / "last.pt",
                            model,
                            head,
                            optimizer,
                            progress,
                            provenance,
                            history,
                            manifest,
                        )
                        status(folder, "STOPPED_RESUMABLE")
                        print("STOPPED_RESUMABLE", checkpoints / "last.pt", flush=True)
                        return False
                require(progress["samples"] == len(protocol["fit_indices"]), "Incomplete epoch")
                status(folder, "VALIDATING_SELECTION", epoch=epoch + 1)
                cv = classification_validation(
                    model,
                    head,
                    dataset,
                    rows,
                    protocol["classification_holdout_indices"],
                    cfg["workers"],
                    "cuda",
                )
                kd = holdout_kd(
                    model,
                    teacher,
                    dataset,
                    rows,
                    protocol["classification_holdout_indices"],
                    cfg["workers"],
                )
                verification, _, _ = verification_validation(
                    model, dataset, val, protocol, "selection", cfg["workers"], "cuda"
                )
                if teacher is not None:
                    require(state_digest(teacher) == teacher_hash, "Teacher changed")
                # Chọn TAR cao nhất, ưu tiên EER thấp và AUC cao nếu hòa.
                key = [verification["tar_far_01"], -verification["eer"], verification["auc"]]
                if progress["best_key"] is None or key > progress["best_key"]:
                    progress.update(best_key=key, best_epoch=epoch + 1)
                report = dict(
                    epoch=epoch + 1,
                    train={k: v / progress["samples"] for k, v in progress["sums"].items()},
                    class_validation=cv,
                    holdout_kd=kd,
                    holdout_total_loss=cv["loss"] + cfg["recovery"]["distill_weight"] * kd,
                    verification=verification,
                    images=progress["samples"],
                )
                report["train"]["accuracy_zero_margin"] = report["train"].pop("correct")
                history.append(report)
                progress.update(
                    epoch=epoch + 1,
                    next_batch=0,
                    samples=0,
                    sums=dict(loss=0.0, ce=0.0, kd=0.0, correct=0.0),
                )
                # Immutable epoch checkpoint contains its metrics; recoverable if interruption follows.
                save(
                    checkpoints / f"epoch_{epoch + 1:03d}.pt",
                    model,
                    head,
                    optimizer,
                    progress,
                    provenance,
                    history,
                    manifest,
                )
                save(checkpoints / "last.pt", model, head, optimizer, progress, provenance, history, manifest)
                atomic_json(folder / "history.json", history)
                print(json.dumps(dict(epoch_completed=epoch + 1, selection=verification)), flush=True)
            best_path = checkpoints / f"epoch_{progress['best_epoch']:03d}.pt"
            selected = torch.load(best_path, map_location="cpu", weights_only=True)
            model.load_state_dict(selected["model"], strict=True)
            head.load_state_dict(selected["head"], strict=True)
            # Copy checkpoint bytes, preserving the selected optimizer/RNG state exactly.
            import shutil

            shutil.copyfile(best_path, checkpoints / "best.pt")
            complete = dict(
                status="TRAINING_COMPLETE_EXPORT_PENDING",
                epochs=progress["epoch"],
                best_epoch=progress["best_epoch"],
                best_key=progress["best_key"],
                best_sha256=sha256(checkpoints / "best.pt"),
                test_evaluated=False,
                pi4_measured=False,
                attendance_allowed=False,
            )
            if recovery:
                drop = baseline["tar_far_01"] - progress["best_key"][0]
                complete.update(
                    selection_tar_drop=drop,
                    quality_gate_pass=drop <= cfg["recovery"]["quality_gate_max_tar_drop"],
                )
            atomic_json(folder / "complete.json", complete)
            status(folder, "COMPLETE", **{k: v for k, v in complete.items() if k != "status"})
            return True  # Chỉ báo hoàn tất khi đã lưu đủ checkpoint và kết quả.
        except BaseException as exc:
            # Only last.pt marks a completed optimizer step; don't snapshot a partially applied step.
            status(folder, "INTERRUPTED_RESUME_LAST", error=repr(exc), last_checkpoint=str((checkpoints / "last.pt").relative_to(root)))
            raise

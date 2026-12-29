"""MiniFASNetV2. Chạy prepare trước train. Dùng stop và resume để tạm dừng và tiếp tục."""

from __future__ import annotations

import argparse
import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent
RESULTS = ROOT / "results"


def run_path(run_id):
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,79}", run_id) or Path(run_id).is_reserved():
        raise ValueError("Choose a run ID like pad_001")
    return RESULTS / "logs" / run_id


def load_config():
    path = ROOT / "config.json"
    cfg = json.loads(path.read_text(encoding="utf-8-sig"))
    if not (1 <= cfg["minimum_epochs"] <= cfg["max_epochs"] and cfg["batch_size"] >= 2):
        raise ValueError("Invalid epoch or batch configuration")
    return path, cfg


def prepare():
    # Bước này chỉ kiểm tra danh sách ảnh và cấu hình, chưa chạy vòng học.
    from training.train import local_dataset_root, training_source_hashes, sha256, save_json, environment
    from training.data import verify_manifest_integrity

    path, cfg = load_config()
    dataset = local_dataset_root(ROOT, cfg)
    info = verify_manifest_integrity(dataset)
    if info["dataset_id"] != cfg["dataset_id"]:
        raise ValueError("Dataset identity mismatch")
    for split in ("train", "val"):
        if not (dataset / split).is_dir():
            raise FileNotFoundError(dataset / split)
    env = environment()
    if not env["gpu"]:
        raise RuntimeError("CUDA unavailable. Check your VS Code interpreter.")
    result = {
        "status": "PASS",
        "dataset_id": info["dataset_id"],
        "dataset": str(dataset),
        "config_sha256": sha256(path),
        "source_hashes": training_source_hashes(ROOT),
        "manifest_sha256": info["manifest_sha256"],
        "splits": info["recipe"]["splits"],
        "scope": "metadata and manifests",
        "environment": env,
        "training_started": False,
    }
    RESULTS.mkdir(parents=True, exist_ok=True)
    save_json(RESULTS / "prepared.json", result)
    counts = result["splits"]
    print(
        f"PASS | MiniFASNetV2 | {env['gpu']} | train {counts['train']['images']} | val {counts['val']['images']}"
    )


def train_one(run_id, resume=False):
    from training.train import run

    config, _ = load_config()
    destination = run_path(run_id)
    checkpoints = RESULTS / "checkpoints" / run_id
    if (destination.exists() or checkpoints.exists()) and not resume:
        raise FileExistsError(f"Run already exists. Resume it or use another ID: {destination}")
    if resume and (destination / "summary.json").exists():
        raise ValueError("Run already completed. Choose a new ID to start over.")
    if not (RESULTS / "prepared.json").exists():
        raise RuntimeError("First run: python -B run.py prepare")
    print(f"MiniFASNetV2 | {destination}", flush=True)
    code = run(argparse.Namespace(config=config, output=destination, resume=resume))
    if code == 2:  # Dừng chủ động đã lưu last.pt.
        return
    print("Training finished. Selected checkpoint:", checkpoints / "best.pt")


def stop(run_id):
    # Gửi yêu cầu từ terminal thứ hai. Tiến trình học tự lưu sau khi xong lô.
    destination = run_path(run_id)
    if not destination.is_dir() or (destination / "summary.json").exists():
        raise ValueError("No unfinished run with this ID. Wait for the first batch.")
    (destination / "STOP_REQUESTED").touch()
    print("Stop requested. Wait for STOPPED_AT_CHECKPOINT in the training terminal.")


def load_selected_checkpoint(path):
    """Require a completed run's selected best; a running last.pt is not final."""
    import torch
    from training.train import sha256, training_source_hashes

    path = Path(path).resolve(strict=True)
    summary = json.loads((path / "summary.json").read_text(encoding="utf-8"))
    checkpoint = RESULTS / "checkpoints" / path.name / "best.pt"
    if (
        summary.get("status") != "TRAINING_COMPLETE"
        or summary.get("batch_limited")
        or sha256(checkpoint) != summary.get("best_checkpoint_sha256")
    ):
        raise ValueError("Export requires a complete full-data hash-matched selected checkpoint")
    # Only load trusted locally produced checkpoints; torch pickle is executable.
    ck = torch.load(checkpoint, map_location="cpu", weights_only=False)
    # Bản đã huấn luyện trong báo cáo dùng bố cục thư mục cũ. Chỉ nhận
    # riêng checkpoint đã xác định theo SHA-256 nếu mã huấn luyện, mô hình
    # và xuất ONNX vẫn khớp. Bản chạy mới đối chiếu toàn bộ tệp như cũ.
    current = training_source_hashes(ROOT)
    original = ck["source_hashes"]
    archived = (
        sha256(checkpoint) == "e2f430460d4e857e2c0e1c994f09249feb3d7f7a86ad3f55051850016e5af762"
        and current["training/data.py"] == original["data.py"]
        and current["training/metrics.py"] == original["metrics.py"]
        and current["model/model.py"] == "372af95da74563cfe249b9df91dcecb2723687d4f4a7a896282b1c04bc5a3620"
        and current["model/backbone.py"] == "9bf229258a68d5cf21d2053b5c7285b954dea30cfb0c01e3aaa3f08763c6d030"
        and current["training/train.py"] == "29387ae11b50624576073ee821bd2ed1408e3de5acf8fe564de8212a1bd3b0ae"
        and current["export_onnx.py"] == "2ca694be10ac3344a4772aa435991a48ee0973af255da07d2e4687da048e02be"
        and current["preprocessing/preprocess.py"] == "5d9e3f6f47940a7c8660e0b7db2fead56f779ffa46f33ec092e9fa654ab7d66d"
    )
    if not archived and original != current:
        raise ValueError("Training source changed. Preserve producing source before export.")
    if ck["variant"] != "baseline" or ck["status"] != "BEST_VALIDATION" or ck["phase"] != "full":
        raise ValueError("Only validation-selected full checkpoint may be exported")
    config_path, cfg = load_config()
    if (
        ck.get("config_sha256") != sha256(config_path)
        or ck.get("config") != cfg
        or ck.get("dataset_id") != cfg["dataset_id"]
        or summary.get("dataset_id") != cfg["dataset_id"]
        or summary.get("best_epoch") != ck.get("epoch")
        or summary.get("variant") != ck.get("variant")
    ):
        raise ValueError("Export selected checkpoint/config/summary provenance mismatch")
    return ck, checkpoint


def export(run_id, output=None):
    from model.model import build_model
    from export_onnx import export_and_verify

    ck, checkpoint = load_selected_checkpoint(run_path(run_id))
    model = build_model(seed=ck["seed"])
    model.load_state_dict(ck["model_state_dict"], strict=True)
    # Không ghi đè mô hình đã nộp. --output trỏ tới một thư mục mới để đối chiếu.
    dest = output.resolve() if output is not None else RESULTS / "onnx" / run_id
    report = export_and_verify(model, dest, checkpoint=checkpoint)
    print(
        json.dumps(
            {
                "onnx": str(dest / report["onnx_path"]),
                "parity_pass": report["parity_pass"],
                "deployment_allowed": False,
                "note": "Threshold remains null; separate calibration and C930e/Pi4 evaluation required.",
            },
            indent=2,
        )
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("prepare", help="Check GPU, configuration and manifests")
    for name in ("train", "stop", "resume", "export"):
        command = commands.add_parser(name)
        command.add_argument("--run-id", required=True)
        if name == "export":
            command.add_argument("--output", type=Path, help="Thư mục mới để xuất lại mà không ghi đè ONNX gốc.")
    args = parser.parse_args()
    if args.command == "prepare":
        prepare()
    elif args.command == "train":
        train_one(args.run_id)
    elif args.command == "stop":
        stop(args.run_id)
    elif args.command == "resume":
        train_one(args.run_id, resume=True)
    elif args.command == "export":
        export(args.run_id, args.output)


if __name__ == "__main__":
    main()

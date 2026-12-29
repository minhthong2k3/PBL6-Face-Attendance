"""Đánh giá các ONNX đã xuất. Chọn ngưỡng trên calibration và cố định nó trước khi test."""
import argparse
import csv
import hashlib
import json
import re
import sys
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

import cv2
import numpy as np
import onnx

HERE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HERE))
from metrics import calibrate, evaluate

PROJECT = HERE.parents[1]
SOURCE = PROJECT / "02_MiniFASNetV2"
PAD = "minifasnetv2"
TARGET = 0.01


def require(ok, message):
    if not ok:
        raise ValueError(message)


def sha(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def read(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def save(path, value):
    with path.open("x", encoding="utf-8") as stream:
        json.dump(value, stream, ensure_ascii=False, allow_nan=False, indent=2)


def fingerprint(paths):
    return {p.relative_to(PROJECT).as_posix(): sha(p) for p in paths}


def check_graph(path, size, outputs):
    graph = onnx.load(str(path), load_external_data=False).graph

    def shape(items):
        return [dim.dim_value for dim in items[0].type.tensor_type.shape.dim] if len(items) == 1 else []

    require(shape(graph.input) == [1, 3, size, size] and shape(graph.output) == [1, outputs]
            and not any(t.data_location == onnx.TensorProto.EXTERNAL for t in graph.initializer),
            f"Sai kích thước hoặc ONNX dùng trọng số ngoài tệp: {path}")


def exported(result, run):
    """Chỉ đọc checkpoint để so SHA-256. OpenCV chạy ONNX trên CPU."""
    folder = result / "logs" / run
    files, models = [], {}
    dest = result / "onnx" / run
    proof, summary = dest / "model_manifest.json", folder / "summary.json"
    path, ckpt = dest / "minifasnetv2_baseline.onnx", result / "checkpoints" / run / "best.pt"
    meta, done = read(proof), read(summary)
    # Tệp gốc của báo cáo được xuất trước khi tách nhật ký và trọng số.
    recorded = Path(meta["checkpoint_path"].replace("\\", "/")).parts[-3:]
    archived = (
        run == "pad_002" and recorded == ("runs", run, "best.pt")
        and meta["checkpoint_sha256"] == "e2f430460d4e857e2c0e1c994f09249feb3d7f7a86ad3f55051850016e5af762"
    )
    require(done["status"] == "TRAINING_COMPLETE" and done["phase"] == "full"
            and done["variant"] == "baseline" and not done["batch_limited"] and done["epochs_completed"] > 0
            and meta["status"] == "TRAINED_EXPORT_PARITY_ONLY" and meta["parity_pass"] is True
            and meta["onnx_path"] == path.name and meta["onnx_sha256"] == sha(path)
            and (recorded == ckpt.parts[-3:] or archived)
            and meta["checkpoint_sha256"] == done["best_checkpoint_sha256"] == sha(ckpt),
            "Cần xuất MiniFASNetV2 từ best.pt của lần huấn luyện đã hoàn tất.")
    contract = meta["model_contract"]
    require(contract["variant"] == "baseline" and contract["input_color"] == "BGR"
            and contract["input_range"] == [0, 255] and contract["normalization"] == "none"
            and contract["swap_rb"] is False and contract["labels"] == {"0": "SPOOF", "1": "REAL"},
            "Cấu hình đầu vào hoặc nhãn MiniFASNetV2 sai.")
    check_graph(path, 80, 2)
    files.extend([path, proof, summary, ckpt])
    models["B0_scratch"] = path
    return models, fingerprint(files)


def records(result, run, split):
    """Đọc ảnh theo thứ tự gốc trong manifest để có thể đối chiếu điểm từng ảnh."""
    root = SOURCE / "dataset"
    require(root.is_dir() and root.resolve() == root, "Cần bản sao dataset trong thư mục mô hình.")
    manifest = root / "manifests" / (split + ".csv")
    policy = root / "metadata/derived_recipe.json"
    recipe = read(policy)
    summary = read(result / "logs" / run / "summary.json")
    require(recipe["derived_dataset_id"] == summary["dataset_id"]
            and recipe["manifest_sha256"][split] == sha(manifest), "Sai bộ ảnh MiniFASNetV2.")
    with manifest.open(encoding="utf-8-sig", newline="") as stream:
        rows = []
        for row in csv.DictReader(stream):
            label = int(row["project_binary_label"])
            require(row["project_split"] == split and label in (0, 1), "Sai tập hoặc nhãn ảnh.")
            rows.append(dict(path=row["processed_path"], identity=row["subject_id"], label=label,
                             attack=row["spoof_type_name"], sha256=row["processed_sha256"]))
    folder = split
    require(rows and len({r["path"] for r in rows}) == len(rows), "Tập ảnh rỗng hoặc lặp đường dẫn.")
    return root / folder, rows, fingerprint([policy, manifest])


def infer(path, folder, rows):
    net = cv2.dnn.readNetFromONNX(str(path))
    net.setPreferableBackend(cv2.dnn.DNN_BACKEND_OPENCV)
    net.setPreferableTarget(cv2.dnn.DNN_TARGET_CPU)
    size = 80
    root = folder.parent
    values = []
    for i, row in enumerate(rows, 1):
        image_path = (root / row["path"]).resolve(strict=True)
        require(image_path.is_relative_to(folder), "Ảnh nằm ngoài tập được chọn.")
        data = image_path.read_bytes()
        require(hashlib.sha256(data).hexdigest() == row["sha256"], f"Ảnh thay đổi: {image_path}")
        image = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR | cv2.IMREAD_IGNORE_ORIENTATION)
        require(image is not None and image.shape == (size, size, 3), f"Sai kích thước: {image_path}")
        blob = image.transpose(2, 0, 1)[None].astype(np.float32)
        net.setInput(np.ascontiguousarray(blob))
        out = net.forward().reshape(-1)
        require(np.isfinite(out).all(), "Mô hình trả về số không hữu hạn.")
        prob = np.exp(out - out.max())
        values.append(float((prob / prob.sum())[1]))
        if i % 1000 == 0:
            print(path.name, i, "/", len(rows), flush=True)
    return np.asarray(values)


def locked(calibration, registry, rows):
    path = calibration / "threshold_lock.json"
    complete = read(calibration / "COMPLETE.json")
    lock = read(path)
    require(complete["status"] == "COMPLETE" and complete["split"] == "calibration"
            and complete["threshold_lock_sha256"] == sha(path)
            and lock["split"] == "calibration" and lock["created_before_test"] is True
            and lock["registry_sha256"] == sha(calibration / "models.json")
            and registry == read(calibration / "models.json")
            and set(lock["thresholds"]) == set(registry["models"])
            and all(np.isfinite(v) for v in lock["thresholds"].values()),
            "Cần kết quả hiệu chỉnh hoàn tất với cùng mã nguồn, mô hình và dữ liệu.")
    require(not set(lock["identities"]).intersection(r["identity"] for r in rows)
            and not set(lock["image_hashes"]).intersection(r["sha256"] for r in rows),
            "Phát hiện trùng người hoặc trùng ảnh giữa calibration và test.")
    return lock["thresholds"]


def score(run, action, allow_test=False, output=None):
    require(action in ("calibrate", "test"), "Sai tên mô hình hoặc lệnh.")
    require(action != "test" or allow_test, "Cần --allow-test sau khi đã khóa ngưỡng.")
    require(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,79}", run) and not Path(run).is_reserved(),
            "Tên lần chạy không hợp lệ.")
    result = SOURCE / "results"
    base = output.resolve() if output else HERE / "lan_chay" / run
    split = "calibration" if action == "calibrate" else "test"
    dest = base / split
    require(not dest.exists(), f"Đã có {dest}, không ghi đè.")
    models, evidence = exported(result, run)
    folder, rows, sources = records(result, run, "calibration")
    registry = dict(model=PAD, run=run, models=list(models), training=evidence, calibration=sources,
                    code=fingerprint([Path(__file__).resolve(), HERE / "metrics.py"]), target=TARGET,
                    numpy=np.__version__, opencv=cv2.__version__, public_test_previously_observed=True)
    thresholds = {}
    if split == "test":
        folder, rows, sources = records(result, run, "test")
        thresholds = locked(base / "calibration", registry, rows)
    dest.mkdir(parents=True)
    save(dest / "models.json", registry)
    cv2.setNumThreads(2)
    cv2.ocl.setUseOpenCL(False)
    labels = np.array([r["label"] for r in rows])
    for name, path in models.items():
        values = infer(path, folder, rows)
        scores = np.asarray(values, dtype=np.float64)
        np.savez_compressed(dest / f"{name}_scores.npz", labels=labels, scores=scores)
        if split == "calibration":
            stats = calibrate(labels, scores, TARGET)
            thresholds[name] = stats["threshold"]
        else:
            stats = evaluate(labels, scores, thresholds[name])
        stats.update(apcer=stats["far"], bpcer=stats["frr"])
        groups = defaultdict(list)
        for row, value in zip(rows, scores):
            if row["label"] == 0:
                groups[row["attack"]].append(value)
        stats["apcer_by_attack"] = {
            key: dict(images=len(v), apcer=float((np.asarray(v) >= stats["threshold"]).mean()))
            for key, v in groups.items()
        }
        save(dest / f"{name}_metrics.json", stats)
        print(f"{name} | threshold {stats['threshold']:.10g} | accuracy {stats['accuracy']:.2%}")
    lock = base / "calibration/threshold_lock.json"
    if split == "calibration":
        save(lock, dict(split=split, created_before_test=True, registry_sha256=sha(dest / "models.json"),
                        identities=sorted({r["identity"] for r in rows}),
                        image_hashes=sorted({r["sha256"] for r in rows}), thresholds=thresholds))
    save(dest / "COMPLETE.json", dict(status="COMPLETE", split=split, images=len(rows),
         threshold_lock_sha256=sha(lock), dataset_sources=sources, finished_utc=datetime.now(timezone.utc).isoformat()))
    print(dest)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["calibrate", "test"])
    parser.add_argument("--output", type=Path, help="Thư mục chung chứa calibration/ và test/.")
    parser.add_argument("--run", default="pad_002")
    parser.add_argument("--allow-test", action="store_true")
    args = parser.parse_args()
    score(args.run, args.action, args.allow_test, args.output)

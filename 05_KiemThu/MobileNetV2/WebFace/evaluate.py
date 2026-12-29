"""Đánh giá các ONNX đã xuất. Chọn ngưỡng trên calibration và cố định nó trước khi test."""
import argparse
import sys
import hashlib
import itertools
import json
import re
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

import cv2
import numpy as np
import onnx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from metrics import calibrate, evaluate

HERE = Path(__file__).resolve().parent
PROJECT = HERE.parents[2]
FACE = "mobilenetv2"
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


def exported(model, result, run):
    """Chỉ đọc checkpoint để so SHA-256. OpenCV chạy ONNX trên CPU."""
    folder = result / "logs" / run
    files, models = [], {}
    dest = result / "onnx" / run
    export = dest / "EXPORT_COMPLETE.json"
    package = read(export)
    files.append(export)
    for stage, name, filename in (
        ("scratch", "S_scratch", "mobilenetv2_scratch.onnx"),
        ("recovery", "SO_scratch_optimized", "optimized_mobilenetv2_face.onnx"),
    ):
        path, ckpt = dest / filename, result / "checkpoints" / run / stage / "best.pt"
        proof, summary = path.with_suffix(".json"), folder / stage / "complete.json"
        meta, done = read(proof), read(summary)
        require(done["status"] == "TRAINING_COMPLETE_EXPORT_PENDING" and done["epochs"] > 0
                and meta == package["models"][stage] and meta["stage"] == stage
                and meta["status"] == "OPENCV_CPU_PARITY_PASS" and meta["training_complete"] is True
                and meta["selected_checkpoint_sha256"] == done["best_sha256"] == sha(ckpt)
                and meta["model_sha256"] == sha(path)
                and meta["normalization"] == "(RGB/255-0.5)/0.5" and meta["L2_normalization"] == "outside ONNX",
                f"Kiểm tra best.pt và ONNX đã xuất cho {stage}.")
        check_graph(path, 112, 512)
        files.extend([path, proof, summary, ckpt])
        models[name] = path
    return models, fingerprint(files)


def records(model, result, run, split):
    """Đọc đúng thứ tự trong manifest để chỉ số từng cặp giống lần đánh giá gốc."""
    source = PROJECT / "01_MobileNetV2"
    root = source / "dataset"
    require(root.is_dir() and root.resolve() == root, "Cần bản sao dataset trong thư mục mô hình.")
    partition = "validation" if split == "calibration" else "test"
    folder = "images/" + partition
    manifest = root / "manifests" / (partition + ".jsonl")
    with manifest.open(encoding="utf-8-sig") as stream:
        records = [json.loads(line) for line in stream if line.strip()]
    if split == "calibration":
        policy = source / "source_protocol.json"
        protocol = read(policy)
        archived = result / "logs" / run / "prepared.json"
        prepared = read(archived if archived.is_file() else result / "data_metadata/prepared.json")
        require(sha(policy) == prepared["source_protocol_sha256"]
                and sha(manifest) == protocol["validation_manifest_sha256"], "Sai giao thức WebFace.")
        indices = protocol["calibration_indices"]
        require(not set(indices).intersection(protocol["selection_indices"])
                and all(type(i) is int and 0 <= i < len(records) for i in indices),
                "Chỉ số hiệu chỉnh sai hoặc trùng với nhóm chọn epoch.")
        records = [records[i] for i in indices]
    else:
        policy = root / "test_addition_info.json"
        require(sha(manifest) == read(policy)["manifest_sha256"], "Tệp danh sách test WebFace đã thay đổi.")
    require(all(r["split"] == partition for r in records), "Sai tập ảnh WebFace.")
    rows = [dict(path=r["relative_path"], identity=str(r["identity"]), sha256=r["encoded_sha256"])
            for r in records]
    require(rows and len({r["path"] for r in rows}) == len(rows), "Tập ảnh rỗng hoặc lặp đường dẫn.")
    return root / folder, rows, fingerprint([policy, manifest])


def make_pairs(rows, seed=7193):
    """Deterministic, bounded pairs; same list for every recognizer, no self-pairs."""
    groups = defaultdict(list)
    for i,r in enumerate(rows): groups[r['identity']].append(i)
    identities = sorted(groups)
    if len(identities) < 2: raise ValueError('Need >=2 identities')
    rng = np.random.default_rng(seed); positive=[]
    for key in identities:
        indices = np.asarray(groups[key]); total=len(indices)*(len(indices)-1)//2
        # Uniform random unique pairs, rather than mostly pairing one anchor image.
        if total<=20:
            positive.extend(itertools.combinations(indices.tolist(),2))
        else:
            chosen=set()
            while len(chosen)<20:
                a,b=rng.choice(indices,2,replace=False);chosen.add(tuple(sorted((int(a),int(b)))))
            positive.extend(sorted(chosen))
    if not positive: raise ValueError('Need multiple images for at least one identity')
    negatives=set()
    count = min(30000, sum(len(groups[k])*(len(rows)-len(groups[k])) for k in identities)//2)
    while len(negatives) < count:
        a,b = rng.choice(len(identities), 2, replace=False)
        i=int(rng.choice(groups[identities[a]])); j=int(rng.choice(groups[identities[b]]))
        negatives.add(tuple(sorted((i,j))))
    pairs=np.asarray(positive+sorted(negatives),dtype=np.int64)
    labels=np.r_[np.ones(len(positive),np.int64),np.zeros(len(negatives),np.int64)]
    return pairs, labels


def infer(model, path, folder, rows):
    net = cv2.dnn.readNetFromONNX(str(path))
    net.setPreferableBackend(cv2.dnn.DNN_BACKEND_OPENCV)
    net.setPreferableTarget(cv2.dnn.DNN_TARGET_CPU)
    size = 112
    root = folder.parents[1]
    values = []
    for i, row in enumerate(rows, 1):
        image_path = (root / row["path"]).resolve(strict=True)
        require(image_path.is_relative_to(folder), "Ảnh nằm ngoài tập được chọn.")
        data = image_path.read_bytes()
        require(hashlib.sha256(data).hexdigest() == row["sha256"], f"Ảnh thay đổi: {image_path}")
        image = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR | cv2.IMREAD_IGNORE_ORIENTATION)
        require(image is not None and image.shape == (size, size, 3), f"Sai kích thước: {image_path}")
        blob = cv2.dnn.blobFromImage(image, 1 / 127.5, (112, 112), (127.5,) * 3, swapRB=True)
        net.setInput(np.ascontiguousarray(blob))
        out = net.forward().reshape(-1)
        require(np.isfinite(out).all(), "Mô hình trả về số không hữu hạn.")
        norm = np.linalg.norm(out)
        require(norm >= 1e-9, "Đặc trưng bằng 0.")
        values.append(out / norm)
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


def score(model, run, action, allow_test=False, output=HERE / "lan_moi"):
    require(model == FACE and action in ("calibrate", "test"), "Sai tên mô hình hoặc lệnh.")
    require(action != "test" or allow_test, "Cần --allow-test sau khi đã khóa ngưỡng.")
    require(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,79}", run) and not Path(run).is_reserved(),
            "Tên lần chạy không hợp lệ.")
    result = PROJECT / "01_MobileNetV2/results"
    base = output / run
    split = "calibration" if action == "calibrate" else "test"
    dest = base / split
    require(not dest.exists(), f"Đã có {dest}, không ghi đè.")
    models, evidence = exported(model, result, run)
    folder, rows, sources = records(model, result, run, "calibration")
    registry = dict(model=model, run=run, models=list(models), training=evidence, calibration=sources,
                    code=fingerprint([HERE / "evaluate.py", HERE.parent / "metrics.py"]), target=TARGET,
                    numpy=np.__version__, opencv=cv2.__version__, public_test_previously_observed=True)
    thresholds = {}
    if split == "test":
        folder, rows, sources = records(model, result, run, "test")
        thresholds = locked(base / "calibration", registry, rows)
    dest.mkdir(parents=True)
    save(dest / "models.json", registry)
    cv2.setNumThreads(2)
    cv2.ocl.setUseOpenCL(False)
    pairs, labels = make_pairs(rows)
    np.savez_compressed(dest / "pairs.npz", pairs=pairs, labels=labels)
    for name, path in models.items():
        values = infer(model, path, folder, rows)
        values = np.clip((values[pairs[:, 0]] * values[pairs[:, 1]]).sum(1), -1, 1)
        scores = np.asarray(values, dtype=np.float64)
        np.savez_compressed(dest / f"{name}_scores.npz", labels=labels, scores=scores)
        if split == "calibration":
            stats = calibrate(labels, scores, TARGET)
            thresholds[name] = stats["threshold"]
        else:
            stats = evaluate(labels, scores, thresholds[name])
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
    parser.add_argument("--run", default="scratch_001")
    parser.add_argument("--out", type=Path, default=HERE / "lan_moi")
    parser.add_argument("--allow-test", action="store_true")
    args = parser.parse_args()
    score(FACE, args.run, args.action, args.allow_test, args.out)

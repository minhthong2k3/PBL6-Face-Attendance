"""Reuse the reviewed identity split; bind it to this local dataset, not old code."""

from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
from model.common import read_json, sha256, canonical_hash, require
from model.core import atomic_json
from training.runtime import output_root
from training.data import read_examples, read_rgb


def load_dataset(root):
    cfg = read_json(root / "config.json")
    # Đường dẫn tương đối tính từ thư mục chứa config.json của mô hình.
    dataset = Path(root) / cfg["dataset"]
    require(
        dataset.is_dir() and not dataset.is_symlink() and not dataset.is_junction(),
        "Set dataset in config.json to a real WebFace directory",
    )
    dataset = dataset.resolve(strict=True)
    source = read_json(root / "source_protocol.json")
    require(
        source["digest"] == canonical_hash({k: v for k, v in source.items() if k != "digest"}),
        "Original split protocol checksum mismatch",
    )
    for split in ("train", "validation"):
        require(
            sha256(dataset / f"manifests/{split}.jsonl") == source[f"{split}_manifest_sha256"],
            f"{split} manifest mismatch; copy the reviewed dataset first",
        )
    train = read_examples(dataset / "manifests/train.jsonl", "train")
    val = read_examples(dataset / "manifests/validation.jsonl", "validation")
    classes = sorted({r.label for r in train})
    require(classes == list(range(len(classes))), "Class indices must be contiguous")
    require(
        not {r.identity for r in train} & {r.identity for r in val}, "Train/validation identity overlap"
    )
    for keys, rows in (
        (("fit_indices", "classification_holdout_indices"), train),
        (("selection_indices", "calibration_indices"), val),
    ):
        groups = []
        for key in keys:
            values = source[key]
            require(
                values
                and len(values) == len(set(values))
                and all(type(i) is int and 0 <= i < len(rows) for i in values),
                f"Invalid indices: {key}",
            )
            groups.append(set(values))
        require(
            not groups[0] & groups[1] and groups[0] | groups[1] == set(range(len(rows))),
            "Invalid partition",
        )
    selection_ids = {val[i].identity for i in source["selection_indices"]}
    calibration_ids = {val[i].identity for i in source["calibration_indices"]}
    require(not selection_ids & calibration_ids, "Selection/calibration identity overlap")
    for role in ("selection", "calibration"):
        allowed = set(source[role + "_indices"])
        for kind in ("positive", "negative"):
            pairs = source[role + "_pairs"][kind]
            require(pairs, "Empty pair list")
            for a, b in pairs:
                require(a in allowed and b in allowed and a != b, "Invalid pair membership")
                require((val[a].identity == val[b].identity) == (kind == "positive"), "Wrong pair label")
    protocol = dict(source)
    protocol["dataset_root"] = cfg["dataset"]
    protocol["source_protocol_sha256"] = sha256(root / "source_protocol.json")
    protocol.pop("digest")
    protocol["digest"] = canonical_hash(protocol)
    return cfg, dataset, train, val, protocol, len(classes)


def prepare(root):
    cfg, dataset, train, val, protocol, classes = load_dataset(root)
    output = output_root(root) / "data_metadata"
    output.mkdir(parents=True, exist_ok=True)
    # Full integrity pass is explicit and may take minutes; no backprop, no test.
    allrows = train + val
    pixel_hashes = []
    # Chỉ đọc song song ở bước prepare. map giữ nguyên thứ tự ảnh trong manifest.
    def pixel_hash(row):
        rgb = read_rgb(dataset, row, verify_payload=True)
        return hashlib.sha256(rgb.tobytes()).hexdigest()

    # Chia nhỏ để giới hạn số yêu cầu đọc và dung lượng bộ nhớ đệm.
    with ThreadPoolExecutor(max_workers=16) as pool:
        for start in range(0, len(allrows), 2000):
            pixel_hashes.extend(pool.map(pixel_hash, allrows[start : start + 2000]))
            if len(pixel_hashes) % 10000 == 0:
                print(json.dumps(dict(stage="prepare", verified=len(pixel_hashes), total=len(allrows))), flush=True)
    roles = {
        "fit": {pixel_hashes[i] for i in protocol["fit_indices"]},
        "holdout": {pixel_hashes[i] for i in protocol["classification_holdout_indices"]},
        "selection": {pixel_hashes[len(train) + i] for i in protocol["selection_indices"]},
        "calibration": {pixel_hashes[len(train) + i] for i in protocol["calibration_indices"]},
    }
    names = list(roles)
    for i, a in enumerate(names):
        for b in names[i + 1 :]:
            require(not roles[a] & roles[b], f"Exact decoded-pixel overlap {a}/{b}; do not train")
    atomic_json(output / "protocol.json", protocol)
    report = dict(
        status="LOCAL_DATASET_VERIFIED",
        verified_images=len(allrows),
        classes=classes,
        dataset=cfg["dataset"],
        protocol_sha256=sha256(output / "protocol.json"),
        source_protocol_sha256=protocol["source_protocol_sha256"],
        encoded_sha256_checked=True,
        decoded_rgb112_checked=True,
        exact_pixel_cross_role_overlap=0,
        test_images_loaded=False,
        preprocessing="RGB112, float32 CHW, (pixel/255-0.5)/0.5; deterministic horizontal flip only fit",
    )
    atomic_json(output / "prepared.json", report)
    print(json.dumps(report), flush=True)
    return report


def prepared(root):
    cfg, dataset, train, val, protocol, classes = load_dataset(root)
    report = read_json(output_root(root) / "data_metadata/prepared.json")
    require(
        report["status"] == "LOCAL_DATASET_VERIFIED"
        and report["protocol_sha256"] == sha256(output_root(root) / "data_metadata/protocol.json"),
        "Run prepare first",
    )
    require(
        read_json(output_root(root) / "data_metadata/protocol.json") == protocol,
        "Prepared dataset changed",
    )
    return cfg, dataset, train, val, protocol, classes

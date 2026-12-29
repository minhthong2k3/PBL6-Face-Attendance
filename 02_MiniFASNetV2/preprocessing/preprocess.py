"""Tạo lại tập ảnh MiniFASNetV2 từ bản CelebA-Spoof đã dùng trong PBL6.

Đã có dataset hoàn chỉnh thì chạy run.py prepare, không cần tạo ảnh lại.
Xem python preprocessing/preprocess.py --help.

Crop geometry adapted from MiniVision Silent-Face-Anti-Spoofing, generate_patches.py.
Original author: zhuying, Copyright 2020 Minivision, Apache License 2.0.
Changes: BGR decoding, 224-unit boxes, bounds checks, fixed split and PNG manifests.
License: ../MiniVision-LICENSE.txt
"""

from __future__ import annotations

import argparse
from contextlib import ExitStack
import csv
import hashlib
import json
import platform
import shutil
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import cv2
import numpy as np

CONFIG = Path(__file__).resolve().parent / "config"
SPLITS = ("train", "val", "calibration", "test")
TYPES = ("Live", "Photo", "Poster", "A4", "FaceMask", "UpperBodyMask", "RegionMask", "PC", "Pad", "Phone", "3DMask")
FIELDS = (
    "project_split processed_path source_path bbox_path subject_id source_partition "
    "attack_group spoof_type_id spoof_type_name source_binary_label project_binary_label "
    "original_attributes_json source_width source_height bbox_raw_224_json bbox_pixels_json "
    "bbox_score crop_left crop_top crop_right crop_bottom crop_policy crop_scale output_width "
    "output_height source_file_sha256 source_pixels_sha256 processed_sha256 processed_pixels_sha256 processed_bytes"
).split()


def sha(data):
    return hashlib.sha256(data).hexdigest()


def file_sha(path):
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def canonical(obj):
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()


def require(ok, message):
    if not ok:
        raise ValueError(message)


def read_rules():
    # Hai lần lọc. Lần đầu xét ảnh nguồn, lần thứ hai xét ảnh đã cắt.
    recipe = json.loads((CONFIG / "derived_recipe.json").read_bytes())
    review = json.loads((CONFIG / "review_policy.json").read_bytes())
    policy = json.loads((CONFIG / "curation_policy.json").read_bytes())
    body = {k: v for k, v in recipe.items() if k != "derived_dataset_id"}
    require(sha(canonical(body)) == recipe["derived_dataset_id"], "Sai mã định danh công thức")
    raw_recipe = recipe["source_preprocessing_recipe"]
    require(sha(canonical(review)) == raw_recipe["review_policy_sha256"], "Sai danh sách lọc ảnh gốc")
    require(file_sha(CONFIG / "curation_policy.json") == recipe["policy_sha256"], "Sai danh sách lọc ảnh đã cắt")
    require(file_sha(CONFIG / "source_inventory.json") == recipe["source_inventory_sha256"], "Sai mốc gói dữ liệu")
    return recipe, review, policy


def build_plan(source, recipe, review):
    raw_recipe = recipe["source_preprocessing_recipe"]
    annotations = {}
    for part in ("train", "test"):
        file = source / "metas" / "intra_test" / f"{part}_label.json"
        require(file_sha(file) == review["original_label_sha256"][part], f"Sai bản nhãn nguồn tại {file}")
        annotations[part] = json.loads(file.read_bytes())
        require(len(annotations[part]) == review["original_partition_counts"][part], "Sai số lượng nhãn")

    # Bỏ phía train của những ID trùng với test. Giữ nguyên toàn bộ test.
    ids = {part: {p.split("/")[2] for p in rows} for part, rows in annotations.items()}
    overlap = ids["train"] & ids["test"]
    require(sorted(overlap) == review["overlap_subjects"], "Danh sách ID trùng đã thay đổi")
    excluded = set(review["quarantine_paths"])
    require(excluded.issubset(annotations["train"]), "Thiếu bản ghi cần loại ở train")
    excluded.update(p for p in annotations["train"] if p.split("/")[2] in overlap)
    require(len(excluded) == review["expected_quarantined_images"], "Sai số ảnh loại ở bước một")

    # SHA-256(seed:ID) cho thứ tự cố định trên mọi máy. Chia theo người, không chia theo ảnh.
    remaining = {p.split("/")[2] for p in annotations["train"] if p not in excluded}
    seed = raw_recipe["seed"]
    ordered = sorted(remaining, key=lambda subject: sha(f"{seed}:{subject}".encode()))
    tenth = round(len(ordered) * 0.1)
    assignments = {s: "val" if i < tenth else "calibration" if i < 2 * tenth else "train"
                   for i, s in enumerate(ordered)}
    assignments.update({s: "test" for s in ids["test"]})
    plan = {"recipe": raw_recipe, "original_label_sha256": review["original_label_sha256"],
            "split_assignments": assignments}
    require(sha(canonical(plan)) == recipe["source_plan_id"], "Chia ID khác lần gốc")

    groups = {split: [] for split in SPLITS}
    exceptions = 0
    for partition, rows in annotations.items():
        for path, attrs in rows.items():
            _, part, subject, folder, _ = path.split("/")
            require(part == partition and subject.isdigit() and len(attrs) == 44, f"Sai nhãn {path}")
            kind, label = attrs[40], attrs[43]
            require(0 <= kind < len(TYPES) and label == int(kind != 0), f"Nhãn mâu thuẫn {path}")
            if folder != ("live" if label == 0 else "spoof"):
                require(part == "train" and folder == "live" and kind == 7, f"Sai thư mục {path}")
                exceptions += 1
            if path not in excluded:
                groups[assignments[subject]].append((path, attrs))
    require(exceptions == review["folder_mismatch_count"], "Sai số ngoại lệ nhãn")
    require(sum(map(len, groups.values())) == review["expected_retained_images"], "Sai số ảnh giữ lại")

    # Lần gốc xuất từng khối 25.000 ảnh vào hai gói Kaggle xen kẽ. Đọc gói 1 rồi gói 2.
    # Thứ tự dòng CSV ảnh hưởng tới thứ tự học và hạt giống tăng cường dữ liệu.
    size, parts = raw_recipe["images_per_shard"], raw_recipe["part_count"]
    chunks = []
    for split, rows in groups.items():
        rows.sort(key=lambda item: item[0])
        for start in range(0, len(rows), size):
            chunks.append((split, rows[start:start + size]))
    return [chunk for index in range(parts) for chunk in chunks[index::parts]]


def crop_box(width, height, bbox, scale=2.7):
    """Mở rộng từ tâm, dịch vào trong nếu vượt biên. Tính cả pixel phải và dưới."""
    x, y, w, h = bbox
    require(min(w, h) > 0 and min(width, height) >= 2, "Hộp hoặc ảnh rỗng")
    require(x < width and y < height and x + w > 0 and y + h > 0, "Hộp nằm ngoài ảnh")
    scale = min((height - 1) / h, (width - 1) / w, scale)
    nw, nh = w * scale, h * scale
    cx, cy = x + w / 2, y + h / 2
    left, top, right, bottom = cx - nw / 2, cy - nh / 2, cx + nw / 2, cy + nh / 2
    if left < 0:
        right -= left
        left = 0
    if top < 0:
        bottom -= top
        top = 0
    if right > width - 1:
        left -= right - width + 1
        right = width - 1
    if bottom > height - 1:
        top -= bottom - height + 1
        bottom = height - 1
    box = tuple(map(int, (left, top, right, bottom)))
    require(0 <= box[0] < box[2] < width and 0 <= box[1] < box[3] < height, "Tọa độ cắt không hợp lệ")
    return box


def process_one(source, split, record):
    name, attrs = record
    _, part, subject, _, filename = name.split("/")
    stem = Path(filename).stem
    bbox_name = name.rsplit(".", 1)[0] + "_BB.txt"
    path, annotation = source / name, source / bbox_name
    for file in (path, annotation):
        require(file.resolve(strict=True).is_relative_to(source), f"Nằm ngoài thư mục dữ liệu {file}")

    data = path.read_bytes()
    image = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR | cv2.IMREAD_IGNORE_ORIENTATION)
    require(image is not None, f"Không đọc được ảnh {name}")
    height, width = image.shape[:2]
    raw = [float(x) for x in annotation.read_text(encoding="utf-8-sig").split()]
    require(len(raw) == 5 and np.isfinite(raw).all() and min(raw[2:4]) > 0 and 0 <= raw[4] <= 1,
            f"Sai hộp khuôn mặt trong {bbox_name}")
    # Quy ước CelebA-Spoof. Cắt phần thập phân ở hai bước, không làm tròn.
    bbox = [int(int(v) * d / 224) for v, d in zip(raw[:4], (width, height, width, height))]
    left, top, right, bottom = crop_box(width, height, bbox)
    patch = cv2.resize(image[top:bottom + 1, left:right + 1], (80, 80), interpolation=cv2.INTER_LINEAR)
    ok, encoded = cv2.imencode(".png", patch, [cv2.IMWRITE_PNG_COMPRESSION, 3])
    require(ok, f"Lỗi mã hóa {name}")
    png = encoded.tobytes()

    # Dữ liệu gốc dùng 0 = thật. MiniFASNetV2 ở dự án này dùng 1 = thật.
    kind, original = attrs[40], attrs[43]
    label = 1 - original
    group = "REAL" if kind == 0 else "PRINT" if kind in (1, 2, 3) else "SCREEN" if kind in (7, 8, 9) else "OTHER_SPOOF"
    category = "1_real" if label == 1 else "0_spoof"
    target = f"{split}/{category}/{subject}/{stem}-{sha(name.encode())[:16]}.png"
    row = dict(
        project_split=split, processed_path=target, source_path=name, bbox_path=bbox_name,
        subject_id=subject, source_partition=part, attack_group=group, spoof_type_id=kind,
        spoof_type_name=TYPES[kind], source_binary_label=original, project_binary_label=label,
        original_attributes_json=json.dumps(attrs, separators=(",", ":")),
        source_width=width, source_height=height, bbox_raw_224_json=json.dumps(raw[:4]),
        bbox_pixels_json=json.dumps(bbox), bbox_score=raw[4], crop_left=left, crop_top=top,
        crop_right=right, crop_bottom=bottom, crop_policy="minivision_edge_shift_inclusive_v1",
        crop_scale=2.7, output_width=80, output_height=80, source_file_sha256=sha(data),
        source_pixels_sha256=sha(str(image.shape).encode() + image.tobytes()),
        processed_sha256=sha(png), processed_pixels_sha256=sha(patch.tobytes()), processed_bytes=len(png),
    )
    return row, png


def sample_train(chunks, per_class, policy):
    """Lấy số ảnh thật và giả bằng nhau, chỉ từ train. Không mở ảnh test."""
    excluded = {row["source_path"] for row in policy["quarantine"]}
    selected = [[], []]
    for split, records in chunks:
        if split == "train":
            for record in records:
                if record[0] in excluded:
                    continue
                bucket = selected[1 - record[1][43]]
                if len(bucket) < per_class:
                    bucket.append(record)
                if min(map(len, selected)) == per_class:
                    return [("train", selected[0] + selected[1])]
    raise ValueError("Không đủ ảnh train ở cả hai lớp")


def save_png(output, row, png, excluded):
    target = output / ("quarantine" if excluded else "") / row["processed_path"]
    target.parent.mkdir(exist_ok=True, parents=True)
    with target.open("xb") as f:
        f.write(png)
    # Đọc lại chính tệp đã lưu, kiểm tra cả byte PNG lẫn pixel BGR.
    saved = target.read_bytes()
    require(sha(saved) == row["processed_sha256"], f"Ảnh ghi xuống bị sai {target}")
    image = cv2.imdecode(np.frombuffer(saved, np.uint8), cv2.IMREAD_COLOR)
    require(image is not None and image.shape == (80, 80, 3)
            and sha(image.tobytes()) == row["processed_pixels_sha256"], f"Ảnh giải mã bị sai {target}")


def write_images(source, output, chunks, policy, workers):
    # map trả kết quả theo đúng thứ tự. Chỉ gửi tối đa 128 ảnh một lần.
    cv2.setNumThreads(1)
    quarantine = {row["processed_path"]: row for row in policy["quarantine"]}
    (output / "manifests").mkdir()
    (output / "metadata").mkdir()
    seen = {"source_pixels_sha256": {}, "processed_pixels_sha256": {}}
    total = 0
    with ExitStack() as stack, ThreadPoolExecutor(max_workers=workers) as pool:
        def writer(path, fields):
            f = stack.enter_context((output / path).open("x", encoding="utf-8", newline=""))
            w = csv.DictWriter(f, fieldnames=fields)
            w.writeheader()
            return w

        csvs = {s: writer(f"manifests/{s}.csv", FIELDS) for s in SPLITS}
        rejected = writer("metadata/quarantine_manifest.csv", FIELDS + ["reason"])
        for split, records in chunks:
            for start in range(0, len(records), 128):
                batch = records[start:start + 128]
                for row, png in pool.map(lambda r, s=split: process_one(source, s, r), batch):
                    target = row["processed_path"]
                    review = quarantine.pop(target, None)
                    if review:
                        require(all(str(row[k]) == v for k, v in review.items() if k != "reason"),
                                f"Ảnh cách ly đã thay đổi {target}")
                        rejected.writerow({**row, "reason": review["reason"]})
                    else:
                        # Ảnh trùng trong một tập, cùng nhãn được giữ như lần gốc.
                        pair = (split, row["project_binary_label"])
                        for field, hashes in seen.items():
                            require(hashes.setdefault(row[field], pair) == pair,
                                    f"Ảnh trùng khác tập hoặc khác nhãn {target}")
                        csvs[split].writerow(row)
                    save_png(output, row, png, review is not None)
                    total += 1
                    if total % 10000 == 0:
                        print("Processed", total, flush=True)
    require(not quarantine, "Chưa tìm thấy đủ hai ảnh đã duyệt để cách ly")
    return total


def finish(output, recipe, policy, total):
    """Chỉ công nhận bộ đầy đủ khi toàn bộ CSV trùng khớp với lần huấn luyện đầu."""
    meta = output / "metadata"
    require(total == policy["expected_source_images"], "Sai số ảnh đã xử lý")
    for split in SPLITS:
        manifest = output / "manifests" / f"{split}.csv"
        require(file_sha(manifest) == recipe["manifest_sha256"][split],
                f"{split}.csv khác bản gốc. Kiểm tra ảnh, nhãn, bản OpenCV hoặc trình nén PNG.")
    require(file_sha(meta / "quarantine_manifest.csv") == recipe["quarantine_manifest_sha256"],
            "Danh sách ảnh cách ly khác bản gốc")
    # Giữ mốc nguồn lịch sử để mã định danh trùng bộ train. Không cần các ZIP Kaggle.
    for name in ("source_inventory.json", "curation_policy.json", "derived_recipe.json"):
        shutil.copyfile(CONFIG / name, meta / name)
    report = dict(
        status="DERIVED_DATA_INTEGRITY_PASS", derived_dataset_id=recipe["derived_dataset_id"],
        source_plan_id=recipe["source_plan_id"], splits=recipe["splits"],
        images=total - len(policy["quarantine"]), quarantined_images=len(policy["quarantine"]),
        all_saved_pngs_decoded_and_hash_verified=True, test_unchanged=True,
        runtime={"python": platform.python_version(), "opencv": cv2.__version__, "numpy": np.__version__},
        training_started=False, verifier_sha256=file_sha(Path(__file__)),
        source_inventory_scope="Reference inventory from original export. Rebuilt locally from source images.",
    )
    with (output / "DATASET_READY.json").open("x", encoding="utf-8") as f:
        json.dump(report, f, indent=2)
    print("PASS", report["images"], report["derived_dataset_id"])


def main():
    parser = argparse.ArgumentParser(description="Rebuild the PBL6 MiniFASNetV2 crops from CelebA-Spoof.")
    parser.add_argument("--source", required=True, type=Path, help="Root with Data/ and metas/intra_test/")
    parser.add_argument("--output", required=True, type=Path, help="A NEW directory, outside the source")
    parser.add_argument("--sample", type=int, help="Preview N training images per class only (no ready marker)")
    parser.add_argument("--workers", type=int, default=4)
    args = parser.parse_args()
    if not 1 <= args.workers <= 16 or (args.sample is not None and args.sample < 1):
        parser.error("Use 1..16 workers and a positive sample count.")
    source = args.source.resolve(strict=True)
    require((source / "Data").is_dir(), "Cần thư mục Data/ của CelebA-Spoof")
    output = args.output.resolve()
    require(not output.exists() and not args.output.is_symlink(), "Thư mục đích phải mới")
    require(not output.is_relative_to(source), "Đặt đầu ra ngoài thư mục ảnh nguồn")
    protected = Path(__file__).resolve().parents[1] / "dataset"
    # Có thể tạo dataset lần đầu trong một bản mã mới. Chỉ cho phép bộ đầy đủ ở đây.
    require(protected.resolve() not in output.parents, "Không ghi vào bên trong dataset")
    if args.sample:
        require(output != protected.resolve(), "Chọn một thư mục riêng cho ảnh mẫu")
    recipe, review, policy = read_rules()
    chunks = build_plan(source, recipe, review)
    print("Source plan verified", recipe["source_plan_id"], flush=True)
    if args.sample:
        chunks = sample_train(chunks, args.sample, policy)
        policy = {"quarantine": []}
    output.mkdir(parents=True)
    count = write_images(source, output, chunks, policy, args.workers)
    if args.sample:
        print("PREVIEW ONLY", count, "images. No training dataset was published.")
    else:
        finish(output, recipe, policy, count)


if __name__ == "__main__":
    main()

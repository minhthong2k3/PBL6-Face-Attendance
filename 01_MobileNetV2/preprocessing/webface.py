"""Lọc ảnh trùng, tách danh tính và xuất JPEG gốc cùng danh sách từng tập."""

from collections import Counter
from contextlib import ExitStack
from dataclasses import dataclass
import hashlib
import io
import json
from pathlib import Path

from PIL import Image

from model.common import require, sha256
from . import recordio

SEED = 2026
RANK_PREFIX = "pbl6-face-split-v1"
SPLITS = ("train", "validation", "test")


@dataclass(frozen=True, slots=True)
class Entry:
    key: int
    identity: int
    digest: str
    size: int


def read_image(stream, index, key):
    record = recordio.unpack_record(recordio.read_record(stream, *index[key]))
    require(len(record.labels) == 1, f"Invalid scalar identity at record {key}")
    identity = recordio.integer_label(record.labels[0])
    return identity, record.payload


def check_image(data, key):
    # Nguồn đã căn chỉnh sẵn. Dừng nếu sai kích thước, tránh tự co ảnh cho vừa.
    with Image.open(io.BytesIO(data)) as image:
        require(image.format == "JPEG" and image.size == (112, 112) and image.mode == "RGB",
                f"Expected RGB JPEG 112x112 at record {key}")
        image.load()


def select(source: Path):
    """Duyệt theo khóa tăng dần. Cùng nhãn giữ khóa nhỏ nhất, xung đột bỏ cả nhãn."""
    files = recordio.source_paths(source)
    declared, width, height = recordio.read_property(files["property"])
    require((width, height) == (112, 112), "Invalid WebFace dimensions")
    index = recordio.read_index(files["train.idx"], files["train.rec"].stat().st_size)
    first, conflicts, counts = {}, set(), Counter()
    conflicting_digests = set()
    with files["train.rec"].open("rb", buffering=4 * 1024 * 1024) as stream:
        keys, ranges = recordio.inspect_layout(stream, index)
        for n, key in enumerate(keys, 1):
            identity, payload = read_image(stream, index, key)
            require(0 <= identity < declared, f"Invalid identity at record {key}")
            if ranges:
                require(identity in ranges and ranges[identity][0] <= key < ranges[identity][1],
                        f"Inconsistent identity range at record {key}")
            check_image(payload, key)
            counts[identity] += 1
            digest = hashlib.sha256(payload).hexdigest()
            if digest not in first:
                first[digest] = Entry(key, identity, digest, len(payload))
            elif first[digest].identity != identity:
                conflicting_digests.add(digest)
                conflicts.update((identity, first[digest].identity))
            if n % 50000 == 0:
                print(f"Decoded {n}/{len(keys)}", flush=True)
    require(set(counts) == set(range(declared)), "Unexpected WebFace label set")
    # Một nhãn có thể bị phát hiện xung đột ở cuối kho, nên lọc sau khi đã quét hết.
    kept = [row for row in first.values() if row.identity not in conflicts]
    kept_counts = Counter(row.identity for row in kept)
    require(kept_counts and min(kept_counts.values()) >= 2, "Too few images in a retained identity")
    excluded = sum(counts[i] for i in conflicts)
    summary = {
        "original_images": len(keys), "original_identities": declared,
        "conflicting_groups": len(conflicting_digests),
        "conflicting_identities": sorted(conflicts), "quarantined_images": excluded,
        "duplicate_same_label": len(keys) - excluded - len(kept),
        "kept_images": len(kept), "kept_identities": len(kept_counts),
    }
    return index, kept, summary


def assign_identities(identities) -> tuple[dict[int, str], dict[int, int]]:
    ids = list(identities)
    require(all(type(i) is int and i >= 0 for i in ids), "Invalid identity label")
    require(len(ids) == len(set(ids)), "Duplicate identity label")
    ranked = sorted(ids, key=lambda i: (
        hashlib.sha256(f"{RANK_PREFIX}|{SEED}|{i}".encode("ascii")).hexdigest(), i))
    held = (len(ids) * 5 + 50) // 100
    require(held > 0 and len(ids) - 2 * held >= 2, "Too few identities for the approved 90/5/5 split")
    assignment = {identity: "validation" if n < held else "test" if n < 2 * held else "train"
                  for n, identity in enumerate(ranked)}
    mapping = {identity: n for n, identity in enumerate(sorted(i for i in ids if assignment[i] == "train"))}
    return assignment, mapping


def portable_row(row, split, mapping):
    return {
        "class_index": mapping.get(row.identity), "identity": row.identity,
        "encoded_sha256": row.digest, "encoded_bytes": row.size,
        "record_key": row.key, "split": split,
        "relative_path": f"images/{split}/id_{row.identity:05d}/record_{row.key:08d}.jpg",
    }


def manifest_line(row):
    return (json.dumps(row, sort_keys=True, separators=(",", ":")) + "\n").encode("ascii")


def mapping_bytes(mapping):
    obj = {"format_version": 1, "num_classes": len(mapping), "scope": "train_only",
           "mapping": [{"identity": i, "class_index": mapping[i]} for i in sorted(mapping)]}
    # Giữ đúng định dạng CRLF của bảng nhãn tạo trên Windows ở lần huấn luyện gốc.
    return (json.dumps(obj, indent=2) + "\n").replace("\n", "\r\n").encode("utf8")


def build(source: Path, output: Path):
    source = source.resolve(strict=True)
    output = output.resolve()
    require(not output.exists(), f"Output already exists: {output}")
    require(source not in output.parents, "Choose an output outside the source directory")
    require((Path(__file__).resolve().parents[1] / "dataset").resolve() not in output.parents,
            "Do not write inside the project's existing dataset")
    require(not any((p / "package_info.json").is_file() for p in output.parents),
            "Do not nest a new dataset inside an existing export")
    files = recordio.source_paths(source)
    hashes = {key: {"sha256": sha256(path), "bytes": path.stat().st_size} for key, path in files.items()}
    index, kept, info = select(source)
    assignment, mapping = assign_identities({row.identity for row in kept})
    # Chỉ bắt đầu ghi sau khi đã kiểm tra toàn bộ nguồn. Không ghi đè dữ liệu đã có.
    output.mkdir(parents=True, exist_ok=False)
    (output / "manifests").mkdir()
    (output / "train_class_mapping.json").write_bytes(mapping_bytes(mapping))
    totals = Counter()
    with ExitStack() as stack:
        stream = stack.enter_context(files["train.rec"].open("rb", buffering=4 * 1024 * 1024))
        targets = {s: stack.enter_context((output / "manifests" / (s + ".jsonl")).open("xb"))
                   for s in SPLITS}
        for n, row in enumerate(kept, 1):
            split = assignment[row.identity]
            item = portable_row(row, split, mapping)
            identity, payload = read_image(stream, index, row.key)
            require(identity == row.identity and hashlib.sha256(payload).hexdigest() == row.digest,
                    f"Source changed at record {row.key}")
            path = output / item["relative_path"]
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("xb") as f:
                f.write(payload)
            targets[split].write(manifest_line(item))
            totals[split] += 1
            if n % 50000 == 0:
                print(f"Exported {n}/{len(kept)}", flush=True)
    require(all(sha256(path) == hashes[key]["sha256"] for key, path in files.items()), "Source changed")
    people = Counter(assignment.values())
    manifests = {}
    for split in SPLITS:
        name = f"manifests/{split}.jsonl"
        manifest = output / name
        manifests[name] = {"bytes": manifest.stat().st_size, "sha256": sha256(manifest)}
    info.update(source_files=hashes, seed=SEED, portable_manifests=manifests, totals={
        s: {"images": totals[s], "identities": people[s]} for s in SPLITS
    })
    test_info = dict(info["totals"]["test"], manifest_sha256=manifests["manifests/test.jsonl"]["sha256"])
    (output / "test_addition_info.json").write_text(json.dumps(test_info, indent=2) + "\n", encoding="utf8")
    (output / "package_info.json").write_text(json.dumps(info, indent=2) + "\n", encoding="utf8")
    print("Prepared", info["totals"], flush=True)

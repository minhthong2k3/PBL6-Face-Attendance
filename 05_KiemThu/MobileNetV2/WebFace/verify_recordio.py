"""Kiểm tra chỉ đọc nguồn WebFace và so sánh từng manifest, chỉ số và cặp của dự án."""
import argparse
from collections import Counter
import hashlib
import io
import json
from pathlib import Path
import sys

from PIL import Image

PROJECT = Path(__file__).resolve().parents[3] / "01_MobileNetV2"
sys.path.insert(0, str(PROJECT))
from model.common import sha256
from preprocessing import webface as wf
from preprocessing import recordio


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--source", type=Path, default=PROJECT / "raw_recordio")
    args = p.parse_args()
    source = args.source.resolve(strict=True)
    data = PROJECT / "dataset"
    package = json.loads((data / "package_info.json").read_bytes())
    for name, f in recordio.source_paths(source).items():
        assert sha256(f) == package["source_files"][name]["sha256"], name
    print("Verified raw files", flush=True)
    index, rows, info = wf.select(source)
    print("Source selection", info, flush=True)
    assert info["original_images"] == 490623 and info["original_identities"] == 10572
    assert info["quarantined_images"] == 2458 and info["duplicate_same_label"] == 2431
    assert info["conflicting_groups"] == 65 and len(info["conflicting_identities"]) == 40
    assert info["kept_images"] == 485734 and info["kept_identities"] == 10532
    assignment, classes = wf.assign_identities({r.identity for r in rows})
    assert wf.mapping_bytes(classes) == (data / "train_class_mapping.json").read_bytes()
    digest = {s: hashlib.sha256() for s in wf.SPLITS}
    counts = Counter()
    for r in rows:
        s = assignment[r.identity]
        counts[s] += 1
        digest[s].update(wf.manifest_line(wf.portable_row(r, s, classes)))
    for s in wf.SPLITS:
        assert digest[s].hexdigest() == sha256(data / "manifests" / (s + ".jsonl")), s
        print("MATCH", s, counts[s], digest[s].hexdigest(), flush=True)
    print("All labels, byte hashes, paths and manifests match original.", flush=True)
    # Tính lại mã băm điểm ảnh từ chính JPEG gốc, không cần xuất lại 485.734 tệp ảnh.
    px = {"train": [], "validation": []}
    with (source / "train.rec").open("rb", buffering=4 * 1024 * 1024) as stream:
        for n, r in enumerate(rows, 1):
            s = assignment[r.identity]
            if s == "test":
                continue
            identity, payload = wf.read_image(stream, index, r.key)
            assert identity == r.identity and hashlib.sha256(payload).hexdigest() == r.digest
            with Image.open(io.BytesIO(payload)) as im:
                px[s].append(hashlib.sha256(im.tobytes()).hexdigest())
            if n % 100000 == 0: print("Checked RGB", n, flush=True)
    del index, rows
    from preprocessing import protocol
    train = protocol.read_examples(data / "manifests/train.jsonl", "train")
    val = protocol.read_examples(data / "manifests/validation.jsonl", "validation")
    new = protocol.make_protocol(data, train, val, px["train"]+px["validation"])
    current = PROJECT / "source_protocol.json"
    old = json.loads(current.read_bytes())
    assert new["digest"] == protocol.canonical_hash({k:v for k,v in new.items() if k != "digest"})
    changes = {k for k in new.keys()|old.keys() if new.get(k) != old.get(k)}
    assert not changes, changes
    encoded = (json.dumps(new, separators=(",", ":")) + "\n").encode("utf8")
    assert encoded == current.read_bytes()
    print("MATCH serialized source_protocol.json", hashlib.sha256(encoded).hexdigest())
    print("MATCH protocol", [len(new[x+"_indices"]) for x in ("fit", "classification_holdout", "selection", "calibration")])
    print("MATCH all pairs", [[len(new[x+"_pairs"][k]) for k in ("positive","negative")] for x in ("selection", "calibration")])
    print("PASS. Read-only verification. No image re-exported or modified.")


if __name__ == "__main__":
    main()

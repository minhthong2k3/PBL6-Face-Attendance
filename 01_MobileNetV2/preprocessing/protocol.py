"""Chia vai trò và tạo cặp theo phương pháp đã dùng ở lần học WebFace gốc."""

from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
import hashlib
import itertools
import json
from pathlib import Path

import numpy as np

from model.common import canonical_hash, require, sha256
from training.data import read_examples, read_rgb

# Seed chia tập này tách riêng với seed khởi tạo trọng số của mô hình.
SEED = 20260926
HOLDOUT_FRACTION = 0.05
SELECTION_PEOPLE = 320
POSITIVE_LIMIT = 20
NEGATIVE_COUNT = 30000


def rank(seed, value):
    return hashlib.sha256(f'{seed}|{value}'.encode()).hexdigest()


def split_training(rows, pixels, fraction, seed):
    ids = defaultdict(lambda: defaultdict(list))
    for j, row in enumerate(rows):
        ids[row.identity][pixels[j]].append(j)
    fit, holdout = [], []
    for identity, groups in sorted(ids.items()):
        ordered = sorted(groups, key=lambda x: rank(seed, f'class_holdout|{identity}|{x}'))
        count = sum(len(v) for v in groups.values())
        goal = max(1, round(count*fraction)) if count >= 3 and len(groups) >= 2 else 0
        held = 0
        for digest in ordered:
            group = groups[digest]
            if held < goal and count-held-len(group) >= 2:
                holdout.extend(group)
                held += len(group)
            else:
                fit.extend(group)
    require(not set(fit) & set(holdout) and len(fit)+len(holdout) == len(rows), 'Bad class holdout')
    return sorted(fit), sorted(holdout)


def make_pairs(rows, indices, seed, positive_limit, negative_count, pixels):
    groups = defaultdict(list)
    for i in indices:
        groups[rows[i].identity].append(i)
    rng = np.random.default_rng(seed)
    positive = []
    for identity in sorted(groups):
        # No identical pixel payload pairs; cap per identity to limit dominance.
        unique = {}
        for i in groups[identity]:
            unique.setdefault(pixels[i], i)
        values = list(unique.values())
        require(len(values) >= 2, f'Need distinct images for identity {identity}')
        if len(values) <= 12:
            candidates = list(itertools.combinations(values, 2))
            rng.shuffle(candidates)
            positive.extend(candidates[:positive_limit])
        else:
            require(positive_limit <= len(values) * (len(values) - 1) // 2,
                    "Insufficient distinct positive pairs")
            pairs = set()
            while len(pairs) < positive_limit:
                a, b = rng.choice(values, 2, replace=False).tolist()
                pairs.add(tuple(sorted((a, b))))
            positive.extend(sorted(pairs))
    identities = sorted(groups)
    # Từ chối tập quá nhỏ thay vì lặp vô hạn khi không thể tạo đủ cặp.
    available = (len(indices)**2 - sum(len(v)**2 for v in groups.values())) // 2
    require(negative_count <= available, "Insufficient distinct negative pairs")
    negative = set()
    while len(negative) < negative_count:
        a, b = rng.choice(identities, 2, replace=False).tolist()
        ia = int(rng.choice(groups[a]))
        ib = int(rng.choice(groups[b]))
        require(pixels[ia] != pixels[ib], 'Cross-label identical pixels')
        negative.add(tuple(sorted((ia, ib))))
    return {'positive': [list(p) for p in positive], 'negative': [list(p) for p in sorted(negative)]}


def make_protocol(dataset, train, val, pixels):
    require(len(train) == 437282 and len(val) == 24150, "Unexpected WebFace counts")
    require(len({x.identity for x in train}) == 9478 and len({x.identity for x in val}) == 527,
            "Unexpected number of identity labels")
    require(not {x.identity for x in train} & {x.identity for x in val}, "Identity overlap")
    require(len(pixels) == len(train) + len(val), "Incomplete pixel hashes")
    seen = {}
    for row, digest in zip(itertools.chain(train, val), pixels):
        require(seen.setdefault(digest, row.identity) == row.identity, "Conflicting pixel labels")
    fit, holdout = split_training(train, pixels[:len(train)], HOLDOUT_FRACTION, SEED)
    require({train[i].label for i in fit} == set(range(9478)), 'Lost training class')
    val_ids = sorted({r.identity for r in val}, key=lambda i: rank(SEED, f'val_partition|{i}'))
    selection_ids = set(val_ids[:SELECTION_PEOPLE])
    selection = [i for i,r in enumerate(val) if r.identity in selection_ids]
    calibration = [i for i,r in enumerate(val) if r.identity not in selection_ids]
    val_pixels = pixels[len(train):]
    protocol = {'schema': 1, 'seed': SEED, 'dataset_root': 'dataset',
                'train_manifest_sha256': sha256(dataset/'manifests/train.jsonl'),
                'validation_manifest_sha256': sha256(dataset/'manifests/validation.jsonl'),
                'fit_indices': fit, 'classification_holdout_indices': holdout,
                'selection_indices': selection, 'calibration_indices': calibration,
                'selection_pairs': make_pairs(val, selection, SEED+1,
                    POSITIVE_LIMIT, NEGATIVE_COUNT, val_pixels),
                'calibration_pairs': make_pairs(val, calibration, SEED+2,
                    POSITIVE_LIMIT, NEGATIVE_COUNT, val_pixels),
                'calibration_images_loaded_during_training': False,
                'test_images_loaded_during_training': False,
                'holdout_rule': 'within train identities; pixel-duplicate groups kept together; at least two training images per class',
                'selection_rule': 'highest selection-validation TAR at empirical FAR<=0.01; tie lower EER then higher AUC'}
    protocol['digest'] = canonical_hash(protocol)
    return protocol


def create(dataset: Path, output: Path):
    dataset = dataset.resolve(strict=True)
    output = output.resolve()
    require(not output.exists() and dataset not in output.parents,
            "Choose a new protocol file outside the dataset directory")
    require((Path(__file__).resolve().parents[1] / "dataset").resolve() not in output.parents,
            "Keep generated protocols outside the existing project dataset")
    train = read_examples(dataset / "manifests/train.jsonl", "train")
    val = read_examples(dataset / "manifests/validation.jsonl", "validation")
    rows = train + val

    def inspect(row):
        rgb = read_rgb(dataset, row, verify_payload=True)
        return hashlib.sha256(rgb.tobytes()).hexdigest()

    # Giới hạn số yêu cầu đồng thời và luôn giữ thứ tự của hai tệp JSONL.
    pixels = []
    with ThreadPoolExecutor(max_workers=16) as pool:
        for start in range(0, len(rows), 2000):
            pixels.extend(pool.map(inspect, rows[start:start + 2000]))
            if len(pixels) % 50000 == 0:
                print(f"Verified {len(pixels)}/{len(rows)}", flush=True)
    protocol = make_protocol(dataset, train, val, pixels)
    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open("x", encoding="utf8", newline="\n") as stream:
        json.dump(protocol, stream, separators=(",", ":"))
        stream.write("\n")
    print(f"Created {output}", flush=True)

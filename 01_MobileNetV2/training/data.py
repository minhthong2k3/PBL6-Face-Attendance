"""Read the existing aligned WebFace package; never copy, resize or modify it."""

from __future__ import annotations

import hashlib
import io
import json
import re
from dataclasses import dataclass
from pathlib import Path
import numpy as np
from PIL import Image
import torch
from torch.utils.data import Dataset

from model.common import require, unique_object


@dataclass(frozen=True, slots=True)
class Example:
    relative_path: str
    identity: int
    label: int | None
    digest: str
    size: int


def read_examples(path, split):
    require(split in ("train", "validation"), "Reserved test is not accessible through this loader")
    rows = []
    with Path(path).open(encoding="utf-8") as handle:
        for line in handle:
            row = json.loads(line, object_pairs_hook=unique_object)
            require(row["split"] == split, "Manifest split mismatch")
            label = row["class_index"]
            require(
                (split == "train" and type(label) is int and label >= 0)
                or (split == "validation" and label is None),
                "Wrong class mapping",
            )
            identity, key = row["identity"], row["record_key"]
            require(
                type(identity) is int and type(key) is int and identity >= 0 and key >= 0,
                "Invalid identity/record",
            )
            require(
                row["relative_path"] == f"images/{split}/id_{identity:05d}/record_{key:08d}.jpg",
                "Unexpected image path",
            )
            rows.append(
                Example(
                    row["relative_path"], identity, label, row["encoded_sha256"], row["encoded_bytes"]
                )
            )
    require(rows, "Empty manifest")
    return rows


def read_rgb(root, example, *, verify_payload=False):
    # Data-only fast path: resolve the final path once instead of repeatedly
    # resolving every ancestor for each of 461k files. Still reject escapes.
    require(
        re.fullmatch(
            r"images/(train|validation)/id_[0-9]{5}/record_[0-9]{8}\.jpg", example.relative_path
        ),
        "Unsafe image path",
    )
    root = Path(root)
    require(root.is_absolute(), "Dataset root must already be resolved")
    path = (root / example.relative_path).resolve(strict=True)
    require(path.is_relative_to(root), "Resolved image escaped dataset root")
    if verify_payload:
        payload = path.read_bytes()
        require(
            len(payload) == example.size and hashlib.sha256(payload).hexdigest() == example.digest,
            f"Image payload changed: {example.relative_path}",
        )
        stream = io.BytesIO(payload)
    else:
        stream = path
    with Image.open(stream) as image:
        image.load()
        require(image.size == (112, 112) and image.mode == "RGB", f"Wrong image contract: {path}")
        return np.array(image, dtype=np.uint8, copy=True)


def to_tensor(rgb):
    require(rgb.dtype == np.uint8 and rgb.shape == (112, 112, 3), "Expected uint8 RGB 112x112")
    return torch.from_numpy(rgb.copy()).permute(2, 0, 1).float().div(255).sub(0.5).div(0.5)


class WebFaceDataset(Dataset):
    def __init__(self, root, examples, *, flip_seed=None):
        self.root, self.examples, self.flip_seed = str(root), examples, flip_seed

    def __len__(self):
        return len(self.examples)

    def __getitem__(self, index):
        example = self.examples[index]
        rgb = read_rgb(self.root, example, verify_payload=True)
        if self.flip_seed is not None:
            # Per-record deterministic augmentation: independent of worker prefetch/resume.
            flip = hashlib.sha256(f"{self.flip_seed}:{example.relative_path}".encode()).digest()[0] < 128
            if flip:
                rgb = rgb[:, ::-1].copy()
        label = example.label if example.label is not None else example.identity
        return to_tensor(rgb), label

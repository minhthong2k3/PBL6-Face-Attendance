"""Manifest-only PAD data: BGR float32 0..255, deterministic augmentation.

Offline PNG crop/resize is never repeated or modified here. Fourier supervision
uses the same augmented pixels passed to the classifier. Formula is adapted from
MiniVision's Apache-2.0 DatasetFolderFT; see pinned source and third-party license.
"""

from __future__ import annotations

import csv
import hashlib
import json
from pathlib import Path, PurePosixPath

import cv2
import numpy as np
import torch
from torch.utils.data import Dataset


SPLITS = ("train", "val", "calibration", "test")
LABELS = {0: "SPOOF", 1: "REAL"}


def file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def verify_manifest_integrity(dataset_root: str | Path) -> dict:
    """Check finalized identity and every split manifest, not re-decode PNGs.

    Full image/hash/lineage verification belongs to the preserved curation verifier.
    This light startup guard rejects changed manifests and wrong label contracts.
    """
    root = Path(dataset_root).resolve(strict=True)
    ready = json.loads((root / "DATASET_READY.json").read_text(encoding="utf-8"))
    recipe = json.loads((root / "metadata/derived_recipe.json").read_text(encoding="utf-8"))
    if ready.get("status") != "DERIVED_DATA_INTEGRITY_PASS" or not ready.get(
        "all_saved_pngs_decoded_and_hash_verified"
    ):
        raise ValueError("Dataset has no completed full integrity PASS")
    identity_recipe = {key: value for key, value in recipe.items() if key != "derived_dataset_id"}
    canonical = json.dumps(
        identity_recipe, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    dataset_id = hashlib.sha256(canonical).hexdigest()
    if dataset_id != recipe.get("derived_dataset_id") or dataset_id != ready.get("derived_dataset_id"):
        raise ValueError("Dataset recipe/readiness identity mismatch")
    if recipe.get("labels") != {"0": "SPOOF", "1": "REAL"}:
        raise ValueError("Only project labels 0=SPOOF, 1=REAL are supported")
    if recipe.get("splits") != ready.get("splits"):
        raise ValueError("Recipe/readiness split counts differ")
    for split in SPLITS:
        manifest = root / "manifests" / f"{split}.csv"
        if file_sha256(manifest) != recipe["manifest_sha256"][split]:
            raise ValueError(f"Manifest hash mismatch: {split}")
    for name, key in (
        ("source_inventory.json", "source_inventory_sha256"),
        ("curation_policy.json", "policy_sha256"),
    ):
        if key in recipe and file_sha256(root / "metadata" / name) != recipe[key]:
            raise ValueError(f"Metadata hash mismatch: {name}")
    return {
        "dataset_id": dataset_id,
        "recipe": recipe,
        "ready": ready,
        "manifest_sha256": dict(recipe["manifest_sha256"]),
        "check_scope": "metadata_and_manifest_hashes_not_new_full_image_decode",
    }


def validate_processed_path(value: str, split: str, label: int, subject_id: int) -> str:
    # No drive letters, UNC paths, traversal, backslashes, quarantine, or guessing
    # labels from directory traversal. The declared CSV label is authoritative.
    if not isinstance(value, str) or "\\" in value or ":" in value:
        raise ValueError(f"Unsafe processed_path: {value!r}")
    path = PurePosixPath(value)
    expected_class = "0_spoof" if label == 0 else "1_real"
    if (
        path.is_absolute()
        or len(path.parts) != 4
        or any(p in {".", "..", ""} for p in path.parts)
        or path.parts[0] != split
        or path.parts[1] != expected_class
        or path.parts[2] != str(subject_id)
        or path.suffix.lower() != ".png"
        or path.as_posix() != value
    ):
        raise ValueError(f"Unexpected split/class/subject/path: {value!r}")
    return value


def augment_bgr(image: np.ndarray, seed: int, epoch: int, index: int) -> np.ndarray:
    """No dependence on worker count, batch order, model RNG, or prefetch timing."""
    rng = np.random.default_rng(np.random.SeedSequence([int(seed), int(epoch), int(index)]))
    out = image
    if rng.random() < 0.5:
        out = out[:, ::-1, :]
    if rng.random() < 0.5:
        contrast = rng.uniform(0.85, 1.15)
        brightness = rng.uniform(-0.15, 0.15) * 255.0
        out = np.rint(np.clip(out.astype(np.float32) * contrast + brightness, 0, 255)).astype(np.uint8)
    return np.ascontiguousarray(out)


def fourier_target(image: np.ndarray) -> np.ndarray:
    """MiniVision formula, vectorized; output [1,10,10] float32.

    The +1 in numerator AND denominator is intentional upstream behavior, not the
    usual min-max normalization. Constant images produce finite targets as well.
    """
    if image.dtype != np.uint8 or image.shape != (80, 80, 3):
        raise ValueError("Fourier target requires the augmented BGR uint8 80x80 image")
    gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
    spectrum = np.log(np.abs(np.fft.fftshift(np.fft.fft2(gray))) + 1.0)
    lo, hi = spectrum.min(), spectrum.max()
    target = (spectrum - lo + 1.0) / (hi - lo + 1.0)
    return cv2.resize(target, (10, 10), interpolation=cv2.INTER_LINEAR).astype(np.float32)[None]


class PADManifestDataset(Dataset):
    def __init__(self, dataset_root: str | Path, split: str, seed: int = 42, augment: bool = False):
        if split not in SPLITS:
            raise ValueError(f"Unsupported split: {split!r}; choose {SPLITS}")
        if augment and split != "train":
            raise ValueError("Augmentation is permitted only for train")
        if int(seed) < 0:
            raise ValueError("Seed must be nonnegative")
        self.root = Path(dataset_root).resolve(strict=True)
        self.split, self.seed, self.augment = split, int(seed), bool(augment)
        self.integrity = verify_manifest_integrity(self.root)
        self.dataset_id = self.integrity["dataset_id"]
        self.manifest_sha256 = self.integrity["manifest_sha256"][split]
        # Torch shared storage survives Windows spawn and updates persistent
        # DataLoader workers. Change only BETWEEN exhausted epoch iterators.
        self._epoch = torch.zeros(1, dtype=torch.int64).share_memory_()
        paths, labels, subjects = [], [], []
        seen, checked_parents = set(), set()
        required = {
            "project_split",
            "processed_path",
            "subject_id",
            "project_binary_label",
            "output_width",
            "output_height",
            "attack_group",
            "spoof_type_id",
            "spoof_type_name",
        }
        with (self.root / "manifests" / f"{split}.csv").open(
            "r", encoding="utf-8-sig", newline=""
        ) as stream:
            reader = csv.DictReader(stream)
            if not required.issubset(reader.fieldnames or []):
                raise ValueError(f"Manifest missing fields: {required - set(reader.fieldnames or [])}")
            for line, row in enumerate(reader, start=2):
                label, subject = int(row["project_binary_label"]), int(row["subject_id"])
                if row["project_split"] != split or label not in LABELS or subject < 0:
                    raise ValueError(f"Invalid split/label/subject at CSV line {line}")
                if (int(row["output_width"]), int(row["output_height"])) != (80, 80):
                    raise ValueError(f"Expected 80x80 PNG at line {line}")
                path = validate_processed_path(row["processed_path"], split, label, subject)
                if path in seen:
                    raise ValueError(f"Duplicate manifest path: {path}")
                seen.add(path)
                parent = str(PurePosixPath(path).parent)
                if parent not in checked_parents:
                    resolved = (self.root / parent).resolve(strict=True)
                    if not resolved.is_relative_to(self.root) or resolved != self.root / parent:
                        raise ValueError(
                            f"Manifest parent resolves through a link/outside dataset: {parent}"
                        )
                    checked_parents.add(parent)
                paths.append(path.encode("utf-8"))
                labels.append(label)
                subjects.append(subject)
        expected = self.integrity["recipe"]["splits"][split]
        actual = {
            "images": len(paths),
            "real": labels.count(1),
            "spoof": labels.count(0),
            "subjects": len(set(subjects)),
        }
        if actual != expected:
            raise ValueError(f"Manifest counts mismatch for {split}: {actual} != {expected}")
        if not paths:
            raise ValueError("Empty dataset split")
        # Fixed-size byte strings avoid millions of Python dict objects when a
        # Windows DataLoader spawns workers. Keep only the paths and labels needed in each worker.
        self.paths = np.asarray(paths, dtype=f"S{max(map(len, paths))}")
        self.labels = np.asarray(labels, dtype=np.int64)

    @property
    def epoch(self) -> int:
        return int(self._epoch[0])

    def set_epoch(self, epoch: int) -> None:
        if int(epoch) < 0:
            raise ValueError("Epoch must be nonnegative")
        self._epoch[0] = int(epoch)

    def __len__(self):
        return len(self.labels)

    def __getitem__(self, index: int):
        index = int(index)
        if index < 0:
            index += len(self)
        if not 0 <= index < len(self):
            raise IndexError(index)
        relative = self.paths[index].decode("utf-8")
        path = self.root / relative
        if path.is_symlink():
            raise ValueError(f"Image symlinks are not permitted: {path}")
        image = cv2.imread(str(path), cv2.IMREAD_COLOR | cv2.IMREAD_IGNORE_ORIENTATION)
        if image is None or image.shape != (80, 80, 3) or image.dtype != np.uint8:
            raise ValueError(f"Cannot decode expected BGR uint8 80x80 PNG: {path}")
        # Chỉ train mới lật ảnh và đổi sáng. Cả hai nhánh dùng chung ảnh sau biến đổi.
        if self.augment:
            image = augment_bgr(image, self.seed, self.epoch, index)
        ft = fourier_target(image)
        tensor = torch.from_numpy(np.ascontiguousarray(image.transpose(2, 0, 1))).to(torch.float32)
        return {
            "image": tensor,
            "target": torch.tensor(int(self.labels[index]), dtype=torch.int64),
            "ft_target": torch.from_numpy(ft),
            "index": torch.tensor(index, dtype=torch.int64),
        }

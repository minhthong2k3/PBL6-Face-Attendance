"""Fail-closed paths, immutable artifacts and reproducible provenance."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path


def require(ok, message):
    if not ok:
        raise ValueError(message)


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        require(key not in result, f"Duplicate JSON key: {key}")
        result[key] = value
    return result


def read_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8"), object_pairs_hook=unique_object)


def sha256(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def canonical_hash(value):
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    ).hexdigest()


def environment():
    import importlib.metadata as md
    import platform
    import torch

    return {
        "python": platform.python_version(),
        "platform": platform.platform(),
        "packages": {
            name: md.version(name)
            for name in (
                "torch",
                "torch-pruning",
                "numpy",
                "Pillow",
                "onnx",
                "onnxruntime",
                "opencv-python",
            )
        },
        "cuda": torch.version.cuda,
        "gpu": torch.cuda.get_device_name(0) if torch.cuda.is_available() else None,
    }

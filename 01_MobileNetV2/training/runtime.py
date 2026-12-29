"""Provenance, portable process lock and atomic training artifacts."""

from contextlib import contextmanager
from pathlib import Path
import os
import re
import sys
import time
import torch
from model.common import require, sha256
from model.core import atomic_json, capture_rng


def output_root(root):
    """Keep generated checkpoints, metadata and exports outside the source."""
    return root / "results"


def source_lock(root):
    paths = [root / "run.py", root / "export_onnx.py", root / "config.json", root / "source_protocol.json"]
    for package in ("preprocessing", "model", "training"):
        paths.extend(sorted((root / package).rglob("*.py")))
    return {p.relative_to(root).as_posix(): sha256(p) for p in paths}


def run_path(root, name):
    require(
        re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,79}", name) and not Path(name).is_reserved(),
        "Invalid run name",
    )
    return output_root(root) / "logs" / name


def checkpoint_path(root, name, stage):
    """Lưu trọng số tách khỏi nhật ký, dùng cùng mã lần chạy và giai đoạn."""
    run = run_path(root, name)
    require(stage in ("scratch", "recovery"), "Invalid training stage")
    return output_root(root) / "checkpoints" / run.name / stage


@contextmanager
def gpu_lock(root, command):
    """Same real OS lock is used by the sibling PAD trainer. Never kill processes."""
    path = root.parent / ".gpu_training.lock"
    with path.open("a+b") as handle:
        handle.seek(0, os.SEEK_END)
        if handle.tell() == 0:
            handle.write(b"0")
            handle.flush()
        handle.seek(0)
        try:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise RuntimeError(
                "Another cooperating training process owns the GPU lock; do not launch another job."
            ) from exc
        try:
            yield
        finally:
            handle.seek(0)
            if os.name == "nt":
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(handle, fcntl.LOCK_UN)


def save(path, model, head, optimizer, progress, provenance, history, manifest=None):
    path = Path(path)
    payload = dict(
        schema=2,
        model=model.state_dict(),
        head=head.state_dict(),
        optimizer=optimizer.state_dict(),
        rng=capture_rng(),
        progress=progress,
        provenance=provenance,
        history=history,
        pruning_manifest=manifest,
    )
    temp = path.with_suffix(".tmp")
    with temp.open("wb") as handle:
        torch.save(payload, handle)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temp, path)


def status(folder, value, **fields):
    atomic_json(
        folder / "status.json", dict(status=value, pid=os.getpid(), updated_unix=time.time(), **fields)
    )


def process_info():
    return dict(
        pid=os.getpid(),
        started_unix=time.time(),
        command=sys.argv,
        cwd=str(Path.cwd()),
        python=sys.executable,
    )

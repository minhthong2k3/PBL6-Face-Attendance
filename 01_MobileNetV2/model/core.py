"""Shared random initialization, deterministic sampling and checkpoint primitives."""

from __future__ import annotations
import hashlib
import json
import math
import os
from pathlib import Path
import random
import numpy as np
import torch


def seed_all(seed):
    os.environ.setdefault("CUBLAS_WORKSPACE_CONFIG", ":4096:8")
    random.seed(seed)
    np.random.seed(seed)
    torch.manual_seed(seed)
    if torch.cuda.is_available():
        torch.cuda.manual_seed_all(seed)
    torch.backends.cudnn.benchmark = False
    torch.backends.cudnn.deterministic = True
    torch.backends.cuda.matmul.allow_tf32 = False
    torch.backends.cudnn.allow_tf32 = False
    torch.use_deterministic_algorithms(True)


def state_digest(model):
    h = hashlib.sha256()
    for name, value in model.state_dict().items():
        value = value.detach().cpu().contiguous()
        h.update(name.encode())
        h.update(str(value.dtype).encode())
        h.update(str(tuple(value.shape)).encode())
        h.update(value.numpy().tobytes())
    return h.hexdigest()


def atomic_json(path, value):
    path = Path(path)
    temporary = path.with_name(path.name + ".tmp")
    with temporary.open("w", encoding="utf-8", newline="\n") as f:
        json.dump(value, f, ensure_ascii=False, indent=2, allow_nan=False)
        f.write("\n")
        f.flush()
        os.fsync(f.fileno())
    os.replace(temporary, path)


def capture_rng():
    n = np.random.get_state()
    return {
        "python": random.getstate(),
        "numpy": [n[0], n[1].tolist(), n[2], n[3], n[4]],
        "torch": torch.get_rng_state(),
        "cuda": torch.cuda.get_rng_state_all() if torch.cuda.is_available() else [],
    }


def restore_rng(state):
    random.setstate(state["python"])
    n = state["numpy"]
    np.random.set_state((n[0], np.asarray(n[1], dtype=np.uint32), n[2], n[3], n[4]))
    torch.set_rng_state(state["torch"].cpu())
    if state["cuda"]:
        torch.cuda.set_rng_state_all([x.cpu() for x in state["cuda"]])


def learning_rate(cfg, epoch, batch, batches):
    # epoch and batch are zero-based. No hidden scheduler state on resume.
    t = epoch + batch / batches
    warm = cfg["lr_warmup_epochs"]
    if t < warm:
        return cfg["peak_lr"] * (0.1 + 0.9 * t / warm)
    fraction = min(1.0, (t - warm) / (cfg["epochs"] - warm))
    return cfg["minimum_lr"] + (cfg["peak_lr"] - cfg["minimum_lr"]) * 0.5 * (
        1 + math.cos(math.pi * fraction)
    )


def batches_for_epoch(n, size, seed, epoch):
    order = torch.randperm(n, generator=torch.Generator().manual_seed(seed + epoch)).tolist()
    batches = [order[i : i + size] for i in range(0, n, size)]
    # BN requires >=2 examples; merge a singleton instead of silently dropping data.
    if len(batches[-1]) == 1:
        batches[-2].extend(batches.pop())
    return batches


def backbone():
    from .vendor.yakhyo.mobilenetv2 import MobileNetV2

    return MobileNetV2(embedding_dim=512, width_mult=1.0)

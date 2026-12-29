"""Verification-based selection; class validation never evaluates unseen IDs as classes."""

from __future__ import annotations
import numpy as np
import torch
from torch.utils.data import DataLoader, Subset
from model.common import require
from .data import WebFaceDataset
from .metrics import normalize_rows, verification_metrics, threshold_at_budget


def evaluate_scores(positive, negative):
    summary, roc = verification_metrics(positive, negative)
    far = np.asarray(roc["false_accept_rate"])
    frr = 1 - np.asarray(roc["true_accept_rate"])
    d = far - frr
    right = int(np.flatnonzero(d >= 0)[0])
    if right == 0:
        eer = float((far[0] + frr[0]) / 2)
    else:
        left = right - 1
        fraction = -d[left] / (d[right] - d[left])
        eer = float(far[left] + fraction * (far[right] - far[left]))
    threshold = threshold_at_budget(negative, 0.01)
    summary.update(
        eer=eer,
        tar_far_01=float(np.mean(positive >= threshold)),
        development_threshold_far_01=threshold,
        statistical_scope="Correlated pairs; no iid population guarantee",
    )
    return summary, roc


@torch.no_grad()
def classification_validation(model, head, dataset, rows, indices, workers, device):
    model.eval()
    head.eval()
    loader = DataLoader(
        Subset(WebFaceDataset(dataset, rows), indices),
        batch_size=128,
        num_workers=workers,
        pin_memory=(device == "cuda"),
        shuffle=False,
        generator=torch.Generator().manual_seed(912),
    )
    total, ce_sum, correct = 0, 0.0, 0
    for images, labels in loader:
        images, labels = images.to(device), labels.to(device)
        features = model(images)
        loss = torch.nn.functional.cross_entropy(head(features, labels), labels, reduction="sum")
        require(torch.isfinite(loss).item(), "Invalid validation loss")
        cosine = torch.nn.functional.linear(
            torch.nn.functional.normalize(features), torch.nn.functional.normalize(head.weight)
        )
        ce_sum += loss.item()
        correct += (cosine.argmax(1) == labels).sum().item()
        total += len(images)
    return {
        "loss": ce_sum / total,
        "accuracy_zero_margin": correct / total,
        "images": total,
        "role": "image holdout of training identities, not unseen identity performance",
    }


@torch.no_grad()
def verification_validation(model, dataset, rows, protocol, role, workers, device):
    require(role in ("selection", "calibration"), "Forbidden evaluation role")
    indices = protocol[role + "_indices"]
    model.eval()
    loader = DataLoader(
        Subset(WebFaceDataset(dataset, rows), indices),
        batch_size=128,
        num_workers=workers,
        pin_memory=(device == "cuda"),
        shuffle=False,
        generator=torch.Generator().manual_seed(914),
    )
    outputs = []
    for images, _ in loader:
        result = model(images.to(device))
        require(torch.isfinite(result).all().item(), "Nonfinite validation embeddings")
        outputs.append(result.cpu().numpy())
    features = normalize_rows(np.concatenate(outputs))
    lookup = {index: pos for pos, index in enumerate(indices)}
    scores = {}
    for label in ("positive", "negative"):
        pairs = np.asarray([[lookup[a], lookup[b]] for a, b in protocol[role + "_pairs"][label]])
        scores[label] = np.clip(np.sum(features[pairs[:, 0]] * features[pairs[:, 1]], axis=1), -1, 1)
    summary, roc = evaluate_scores(scores["positive"], scores["negative"])
    summary.update(role=role, images=len(indices), threshold_not_camera_threshold=True)
    return summary, scores, roc

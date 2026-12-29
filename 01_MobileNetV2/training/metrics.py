"""Development-only verification metrics; no training or image I/O."""

from __future__ import annotations

import math
import numpy as np

from model.common import require


def normalize_rows(values):
    values = np.asarray(values, dtype=np.float64)
    require(
        values.ndim == 2 and min(values.shape) > 0 and np.isfinite(values).all(),
        "Expected a finite, nonempty embedding matrix",
    )
    norms = np.linalg.norm(values, axis=1, keepdims=True)
    require(np.isfinite(norms).all() and (norms > 1e-12).all(), "Degenerate embedding")
    return values / norms


def score_vector(values):
    values = np.asarray(values, dtype=np.float64)
    require(values.ndim == 1 and len(values) > 0 and np.isfinite(values).all(), "Invalid score vector")
    require((np.abs(values) <= 1 + 1e-10).all(), "Expected cosine scores")
    return np.clip(values, -1, 1)


def rate_summary(events, total):
    """Wilson interval is an iid reference, not a bound for correlated face samples."""
    events, total = int(events), int(total)
    require(0 <= events <= total and total > 0, "Invalid event count")
    z = 1.959963984540054
    p = events / total
    denominator = 1 + z * z / total
    center = (p + z * z / (2 * total)) / denominator
    half = z * math.sqrt(p * (1 - p) / total + z * z / (4 * total * total)) / denominator
    return {
        "events": events,
        "total": total,
        "rate": p,
        "wilson95_iid_reference": [max(0.0, center - half), min(1.0, center + half)],
    }


def threshold_at_budget(negative_scores, target):
    """Accept score >= threshold, conservatively excluding an entire boundary tie."""
    scores = score_vector(negative_scores)
    require(
        type(target) in (float, int) and math.isfinite(target) and 0 <= target < 1,
        "Target false accept rate must be in [0,1)",
    )
    allowed = math.floor(target * len(scores))
    boundary = np.sort(scores)[::-1][allowed]
    threshold = float(np.nextafter(boundary, np.inf))
    require(int(np.count_nonzero(scores >= threshold)) <= allowed, "Threshold exceeds error budget")
    return threshold


def verification_metrics(positive_scores, negative_scores, targets=(0.01, 0.001)):
    positive, negative = score_vector(positive_scores), score_vector(negative_scores)
    scores = np.concatenate([positive, negative])
    labels = np.concatenate(
        [np.ones(len(positive), dtype=np.int64), np.zeros(len(negative), dtype=np.int64)]
    )
    order = np.argsort(-scores, kind="stable")
    sorted_scores, sorted_labels = scores[order], labels[order]
    ends = np.r_[np.flatnonzero(np.diff(sorted_scores) != 0), len(scores) - 1]
    tp = np.r_[0, np.cumsum(sorted_labels)[ends]]
    fp = np.r_[0, (ends + 1) - np.cumsum(sorted_labels)[ends]]
    thresholds = np.r_[np.nextafter(sorted_scores[0], np.inf), sorted_scores[ends]]
    tpr, fpr = tp / len(positive), fp / len(negative)
    roc = {
        "thresholds": thresholds.tolist(),
        "true_accept_rate": tpr.tolist(),
        "false_accept_rate": fpr.tolist(),
    }
    operating = []
    for target in targets:
        threshold = threshold_at_budget(negative, target)
        support = len(negative) * target >= 20
        item = {
            "target_far": target,
            "impostor_pairs": len(negative),
            "status": "DEVELOPMENT_ESTIMATE" if support else "INSUFFICIENT_IMPOSTOR_SUPPORT",
            "support_rule": "at least 20 expected false accepts at target FAR; not independence proof",
        }
        if support:
            item.update(
                threshold=threshold,
                true_accept=rate_summary(np.count_nonzero(positive >= threshold), len(positive)),
                false_accept=rate_summary(np.count_nonzero(negative >= threshold), len(negative)),
            )
        operating.append(item)
    return {
        "positive_pairs": len(positive),
        "negative_pairs": len(negative),
        "auc": float(np.trapezoid(tpr, fpr)),
        "tar_at_far": operating,
        "threshold_fit_and_metrics_share_development_data": True,
    }, roc

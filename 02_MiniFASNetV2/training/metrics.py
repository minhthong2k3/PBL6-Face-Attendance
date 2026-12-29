"""Exact image-level PAD metrics: label 0=SPOOF, 1=REAL, accept score >= t.

This module does not choose a checkpoint, read test data, or assume that an
empirical calibration constraint is a guarantee on unseen camera data.
"""

from __future__ import annotations

from typing import Any, Iterable

import numpy as np


def _validate(labels: Iterable[int], scores: Iterable[float]):
    y = np.asarray(labels)
    p = np.asarray(scores, dtype=np.float64)
    if y.ndim != 1 or p.ndim != 1 or y.shape != p.shape or len(y) == 0:
        raise ValueError("labels and scores must be nonempty, equally sized 1D arrays")
    if not np.all(np.isin(y, [0, 1])):
        raise ValueError("labels must be 0=SPOOF or 1=REAL")
    if not np.all(np.isfinite(p)) or np.any(p < 0) or np.any(p > 1):
        raise ValueError("scores must be finite p_real probabilities in [0, 1]")
    y = y.astype(np.int64, copy=False)
    if not np.any(y == 0) or not np.any(y == 1):
        raise ValueError("both SPOOF and REAL samples are required")
    return y, p


def roc_statistics(labels: Iterable[int], scores: Iterable[float]) -> dict[str, Any]:
    """Tie-exact empirical ROC in O(N log N); thresholds descend.

    The first threshold is nextafter(max(score), +inf), an attainable reject-all
    operating point. EER may interpolate between adjacent ROC points only as a
    descriptive statistic; its value must never be used as a deployed threshold.
    """
    y, p = _validate(labels, scores)
    order = np.argsort(-p, kind="stable")
    sy, sp = y[order], p[order]
    last = np.flatnonzero(np.r_[sp[1:] != sp[:-1], True])
    tp = np.r_[0, np.cumsum(sy == 1, dtype=np.int64)[last]]
    fp = np.r_[0, np.cumsum(sy == 0, dtype=np.int64)[last]]
    n_real, n_spoof = int(np.sum(y == 1)), int(np.sum(y == 0))
    tpr, fpr = tp / n_real, fp / n_spoof
    fnr = 1.0 - tpr
    thresholds = np.r_[np.nextafter(sp[0], np.inf), sp[last]]
    auc = float(np.sum(np.diff(fpr) * (tpr[1:] + tpr[:-1]) * 0.5))
    delta = fpr - fnr
    crossing = int(np.flatnonzero(delta >= 0)[0])
    if delta[crossing] == 0:
        eer = float(fpr[crossing])
        eer_interpolated = False
    else:
        left = crossing - 1
        fraction = -delta[left] / (delta[crossing] - delta[left])
        eer = float(fpr[left] + fraction * (fpr[crossing] - fpr[left]))
        eer_interpolated = True
    return {
        "thresholds": thresholds,
        "apcer": fpr,
        "bpcer": fnr,
        "tpr": tpr,
        "true_real_accepted": tp,
        "spoof_false_accepted": fp,
        "auc": auc,
        "eer": eer,
        "eer_interpolated": eer_interpolated,
        "eer_method": "linear intersection of empirical ROC segments; descriptive only",
        "n_real": n_real,
        "n_spoof": n_spoof,
    }


def _at_threshold(y: np.ndarray, p: np.ndarray, threshold: float) -> dict[str, Any]:
    if not np.isfinite(threshold):
        raise ValueError("threshold must be finite (reject-all may be slightly above 1)")
    accepted = p >= threshold
    n_real, n_spoof = int(np.sum(y == 1)), int(np.sum(y == 0))
    fp = int(np.sum(accepted & (y == 0)))
    fn = int(np.sum(~accepted & (y == 1)))
    tp, tn = n_real - fn, n_spoof - fp
    apcer, bpcer = fp / n_spoof, fn / n_real
    return {
        "threshold": float(threshold),
        "comparator": ">=",
        "score": "p_real",
        "positive_label": 1,
        "unit_of_analysis": "image",
        "apcer": apcer,
        "bpcer": bpcer,
        "acer": (apcer + bpcer) / 2,
        "accuracy_secondary": (tp + tn) / len(y),
        "balanced_accuracy_secondary": 1 - (apcer + bpcer) / 2,
        "counts": {
            "total": int(len(y)),
            "spoof": n_spoof,
            "real": n_real,
            "spoof_false_accepted": fp,
            "spoof_correct_rejected": tn,
            "real_false_rejected": fn,
            "real_correct_accepted": tp,
        },
        "confusion_matrix": [[tn, fp], [fn, tp]],
        "confusion_matrix_order": "rows=true [SPOOF, REAL]; columns=prediction [SPOOF, REAL]",
    }


def select_operating_point(
    labels: Iterable[int],
    scores: Iterable[float],
    target_apcer: float = 0.01,
) -> dict[str, Any]:
    """Select a feasible empirical calibration/validation operating point.

    Maximize accepted REAL samples subject to observed APCER <= target; if tied,
    minimize accepted SPOOF samples, then prefer the highest threshold. No ROC
    interpolation creates an operating point. Tied scores are never split.
    """
    if not np.isfinite(target_apcer) or not 0 <= target_apcer <= 1:
        raise ValueError("target_apcer must be finite in [0, 1]")
    y, p = _validate(labels, scores)
    curve = roc_statistics(y, p)
    feasible = np.flatnonzero(curve["apcer"] <= target_apcer)
    best_tp = np.max(curve["true_real_accepted"][feasible])
    candidates = feasible[curve["true_real_accepted"][feasible] == best_tp]
    best_fp = np.min(curve["spoof_false_accepted"][candidates])
    candidates = candidates[curve["spoof_false_accepted"][candidates] == best_fp]
    index = int(candidates[0])  # thresholds sorted highest first
    result = _at_threshold(y, p, float(curve["thresholds"][index]))
    for key in ("auc", "eer", "eer_interpolated", "eer_method"):
        result[key] = curve[key]
    result.update(
        {
            "target_apcer": float(target_apcer),
            "empirical_constraint_satisfied": bool(result["apcer"] <= target_apcer),
            "selection_rule": "max REAL accepted; min SPOOF accepted; highest empirical threshold",
            "threshold_interpolated": False,
            "reject_all": bool(
                result["counts"]["real_correct_accepted"] == 0
                and result["counts"]["spoof_false_accepted"] == 0
            ),
            "target_is_empirical_not_unseen_data_guarantee": True,
        }
    )
    return result

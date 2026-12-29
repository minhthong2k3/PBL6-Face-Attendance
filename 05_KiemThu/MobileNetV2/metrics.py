"""Binary verification/PAD metrics. Positive= same person or REAL; accept >= t."""
import math
import numpy as np


def above(value):
    """Finite reject-all boundary for >= semantics; reject unrepresentable data."""
    with np.errstate(over='ignore'):
        boundary = float(np.nextafter(np.float64(value), np.inf))
    if not np.isfinite(boundary):
        raise ValueError('Score too large to form a finite threshold')
    return boundary


def validate(y, scores):
    y, scores = np.asarray(y), np.asarray(scores, dtype=np.float64)
    if y.ndim != 1 or y.shape != scores.shape or set(np.unique(y)) != {0, 1}:
        raise ValueError('Need aligned positive and negative samples')
    if not np.isfinite(scores).all():
        raise ValueError('Non-finite scores')
    return y.astype(np.int64), scores


def roc(y, scores):
    y, scores = validate(y, scores)
    order = np.argsort(-scores, kind='stable')
    s, labels = scores[order], y[order]
    ends = np.r_[np.flatnonzero(np.diff(s)), len(s)-1]
    tp = np.r_[0, np.cumsum(labels)[ends]]
    fp = np.r_[0, ends+1-np.cumsum(labels)[ends]]
    far, tar = fp/(y == 0).sum(), tp/(y == 1).sum()
    frr = 1-tar
    thresholds = np.r_[above(s[0]), s[ends]]
    cross = int(np.flatnonzero(far-frr >= 0)[0])
    if far[cross] == frr[cross]:
        eer = far[cross]
    else:
        left = cross-1
        w = -(far[left]-frr[left])/((far[cross]-frr[cross])-(far[left]-frr[left]))
        eer = far[left] + w*(far[cross]-far[left])
    return dict(threshold=thresholds, far=far, frr=frr, tar=tar,
                auc=float(np.trapezoid(tar, far)), eer=float(eer))


def calibrate(y, scores, target=0.01):
    y, scores = validate(y, scores)
    if not 0 <= target < 1:
        raise ValueError('target must be in [0,1)')
    negative = np.sort(scores[y == 0])[::-1]
    # Never split tied scores; empirical negative error budget cannot be exceeded.
    threshold = above(negative[math.floor(target*len(negative))])
    return {**evaluate(y, scores, threshold), 'target': target,
            'source': 'calibration_only', 'target_not_a_population_guarantee': True}


def evaluate(y, scores, threshold):
    y, scores = validate(y, scores)
    if not np.isfinite(threshold):
        raise ValueError('Threshold must be finite')
    accept = scores >= threshold
    tp = int(((y == 1) & accept).sum()); fn = int(((y == 1) & ~accept).sum())
    fp = int(((y == 0) & accept).sum()); tn = int(((y == 0) & ~accept).sum())
    far, frr = fp/(fp+tn), fn/(tp+fn)
    c = roc(y, scores)
    return dict(threshold=float(threshold), far=far, frr=frr, tar=1-frr,
                balanced_accuracy=1-(far+frr)/2, accuracy=(tp+tn)/len(y),
                auc=c['auc'], eer_descriptive=c['eer'], acer=(far+frr)/2,
                confusion_matrix=[[tn, fp], [fn, tp]], positives=tp+fn, negatives=tn+fp)

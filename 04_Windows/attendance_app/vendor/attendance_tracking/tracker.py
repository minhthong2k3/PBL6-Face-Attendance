"""Dependency-free geometry tracking, NOT biometric identity recognition.

Original implementation: short constant-velocity prediction plus global
one-to-one IoU/centroid association. No fourth AI model or SORT dependency.
Callers MUST invalidate evidence on ambiguous/lost/expired track IDs.
"""

from dataclasses import dataclass
from math import hypot, isfinite

Box = tuple[float, float, float, float]


@dataclass(frozen=True)
class TrackerConfig:
    max_detections: int = 4
    lost_timeout_seconds: float = 1.0
    prediction_horizon_seconds: float = 0.5
    max_center_distance: float = 0.8
    minimum_iou: float = 0.1
    max_size_ratio: float = 2.5
    ambiguity_margin: float = 0.08
    duplicate_detection_iou: float = 0.7
    max_retained_tracks: int = 32

    def __post_init__(self):
        if not 1 <= self.max_detections <= 4:
            raise ValueError("This tracker supports at most four detections")
        if self.max_retained_tracks < self.max_detections:
            raise ValueError("max_retained_tracks must cover current detections")
        for name in ("lost_timeout_seconds", "prediction_horizon_seconds",
                     "max_center_distance", "max_size_ratio"):
            if not isfinite(getattr(self, name)) or getattr(self, name) <= 0:
                raise ValueError(f"{name} must be finite and positive")
        if self.max_size_ratio < 1:
            raise ValueError("max_size_ratio must be >= 1")
        for name in ("minimum_iou", "ambiguity_margin", "duplicate_detection_iou"):
            if not isfinite(getattr(self, name)) or not 0 <= getattr(self, name) <= 1:
                raise ValueError(f"{name} must be in [0, 1]")


@dataclass(frozen=True)
class TrackingUpdate:
    track_ids: list[int]
    ambiguous_ids: set[int]
    lost_ids: set[int]
    expired_ids: set[int]


@dataclass
class _Track:
    box: Box
    last_seen: float
    vx: float = 0.0
    vy: float = 0.0


def _box(value) -> Box:
    if len(value) != 4:
        raise ValueError("A bounding box must be (x, y, width, height)")
    result = tuple(float(v) for v in value)
    if not all(isfinite(v) for v in result) or result[2] <= 0 or result[3] <= 0:
        raise ValueError("Bounding boxes must be finite with positive dimensions")
    return result


def _iou(a: Box, b: Box) -> float:
    w = max(0.0, min(a[0] + a[2], b[0] + b[2]) - max(a[0], b[0]))
    h = max(0.0, min(a[1] + a[3], b[1] + b[3]) - max(a[1], b[1]))
    area = w * h
    return area / (a[2] * a[3] + b[2] * b[3] - area)


class LightweightTracker:
    def __init__(self, config: TrackerConfig | None = None):
        self.config = config or TrackerConfig()
        self._tracks: dict[int, _Track] = {}
        self._next_id = 1
        self._last_timestamp: float | None = None

    def reset(self) -> None:
        """Forget geometry but never recycle IDs in this tracker instance."""
        self._tracks.clear()
        self._last_timestamp = None

    def _predicted(self, track: _Track, now: float) -> Box:
        x, y, w, h = track.box
        dt = min(now - track.last_seen, self.config.prediction_horizon_seconds)
        dx = max(-w * 0.75, min(w * 0.75, track.vx * dt))
        dy = max(-h * 0.75, min(h * 0.75, track.vy * dt))
        return x + dx, y + dy, w, h

    def _cost(self, a: Box, b: Box) -> float | None:
        ratio = max(a[2] / b[2], b[2] / a[2], a[3] / b[3], b[3] / a[3])
        if ratio > self.config.max_size_ratio:
            return None
        distance = hypot((a[0] + a[2]/2 - b[0] - b[2]/2) / ((a[2]+b[2])/2),
                         (a[1] + a[3]/2 - b[1] - b[3]/2) / ((a[3]+b[3])/2))
        overlap = _iou(a, b)
        if distance > self.config.max_center_distance and overlap < self.config.minimum_iou:
            return None
        return 0.6 * (1 - overlap) + 0.4 * min(distance, 1.0)

    @staticmethod
    def _assignment(costs, n: int, forbidden=None):
        """Max-cardinality/min-cost DP: O(tracks * n * 2**n), n <= 4."""
        states = {0: (0.0, (None,) * n)}
        for tid in sorted(costs):
            next_states = dict(states)
            for mask, (total, mapping) in states.items():
                for index, cost in enumerate(costs[tid]):
                    if cost is None or mask & (1 << index) or forbidden == (tid, index):
                        continue
                    updated = list(mapping)
                    updated[index] = tid
                    proposal = (total + cost, tuple(updated))
                    new_mask = mask | (1 << index)
                    previous = next_states.get(new_mask)
                    if previous is None or proposal[0] < previous[0] - 1e-12:
                        next_states[new_mask] = proposal
            states = next_states
        best_mask = min(states, key=lambda m: (-m.bit_count(), states[m][0]))
        total, mapping = states[best_mask]
        return best_mask.bit_count(), total, mapping

    def update(self, boxes: list[Box], timestamp: float) -> TrackingUpdate:
        """Input order is preserved in track_ids, not used to break safe ties.

        Raises before mutation for bad inputs/stale time. Caller fails closed
        and resets biometric evidence on errors. Empty detections are a real
        missing observation, never permission to reuse previous evidence.
        """
        now = float(timestamp)
        if not isfinite(now) or (self._last_timestamp is not None and now <= self._last_timestamp):
            raise ValueError("Tracker timestamps must be finite and strictly increasing")
        if len(boxes) > self.config.max_detections:
            raise ValueError("Too many detections: reject the frame, do not truncate")
        parsed = [_box(b) for b in boxes]
        order = sorted(range(len(parsed)), key=lambda i: parsed[i])
        canonical = [parsed[i] for i in order]
        expired = {tid for tid, t in self._tracks.items()
                   if now - t.last_seen >= self.config.lost_timeout_seconds}
        for tid in expired:
            del self._tracks[tid]
        costs = {tid: [self._cost(self._predicted(t, now), b) for b in canonical]
                 for tid, t in self._tracks.items()}
        count, cost, mapping = self._assignment(costs, len(canonical))
        ambiguous = set()
        ambiguous_indices = set()
        # A close alternative GLOBAL matching resets every involved track.
        for index, tid in enumerate(mapping):
            if tid is None:
                continue
            alt_count, alt_cost, alternative = self._assignment(costs, len(canonical), (tid, index))
            if alt_count == count and alt_cost <= cost + self.config.ambiguity_margin + 1e-12:
                for j, (before, after) in enumerate(zip(mapping, alternative)):
                    if before != after:
                        ambiguous_indices.add(j)
                        ambiguous.update(t for t in (before, after) if t is not None)
        for i, a in enumerate(canonical):
            for j in range(i + 1, len(canonical)):
                if _iou(a, canonical[j]) >= self.config.duplicate_detection_iou:
                    ambiguous_indices.update((i, j))
        matched = {tid for tid in mapping if tid is not None}
        lost = set(self._tracks) - matched
        result = []
        for index, (tid, box) in enumerate(zip(mapping, canonical)):
            if tid is None:
                tid = self._next_id
                self._next_id += 1
                self._tracks[tid] = _Track(box, now)
            else:
                old = self._tracks[tid]
                dt = now - old.last_seen
                vx = (box[0] + box[2]/2 - old.box[0] - old.box[2]/2) / dt
                vy = (box[1] + box[3]/2 - old.box[1] - old.box[3]/2) / dt
                self._tracks[tid] = _Track(box, now, 0.5 * (vx + old.vx), 0.5 * (vy + old.vy))
            result.append(tid)
            if index in ambiguous_indices:
                ambiguous.add(tid)
        if len(self._tracks) > self.config.max_retained_tracks:
            removable = sorted((tid for tid in self._tracks if tid not in result),
                               key=lambda tid: (self._tracks[tid].last_seen, tid))
            for tid in removable[:len(self._tracks) - self.config.max_retained_tracks]:
                del self._tracks[tid]
                expired.add(tid)
        input_ids = [0] * len(result)
        for canonical_index, original_index in enumerate(order):
            input_ids[original_index] = result[canonical_index]
        self._last_timestamp = now
        return TrackingUpdate(input_ids, ambiguous, lost, expired)

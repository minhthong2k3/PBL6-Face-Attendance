"""Per-face admin warnings from accepted batches. Never authorizes attendance."""
from collections import deque
from dataclasses import dataclass, field
import logging
import math

from .spoof_policy import SPOOF_WARNING_THRESHOLD, REVIEW_FRAMES, WINDOW_SECONDS, strong_window


@dataclass
class _Chain:
    identity: str | None
    times: deque = field(default_factory=deque)
    waiting: list = field(default_factory=list)
    qualified: bool = False
    strong: bool = False


class SpoofObserver:
    """Only persist qualifying chains. Flush after the attendance decision.

    KioskService.lock serializes the camera worker, terminal state and retries.
    A new session resets live state, never an older failed write.
    """
    def __init__(self, storage):
        self.storage = storage
        self._session_id = None
        self._chains = {}
        self._seen = set()
        self._conflicts = {}
        self._strong = set()
        self.pending = deque()
        self.storage_error = False

    def reset_chains(self):
        self._chains.clear()
        self._conflicts.clear()

    @staticmethod
    def _item(batch, o, identity, conflict=False):
        return dict(session_id=batch.session_id, track_id=o.track_id, identity=identity,
                    frame_id=o.frame_id, captured_at=batch.captured_utc.isoformat(),
                    pad_score=o.pad_score, repeated=False, jpeg=None, conflict=conflict)

    def observe(self, batch, report=None):
        if batch.session_id != self._session_id:
            self._session_id = batch.session_id
            self.reset_chains()
            self._seen.clear()
            self._strong.clear()
        present = {o.track_id for o in batch.observations}
        for track in (set(self._chains) - present) | set(batch.lost_track_ids):
            self._chains.pop(track, None)
            self._conflicts.pop(track, None)
        for o in batch.observations:
            tid = o.track_id
            if o.analysis_skipped:
                self._conflicts.pop(tid, None)
                continue
            key = (tid, o.frame_id)
            if key in self._seen:
                continue
            self._seen.add(key)
            if (not o.quality_ok or not o.association_ok
                    or type(o.pad_score) not in (int, float)
                    or not math.isfinite(o.pad_score) or not 0 <= o.pad_score <= 1):
                self._chains.pop(tid, None)
                self._conflicts.pop(tid, None)
                continue
            identity = o.identity if o.recognition_ok else None
            chain = self._chains.get(tid)
            if chain is None or chain.identity != identity:
                chain = self._chains[tid] = _Chain(identity)
                self._conflicts.pop(tid, None)

            # A duplicate identity can resolve later. Hold the first frame of
            # the current conflict in memory until the final decision.
            row = (report or {}).get(tid, {})
            if identity and row.get("reason") == "SAME_ID_CONFLICT":
                if tid not in self._conflicts:
                    first = self._item(batch, o, identity, conflict=True)
                    first["jpeg"] = batch.crops.get(tid)
                    self._conflicts[tid] = first
            else:
                self._conflicts.pop(tid, None)

            if o.pad_score >= SPOOF_WARNING_THRESHOLD:
                continue
            item = self._item(batch, o, identity)
            chain.waiting.append(item)
            while chain.times and o.captured_at - chain.times[0] > WINDOW_SECONDS:
                chain.times.popleft()
            chain.times.append(o.captured_at)
            promoted = not chain.strong and strong_window(chain.times)
            if promoted:
                chain.strong = True
                self._strong.add((tid, identity))
            if not chain.qualified and not chain.strong and len(chain.waiting) < REVIEW_FRAMES:
                continue
            if not chain.qualified or promoted:
                item["jpeg"] = batch.crops.get(tid)
            item["repeated"] = chain.strong
            chain.qualified = True
            self.pending.extend(chain.waiting)
            chain.waiting.clear()

    def finish(self, session_id, report, *, completed):
        if self._session_id != session_id:
            return
        if completed:
            for tid, item in self._conflicts.items():
                row = report.get(tid, {})
                if (row.get("reason") == "SAME_ID_CONFLICT"
                        and row.get("identity") == item["identity"]):
                    self.pending.append(item)
        self.reset_chains()

    def is_strong(self, session_id, track, identity):
        return session_id == self._session_id and (track, identity) in self._strong

    def flush(self):
        if not self.pending:
            return
        try:
            self.storage.record_batch(list(self.pending))
        except Exception:
            if not self.storage_error:
                logging.getLogger(__name__).exception("Admin alert storage failed; retry pending")
            self.storage_error = True
            return
        self.pending.clear()
        self.storage_error = False

    def discard_employee(self, identity):
        """Drop buffered data before switching to the reduced gallery."""
        frames = {(r["session_id"], r["frame_id"]) for r in self.pending if r["identity"] == identity}
        self.pending = deque(r for r in self.pending if r["identity"] != identity)
        for record in self.pending:
            if (record["session_id"], record["frame_id"]) in frames:
                record["jpeg"] = None
        self.reset_chains()
        self._strong = {v for v in self._strong if v[1] != identity}
        if not self.pending:
            self.storage_error = False

    def annotate(self, frame_id, frame, views):
        """Mark the exact suspected box on a copy, after biometric admission."""
        items = [item for item in [*self.pending, *self._conflicts.values()]
                 if item["session_id"] == self._session_id and item["frame_id"] == frame_id and item["jpeg"]]
        if not items:
            return
        boxes = {view["track_id"]: view["box"] for view in views}
        try:
            import cv2
            for item in items:
                box = boxes.get(item["track_id"])
                if box is None:
                    continue
                image = frame.copy()
                x, y, w, h = [int(v) for v in box]
                cv2.rectangle(image, (x, y), (x+w, y+h), (0, 0, 235), 2)
                label = f'Track {item["track_id"]} | PAD {item["pad_score"]!r}'
                cv2.putText(image, label, (max(0, x), max(18, y-7)),
                            cv2.FONT_HERSHEY_SIMPLEX, .48, (0, 0, 235), 2)
                ok, encoded = cv2.imencode(".jpg", image, [cv2.IMWRITE_JPEG_QUALITY, 85])
                if ok:
                    item["jpeg"] = encoded.tobytes()
        except Exception:
            # Original same-frame JPEG remains available if annotation fails.
            logging.getLogger(__name__).exception("Alert annotation failed; keeping original frame")

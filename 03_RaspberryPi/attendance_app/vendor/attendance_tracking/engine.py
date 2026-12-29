"""Connect capture, all-face inference, tracking, evidence and G2 admission."""
from __future__ import annotations
import time

from .evidence import Observation
from .session import FrameBatch


class AttendanceEngine:
    def __init__(self, vision, tracker, session, *, monotonic=time.monotonic):
        self.vision, self.tracker, self.session = vision, tracker, session
        self.monotonic = monotonic
        self._last_frame = 0
        self._session_id = None
        self.last_view = []

    def process(self, packet):
        status = self.session.status()
        if status['phase'] not in {'COLLECTING', 'FINALIZING'}:
            return {'status': status, 'outcomes': [], 'ai_ran': False}
        if self._session_id != status['session_id']:
            self.tracker.reset()  # IDs remain monotonic across sessions.
            self._session_id = status['session_id']
            self.last_view = []
        if packet.boot_id != self.session.boot_id:
            self.session.fail('CAMERA_GENERATION_CHANGED')
            return {'status': self.session.status(), 'outcomes': [], 'ai_ran': False}
        if packet.frame_id <= self._last_frame:
            return {'status': self.session.status(), 'outcomes': [], 'ai_ran': False}
        self._last_frame = packet.frame_id
        # Pre-session/old buffered frames must not affect either tracker or evidence.
        if packet.captured_at < self.session.started_at or self.monotonic()-packet.captured_at > self.session.policy.max_frame_age_seconds:
            return {'status': self.session.status(), 'outcomes': [], 'ai_ran': False}
        token = self.session.token()
        try:
            rows = self.vision.detect(packet.image)
            # Do not choose only the first four detections: overflow blocks this frame.
            if len(rows) > self.session.policy.max_faces:
                self.tracker.reset()
                observations, crops, lost, view = (), {}, frozenset(), []
            else:
                update = self.tracker.update([tuple(map(float, r[:4])) for r in rows], packet.captured_at)
                raw, crops, view = [], {}, []
                for row, track_id in zip(rows, update.track_ids):
                    parked = getattr(self.session, 'completed_track', None)
                    geometry_check = getattr(self.vision, 'completed_geometry_ok', None)
                    skip = (parked is not None and geometry_check is not None
                            and parked(track_id, packet.captured_at,
                                       association_ok=track_id not in update.ambiguous_ids,
                                       lost=track_id in update.lost_ids | update.expired_ids)
                            and geometry_check(packet.image, row))
                    if skip:
                        # No stale identity/PAD is presented as new inference.
                        result = dict(identity=None, recognition_score=None,
                            pad_score=None, recognition_ok=False, pad_ok=False,
                            quality_ok=True, crop_jpeg=b'', analysis_skipped=True)
                    else:
                        result = self.vision.analyze(packet.image, row)
                    raw.append((track_id, result))
                    if result['crop_jpeg']:
                        crops[track_id] = result['crop_jpeg']
                    view.append({'box': list(map(float, row[:4])), 'track_id': track_id,
                                 'association_ok': track_id not in update.ambiguous_ids,
                                 **{k: v for k, v in result.items() if k != 'crop_jpeg'}})
                completed = self.monotonic()
                observations = tuple(Observation(
                    track_id=track_id, frame_id=packet.frame_id,
                    captured_at=packet.captured_at, completed_at=completed,
                    identity=r['identity'], recognition_score=r['recognition_score'],
                    pad_score=r['pad_score'], recognition_ok=r['recognition_ok'],
                    pad_ok=r['pad_ok'], quality_ok=r['quality_ok'],
                    association_ok=track_id not in update.ambiguous_ids,
                    analysis_skipped=r.get('analysis_skipped', False)) for track_id, r in raw)
                lost = frozenset(update.lost_ids | update.expired_ids)
            completed = observations[0].completed_at if observations else self.monotonic()
            batch = FrameBatch(**token, frame_id=packet.frame_id,
                captured_at=packet.captured_at, completed_at=completed,
                captured_utc=packet.captured_utc, pixel_digest=packet.pixel_sha256,
                detected_count=len(rows), observations=observations, crops=crops, lost_track_ids=lost)
            accepted = self.session.ingest(batch)
            self.last_view = view
            outcomes = self.session.finalize_ready() if accepted else []
            return {'status': self.session.status(), 'outcomes': outcomes, 'ai_ran': True,
                    'frame_accepted': accepted, 'detected_count': len(rows)}
        except Exception:
            self.session.fail('INFERENCE_OR_TRACKING_ERROR')
            raise

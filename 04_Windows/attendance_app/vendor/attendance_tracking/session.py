"""G2 session state machine. No production attendance is enabled here."""
from __future__ import annotations

import math
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Callable

from .evidence import EvidenceBank, EvidencePolicy, Observation
from .rejection import RejectionBank


@dataclass(frozen=True)
class SessionPolicy:
    collecting_seconds: float = 10.0
    deadline_seconds: float = 12.0
    max_faces: int = 4
    max_frame_age_seconds: float = 1.0
    max_clock_jump_seconds: float = 2.0
    same_identity_mode: str = "block_all"
    early_commit_per_track: bool = False
    min_stable_identity_seconds: float = 1.5
    max_identity_gap_seconds: float = 1.0

    def __post_init__(self):
        values = (self.collecting_seconds, self.deadline_seconds,
                  self.max_frame_age_seconds, self.max_clock_jump_seconds,
                  self.min_stable_identity_seconds, self.max_identity_gap_seconds)
        if not all(math.isfinite(x) and x > 0 for x in values):
            raise ValueError("Session timing values must be finite and positive")
        if self.collecting_seconds >= self.deadline_seconds or not 1 <= self.max_faces <= 4:
            raise ValueError("Invalid G2 phase durations or max_faces")
        if self.same_identity_mode not in {"block_all", "one_live_one_rejected_v1"}:
            raise ValueError("Unknown same-identity policy")


@dataclass(frozen=True)
class FrameBatch:
    session_id: str
    boot_id: str
    profile_id: str
    frame_id: int
    captured_at: float
    completed_at: float
    captured_utc: datetime
    pixel_digest: str
    detected_count: int
    observations: tuple[Observation, ...]
    crops: dict[int, bytes] = field(default_factory=dict)
    lost_track_ids: frozenset[int] = frozenset()


class SessionController:
    """Thread-safe single-session coordinator; the writer rechecks admission.

    FrameBatch is internal trusted worker output, not a public HTTP payload.
    A decision's linearization point is the writer's admission_check callback.
    Cancellation after that point cannot roll back a successful commit.
    """

    def __init__(self, store, profile_id: str, employee_ids: list[str], *,
                 policy: SessionPolicy | None = None,
                 evidence_policy: EvidencePolicy | None = None,
                 disabled_employee_ids: list[str] | None = None,
                 monotonic: Callable[[], float] = time.monotonic,
                 utc_now: Callable[[], datetime] | None = None,
                 boot_id: str | None = None):
        self.store = store
        self.profile_id = profile_id
        self.employee_ids = frozenset(employee_ids)
        self.disabled_employee_ids = frozenset(disabled_employee_ids or [])
        self.policy = policy or SessionPolicy()
        self.evidence = EvidenceBank(evidence_policy or EvidencePolicy())
        # Relaxing positive votes does not weaken the approved requirement for
        # THREE stable strong rejections of a same-ID companion face.
        rejection_policy = (EvidencePolicy(mode='rolling_3of5_v2',
                                          hard_pad_floor=self.evidence.policy.hard_pad_floor)
                            if self.evidence.policy.mode == 'rolling_2of5_v3'
                            else self.evidence.policy)
        self.rejections = RejectionBank(rejection_policy)
        self.monotonic = monotonic
        self.utc_now = utc_now or (lambda: datetime.now(timezone.utc))
        self.boot_id = boot_id or str(uuid.uuid4())
        self._lock = threading.RLock()
        self.phase = "READY"
        self.session_id = None
        self.direction = None
        self.results = {}
        self._pending = set()
        self._admitted = set()
        self._started = 0.0
        self._started_utc = self._utc()
        self._cancelled = False
        self._blocked = "NOT_STARTED"
        self._batch = None
        self._present = set()
        self._conflicts = set()
        self._resolved_pairs = {}
        self._report = {}
        self._report_overflow = False
        self._last_frame = -1
        self._last_captured = -math.inf
        self._last_pixel = None

    def _utc(self):
        value = self.utc_now()
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("UTC clock must return an aware datetime")
        return value.astimezone(timezone.utc)

    def _reset_evidence(self, reason):
        self.evidence.reset(reason=reason)
        self.rejections.reset()
        self._resolved_pairs = {}
        self._blocked = reason
        for row in self._report.values():
            if not row.get('terminal') and row['status'] != 'COMMITTED':
                row.update(status='BLOCKED', reason=reason, notice=None)

    def _finish_report(self):
        for row in self._report.values():
            if row['status'] == 'COMMITTED' or row.get('terminal'):
                continue
            reason = row['reason']
            if self._cancelled:
                reason = 'CANCELLED'
            elif reason in {'evidence_ready', 'soft_pad_grace', 'SAME_ID_LIVE_ALLOWED', 'WRITER_PENDING'}:
                reason = 'NOT_FINALIZED'
            elif reason in {'no_samples', 'collecting', 'identity_changed'}:
                reason = 'NO_VALID_EVIDENCE'
            row.update(status='BLOCKED', reason=reason, terminal=True)

    def _advance_locked(self):
        if self.phase in {"READY", "SUMMARY", "FAULT"}:
            return
        now = self.monotonic()
        elapsed = now - self._started
        wall_elapsed = (self._utc() - self._started_utc).total_seconds()
        if not math.isfinite(now) or elapsed < 0 or abs(wall_elapsed - elapsed) > self.policy.max_clock_jump_seconds:
            self.phase = "FAULT"
            self._reset_evidence("CLOCK_DISCONTINUITY")
            self._finish_report()
            return
        if self._cancelled or elapsed >= self.policy.deadline_seconds:
            self.phase = "DRAINING" if self._pending else "SUMMARY"
            self._blocked = "CANCELLED" if self._cancelled else "DEADLINE"
            if self.phase == 'SUMMARY':
                self._finish_report()
        else:
            self.phase = "COLLECTING" if elapsed < self.policy.collecting_seconds else "FINALIZING"

    def start(self, direction: str):
        if direction not in {"AUTO", "IN", "OUT"}:
            raise ValueError("direction must be AUTO, IN or OUT")
        with self._lock:
            self._advance_locked()
            if self.phase in {"COLLECTING", "FINALIZING", "DRAINING"}:
                return self.status()  # Repeated Start never extends the deadline.
            if self._pending or self.phase == "FAULT":
                raise RuntimeError("Pending writes or fault: restart only after investigation")
            self._started = self.monotonic()
            self._started_utc = self._utc()
            self.session_id = str(uuid.uuid4())
            self.direction = direction
            self.results = {}
            self._report, self._resolved_pairs = {}, {}
            self._report_overflow = False
            self._admitted = set()
            self._cancelled = False
            self._batch = None
            self._present = set()
            self._conflicts = set()
            self._last_frame, self._last_captured, self._last_pixel = -1, -math.inf, None
            self._reset_evidence("WAITING_FOR_NEW_FRAME")
            self.phase = "COLLECTING"
            return self.status()

    def token(self):
        with self._lock:
            return {"session_id": self.session_id, "boot_id": self.boot_id,
                    "profile_id": self.profile_id}

    @property
    def started_at(self):
        with self._lock:
            return self._started

    def cancel(self):
        with self._lock:
            self._cancelled = True
            self._reset_evidence("CANCELLED")
            self._advance_locked()
            return self.status()

    def fail(self, reason: str):
        with self._lock:
            self.phase = "FAULT"
            self._reset_evidence(reason)
            self._finish_report()

    def _resolve_conflicts(self, batch, now):
        identities = {}
        for o in batch.observations:
            if o.recognition_ok and o.identity in self.employee_ids:
                identities.setdefault(o.identity, []).append(o.track_id)
        self._conflicts = {t for ids in identities.values() if len(ids) > 1 for t in ids}
        self._resolved_pairs = {}
        if self.policy.same_identity_mode != 'one_live_one_rejected_v1':
            return
        for identity, ids in identities.items():
            # Only the approved TWO-face case. Three or more stays blocked.
            if len(ids) != 2:
                continue
            live = []
            for tid in ids:
                proof = self.evidence.candidate(tid, now)
                if (proof and proof['identity'] == identity and proof['latest'].pad_ok
                        and proof['latest'].frame_id == batch.frame_id):
                    live.append(tid)
            if len(live) != 1:
                continue
            accepted = live[0]
            other = next(t for t in ids if t != accepted)
            if self.rejections.candidate(other, identity, batch.frame_id, now):
                self._conflicts.discard(accepted)
                self._resolved_pairs[accepted] = other

    def _pad_assessment(self, observation):
        """Display-only assessment of the latest validated observation.

        Recognition need not succeed for PAD to reject a face. Conversely,
        missing/invalid geometry or ambiguous association is not spoof proof.
        This label MUST NOT feed evidence, pair resolution or writer admission.
        """
        score = observation.pad_score
        if (not observation.quality_ok or not observation.association_ok
                or type(score) not in (int, float) or not math.isfinite(score)
                or not 0 <= score <= 1):
            return 'NOT_EVALUATED'
        if score < self.evidence.policy.hard_pad_floor:
            return 'SPOOF'
        return 'PAD_PASS' if observation.pad_ok else 'UNCERTAIN'

    def _update_report(self, batch):
        states = self.evidence.state(self.monotonic())
        present = {o.track_id for o in batch.observations}
        for tid, row in self._report.items():
            if tid not in present and not row.get('terminal'):
                row.update(status='BLOCKED', reason='TRACK_DISAPPEARED', notice=None)
        for o in batch.observations:
            row = self._report.get(o.track_id)
            if row and row.get('terminal'):
                continue
            if row is None and len(self._report) >= EvidenceBank.MAX_TRACKS:
                self._report_overflow = True
                continue
            reason = states.get(o.track_id, {}).get('reason', 'no_samples')
            # Bad geometry skips recognition and PAD, so no identity was tested.
            if not o.quality_ok:
                reason = 'quality_failed'
            elif o.identity in self.disabled_employee_ids and o.recognition_ok:
                reason = 'EMPLOYEE_DISABLED'
            elif o.identity not in self.employee_ids:
                reason = 'UNKNOWN_IDENTITY'
            elif o.track_id in self._resolved_pairs.values():
                reason = 'SAME_ID_SPOOF_BLOCKED'
            elif o.track_id in self._conflicts:
                reason = 'SAME_ID_CONFLICT'
            notice = 'SAME_ID_LIVE_ALLOWED' if o.track_id in self._resolved_pairs else None
            self._report[o.track_id] = {
                'track_id': o.track_id,
                'identity': o.identity if o.recognition_ok and o.identity in (
                    self.employee_ids | self.disabled_employee_ids) else None,
                'status': 'PENDING' if reason in {'collecting', 'evidence_ready', 'soft_pad_grace', 'no_samples', 'identity_changed'} else 'BLOCKED',
                'reason': reason, 'notice': notice,
                'pad_assessment': self._pad_assessment(o)}

    def ingest(self, batch: FrameBatch) -> bool:
        """Validate a complete frame before evidence or any decision is emitted."""
        with self._lock:
            self._advance_locked()
            if self.phase not in {"COLLECTING", "FINALIZING"}:
                return False
            if (batch.session_id, batch.boot_id, batch.profile_id) != (
                    self.session_id, self.boot_id, self.profile_id):
                return False  # Late results from an old generation cannot mutate this session.
            now = self.monotonic()
            valid_times = all(math.isfinite(t) for t in (batch.captured_at, batch.completed_at))
            if (not valid_times or batch.captured_at < self._started
                    or batch.completed_at < batch.captured_at or batch.completed_at > now
                    or now - batch.captured_at > self.policy.max_frame_age_seconds):
                self._reset_evidence("STALE_OR_INVALID_FRAME_TIME")
                return False
            if (batch.captured_utc.tzinfo is None or batch.captured_utc.utcoffset() is None
                    or abs((batch.captured_utc - self._started_utc).total_seconds()
                           - (batch.captured_at - self._started)) > self.policy.max_clock_jump_seconds):
                self._reset_evidence("INVALID_FRAME_UTC")
                return False
            if batch.frame_id <= self._last_frame or batch.captured_at <= self._last_captured:
                self._reset_evidence("REPEATED_OR_OUT_OF_ORDER_FRAME")
                return False
            self._last_frame, self._last_captured = batch.frame_id, batch.captured_at
            if not batch.pixel_digest or batch.pixel_digest == self._last_pixel:
                self._reset_evidence("IDENTICAL_PIXELS_NOT_NEW_EVIDENCE")
                return False
            self._last_pixel = batch.pixel_digest
            if not 0 <= batch.detected_count <= self.policy.max_faces:
                self._reset_evidence("TOO_MANY_FACES")
                return False
            if batch.detected_count != len(batch.observations):
                self._reset_evidence("INCOMPLETE_FRAME_BATCH")
                return False
            tracks = {o.track_id for o in batch.observations}
            if len(tracks) != len(batch.observations) or any(
                    o.frame_id != batch.frame_id or o.captured_at != batch.captured_at
                    or o.completed_at != batch.completed_at for o in batch.observations):
                self._reset_evidence("MISMATCHED_OBSERVATION")
                return False
            for track_id in (self._present - tracks) | set(batch.lost_track_ids):
                self.evidence.reset(track_id, reason="TRACK_DISAPPEARED")
                self.rejections.reset(track_id)
            self._prepare_batch_locked(batch)
            self._resolve_conflicts(batch, now)
            for o in batch.observations:
                if not self._collect_observation_locked(o):
                    continue
                if ((self.policy.same_identity_mode == 'block_all' and o.track_id in self._conflicts)
                        or o.identity not in self.employee_ids):
                    self.evidence.reset(o.track_id, reason="IDENTITY_CONFLICT_OR_UNKNOWN")
                    self.rejections.reset(o.track_id)
                else:
                    self.evidence.observe(o)
                    self.rejections.observe(o)
            self._resolve_conflicts(batch, now)
            self._batch = batch
            self._present = tracks
            self._blocked = None
            self._update_report(batch)
            return True

    def _prepare_batch_locked(self, batch):
        """Extension point after whole-frame validation, before collecting votes."""

    def _collect_observation_locked(self, observation):
        return True

    def _after_result_locked(self, track_id, identity, result):
        """Runs after the recorder returns; COMMITTED means the DB already saved."""

    def _decision_phase(self):
        return self.phase == "FINALIZING" or (
            self.policy.early_commit_per_track and self.phase == "COLLECTING")

    def _eligible_locked(self, track_id, identity, frame_id):
        self._advance_locked()
        if self._batch is not None:
            # Recheck BOTH faces' freshness immediately before writer admission.
            self._resolve_conflicts(self._batch, self.monotonic())
        if (not self._decision_phase() or self._cancelled or self._blocked
                or track_id in self._conflicts or track_id not in self._present
                or track_id not in self._report
                or self._report[track_id].get('terminal')
                or identity in self.results or identity in self._admitted or self._batch is None
                or self._batch.frame_id != frame_id):
            return None
        candidate = self.evidence.candidate(track_id, self.monotonic())
        if (not candidate or candidate["identity"] != identity
                or candidate["latest"].frame_id != frame_id):
            return None
        return candidate

    def finalize_ready(self):
        """Synchronous single writer; safe to call after each complete frame.

        Model inference never executes under this lock. Each writer call performs
        another deadline/freshness/conflict check after image IO, at admission.
        """
        jobs = []
        with self._lock:
            self._advance_locked()
            if not self._decision_phase() or self._batch is None:
                return []
            for track_id in sorted(self._present):
                candidate = self.evidence.candidate(track_id, self.monotonic())
                if not candidate:
                    continue
                identity = candidate["identity"]
                frame_id = self._batch.frame_id
                if identity in self._pending or not self._eligible_locked(track_id, identity, frame_id):
                    continue
                crop = self._batch.crops.get(track_id)
                if not crop:
                    continue
                self._pending.add(identity)
                self._report[track_id].update(status='PENDING', reason='WRITER_PENDING')
                jobs.append((track_id, identity, frame_id, crop, self._batch.captured_utc,
                             {k: v for k, v in candidate.items() if k != "latest"}))
        outcomes = []
        for track_id, identity, frame_id, crop, captured_utc, summary in jobs:
            admitted_notice = [None]
            def admission_check(t=track_id, i=identity, f=frame_id):
                with self._lock:
                    if i in self._admitted or self._eligible_locked(t, i, f) is None:
                        return False
                    # Linearization: subsequent Cancel/deadline cannot revoke this
                    # admitted write. SQLite may still fail; ACK is not issued here.
                    self._admitted.add(i)
                    if t in self._resolved_pairs:
                        admitted_notice[0] = 'SAME_ID_LIVE_ALLOWED'
                    return True
            try:
                result = self.store.record(
                    session_id=self.session_id, employee_id=identity, direction=self.direction,
                    observed_at_utc=captured_utc, profile_id=self.profile_id,
                    evidence_jpeg=crop, admission_check=admission_check,
                    evidence_summary=summary)
            except Exception as exc:
                result = {"status": "ERROR", "error": f"{type(exc).__name__}: {exc}"}
            with self._lock:
                self._pending.discard(identity)
                rejected_after_admission = result['status'] == 'REJECTED' and identity in self._admitted
                storage_rejection = (result['status'] == 'REJECTED' and
                    (rejected_after_admission or result.get('reason') not in {None, 'ADMISSION_DENIED'}))
                if storage_rejection:
                    safe_reason = ('CLOCK_REGRESSED' if result.get('reason') == 'CLOCK_REGRESSED'
                                   else 'STORAGE_REJECTED')
                    self.results[identity] = {'status':'REJECTED', 'reason':safe_reason}
                    self._report[track_id].update(status='BLOCKED', reason=safe_reason,
                                                  notice=None, terminal=True)
                    self.phase = 'FAULT'
                    self._reset_evidence(safe_reason)
                if result["status"] != "REJECTED":
                    self.results[identity] = result
                    self._report[track_id] = {
                        'track_id': track_id, 'identity': identity,
                        'status': 'COMMITTED' if result['status'] == 'COMMITTED' else 'BLOCKED',
                        'reason': result['status'] if result['status'] != 'ERROR' else 'STORAGE_ERROR',
                        'notice': admitted_notice[0],
                        'terminal': True}
                if result["status"] == "ERROR":
                    self.phase = "FAULT"
                    self._reset_evidence("STORAGE_ERROR")
                outcomes.append({"employee_id": identity, **result})
                self._after_result_locked(track_id, identity, result)
                if self.phase == 'FAULT':
                    self._finish_report()
                self._advance_locked()
        return outcomes

    def status(self):
        with self._lock:
            self._advance_locked()
            remaining = max(0.0, self.policy.deadline_seconds - (self.monotonic() - self._started)) if self.session_id else 0.0
            return {"phase": self.phase, "session_id": self.session_id, "direction": self.direction,
                    "remaining_seconds": remaining, "blocked_reason": self._blocked,
                    "conflicting_track_ids": sorted(self._conflicts),
                    "pending_employee_ids": sorted(self._pending), "results": dict(self.results),
                    "admitted_employee_ids": sorted(self._admitted),
                    "same_identity_mode": self.policy.same_identity_mode,
                    "resolved_same_identity_pairs": dict(self._resolved_pairs),
                    "session_report": [{k: v for k, v in row.items() if k != 'terminal'}
                                       for row in self._report.values()],
                    "session_report_truncated": self._report_overflow,
                    "mode": "DEMO", "attendance_allowed": False}

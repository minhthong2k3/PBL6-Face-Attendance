"""Opt-in early per-track completion; geometry alone parks committed faces.

Completed tracks normally skip recognition/PAD. Loss, ambiguous association,
invalid geometry, a gap or a competing live match restores full analysis.
A replacement without any of those signals can still go undetected.
"""
from .kiosk import WindowsSessionController
from .vendor.attendance_tracking.evidence import EvidenceBank


class EarlySessionController(WindowsSessionController):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if not self.policy.early_commit_per_track:
            raise ValueError("Early controller requires explicit opt-in")
        self._stable = {}
        self._parked = {}
        self._final_refusals = {}
        self._unresolved = set()
        self._waiting = set()
        self._saved_report = []
        self._lifecycle_overflow = False
        self._ended_at = None

    def start(self, direction):
        with self._lock:
            self._advance_locked()
            if self.phase not in {"COLLECTING", "FINALIZING", "DRAINING", "FAULT"}:
                self._stable.clear()
                self._parked.clear()
                self._final_refusals.clear()
                self._unresolved.clear()
                self._waiting.clear()
                self._saved_report.clear()
                self._lifecycle_overflow = False
                self._ended_at = None
            return super().start(direction)

    def _reset_evidence(self, reason):
        super()._reset_evidence(reason)
        self._stable.clear()
        self._parked.clear()
        self._final_refusals.clear()
        self._waiting.clear()

    def completed_track(self, track_id, captured_at, *, association_ok=True, lost=False):
        """Only a geometric continuation, never a fresh biometric assertion."""
        with self._lock:
            self._advance_locked()
            old = self._parked.get(track_id)
            if (self._decision_phase() and old and association_ok and not lost
                    and 0 < captured_at - old[1] <= self.policy.max_identity_gap_seconds):
                # A match in a second box can indicate two people swapped
                # positions without breaking either geometric track.
                if self._batch and any(
                        o.track_id != track_id and o.recognition_ok and o.identity == old[0]
                        and o.pad_ok and not o.analysis_skipped for o in self._batch.observations):
                    return None
                return old[0]
            return None

    def _archive_completed(self, tid, observed_identity=None, *, interrupted=False):
        row = self._report.get(tid)
        if row and (row.get('status') in {'COMMITTED', 'VERIFIED'} or (
                row.get('terminal') and (interrupted or (observed_identity is not None
                and row.get('identity') != observed_identity)))):
            if len(self._saved_report) < EvidenceBank.MAX_TRACKS:
                self._saved_report.append(dict(row, historical=True))
            else:
                self._lifecycle_overflow = True
            del self._report[tid]

    def _prepare_batch_locked(self, batch):
        current = {o.track_id for o in batch.observations}
        lost = (self._present - current) | set(batch.lost_track_ids)
        for tid in lost:
            self._stable.pop(tid, None)
            self._parked.pop(tid, None)
            self._final_refusals.pop(tid, None)
        # Dropping one face of an unresolved duplicate (even for one frame)
        # cannot turn its peer's conflicting votes into a valid write. The
        # accepted half of a resolved live/rejected pair is not in _conflicts.
        if self._batch and self._conflicts:
            missing = lost | {o.track_id for o in batch.observations if not o.recognition_ok}
            affected = {o.identity for o in self._batch.observations
                        if o.track_id in missing and o.track_id in self._conflicts}
            for o in batch.observations:
                if (o.track_id in self._conflicts and o.identity in affected
                        and o.identity not in self.results):
                    self._stable.pop(o.track_id, None)
                    self.evidence.reset(o.track_id, reason='SAME_ID_CONFLICT')
                    self.rejections.reset(o.track_id)
        self._waiting.clear()
        for o in batch.observations:
            tid = o.track_id
            parked = self._parked.get(tid)
            if (parked and o.association_ok and o.quality_ok
                    and (o.analysis_skipped or (EvidenceBank._context_valid(o) and o.identity == parked[0]))
                    and 0 < o.captured_at - parked[1] <= self.policy.max_identity_gap_seconds):
                # A matching recheck preserves only the original receipt.
                self._parked[tid] = (parked[0], o.captured_at)
                continue
            # Never inherit an old committed row when a geometric ID is reused.
            if parked:
                self.evidence.reset(tid, reason='COMPLETED_TRACK_INTERRUPTED')
                self.rejections.reset(tid)
            self._parked.pop(tid, None)
            refused = self._final_refusals.get(tid)
            if (refused and EvidenceBank._context_valid(o) and o.identity == refused[0]
                    and 0 < o.captured_at - refused[1] <= self.policy.max_identity_gap_seconds):
                # This track has a final business decision. Keep analyzing it
                # while another participant is pending, but do not retry a write.
                self._final_refusals[tid] = (refused[0], o.captured_at)
                continue
            self._final_refusals.pop(tid, None)
            self._archive_completed(tid, o.identity if o.recognition_ok else None, interrupted=True)
            if len(self._unresolved) < EvidenceBank.MAX_TRACKS:
                self._unresolved.add(tid)
            elif tid not in self._unresolved:
                self._lifecycle_overflow = True
            valid = (not o.analysis_skipped and EvidenceBank._context_valid(o)
                     and o.pad_score >= self.evidence.policy.hard_pad_floor
                     and o.identity in self.employee_ids)
            if not valid:
                self._stable.pop(tid, None)
                continue
            old = self._stable.get(tid)
            since = (old[1] if old and old[0] == o.identity
                     and 0 < o.captured_at - old[2] <= self.policy.max_identity_gap_seconds
                     else o.captured_at)
            self._stable[tid] = (o.identity, since, o.captured_at)

    def _collect_observation_locked(self, observation):
        if observation.analysis_skipped or observation.track_id in self._parked:
            return False
        # A new/interrupted track must qualify on its own even if that identity
        # already received a final result. The result itself will not be retried.
        return observation.track_id not in self._final_refusals

    def _resolve_conflicts(self, batch, now):
        super()._resolve_conflicts(batch, now)
        # A parked box has no fresh biometric proof. Its historical identity
        # may veto a duplicate, never authorize or verify another visible box.
        parked = {self._parked[o.track_id][0] for o in batch.observations
                  if o.track_id in self._parked}
        if not parked:
            return
        for o in batch.observations:
            if o.track_id not in self._parked and o.recognition_ok and o.identity in parked:
                self._conflicts.add(o.track_id)
                self._resolved_pairs.pop(o.track_id, None)

    def _stable_candidate(self, tid, identity, frame_id):
        candidate = self.evidence.candidate(tid, self.monotonic())
        stable = self._stable.get(tid)
        if (not stable or stable[0] != identity
                or stable[2] - stable[1] < self.policy.min_stable_identity_seconds
                or not candidate or candidate['identity'] != identity
                or candidate['latest'].frame_id != frame_id
                or not candidate['latest'].pad_ok
                or candidate['latest'].analysis_skipped
                or self.monotonic() - candidate['latest'].captured_at > self.policy.max_frame_age_seconds):
            return None
        return candidate

    def _update_report(self, batch):
        super()._update_report(batch)
        for o in batch.observations:
            row = self._report.get(o.track_id)
            if not row or row.get('terminal'):
                continue
            if (o.track_id in self._conflicts
                    and any(identity == o.identity for identity, _ in self._parked.values())
                    and self.rejections.candidate(o.track_id, o.identity, batch.frame_id, self.monotonic())):
                row.update(status='BLOCKED', reason='SAME_ID_SPOOF_BLOCKED')
            if row['reason'] in {'evidence_ready', 'soft_pad_grace'}:
                stable = self._stable.get(o.track_id)
                if (not stable or stable[0] != o.identity
                        or stable[2] - stable[1] < self.policy.min_stable_identity_seconds):
                    row.update(status='PENDING', reason='STABILIZING')

    def _finish_report(self):
        # A completed session must not leave an in-progress instruction on screen.
        final_reasons = {'STABILIZING': 'NO_VALID_EVIDENCE',
                         'WAITING_IN_WINDOW': 'OUTSIDE_IN_WINDOW',
                         'WAITING_OUT_WINDOW': 'OUTSIDE_OUT_WINDOW'}
        for row in self._report.values():
            if not row.get('terminal') and row['reason'] in final_reasons:
                row['reason'] = final_reasons[row['reason']]
        super()._finish_report()

    def _eligible_locked(self, track_id, identity, frame_id):
        if track_id in self._waiting or not self._stable_candidate(track_id, identity, frame_id):
            return None
        return super()._eligible_locked(track_id, identity, frame_id)

    def _park(self, tid, identity):
        self._parked[tid] = (identity, self._batch.captured_at)
        self._unresolved.discard(tid)
        self._stable.pop(tid, None)
        self.evidence.reset(tid, reason='TRACK_COMPLETED')
        self.rejections.reset(tid)

    def _after_result_locked(self, track_id, identity, result):
        if result.get('status') == 'COMMITTED':
            self._park(track_id, identity)
        elif result.get('status') not in {'REJECTED', 'ERROR'}:
            self._finish_refusal(track_id, identity)

    def _finish_refusal(self, track_id, identity):
        self._final_refusals[track_id] = (identity, self._batch.captured_at)
        self._unresolved.discard(track_id)
        self._stable.pop(track_id, None)
        self.evidence.reset(track_id, reason='BUSINESS_DECISION_FINAL')
        self.rejections.reset(track_id)

    def finalize_ready(self):
        with self._lock:
            self._advance_locked()
            self._waiting.clear()
            batch = self._batch
            if not self._decision_phase() or batch is None or self._blocked:
                return []
            # Read-only scheduling probe. The writer still rechecks in its
            # transaction. No durable rejection is made while a window can open.
            waiter = getattr(self.store, 'wait_for_window', None)
            if waiter is not None:
                for o in batch.observations:
                    if (o.identity not in self.results and o.track_id not in self._conflicts
                            and self._stable_candidate(o.track_id, o.identity, batch.frame_id)):
                        remaining = self.policy.deadline_seconds - (self.monotonic() - self._started)
                        waiting = waiter(o.identity, self.direction, remaining)
                        if waiting:
                            action = waiting if self.direction == 'AUTO' else self.direction
                            self._waiting.add(o.track_id)
                            self._report[o.track_id].update(status='PENDING',
                                reason='WAITING_IN_WINDOW' if action == 'IN' else 'WAITING_OUT_WINDOW')
        outcomes = super().finalize_ready()
        with self._lock:
            self._advance_locked()
            if not self._decision_phase() or self._blocked:
                return outcomes
            self._resolve_conflicts(self._batch, self.monotonic())
            for o in self._batch.observations:
                saved = self.results.get(o.identity)
                if (o.track_id in self._unresolved and saved
                        and saved.get('status') not in {'REJECTED', 'ERROR'}
                        and o.track_id not in self._conflicts
                        and self._stable_candidate(o.track_id, o.identity, self._batch.frame_id)):
                    committed = saved['status'] == 'COMMITTED'
                    self._report[o.track_id] = dict(track_id=o.track_id, identity=o.identity,
                        status='VERIFIED' if committed else 'BLOCKED',
                        reason='ALREADY_COMMITTED' if committed else saved['status'],
                        terminal=True, notice=None)
                    if committed:
                        self._park(o.track_id, o.identity)
                    else:
                        self._finish_refusal(o.track_id, o.identity)
            # Low PAD history is intentionally NOT a latch. A track may recover
            # with fresh evidence; only unresolved participants keep the session.
            # A final refusal (e.g. no schedule) is also a completed decision.
            # Unknown/low-PAD/waiting faces have no final result and stay pending.
            if (self.results
                    and not self._unresolved and not self._pending
                    and not self._lifecycle_overflow and not self._report_overflow):
                self._ended_at = self.monotonic()
                self.phase = 'SUMMARY'
                self._blocked = 'ALL_TRACKS_COMPLETED'
                self._finish_report()
        return outcomes

    def status(self):
        with self._lock:
            state = super().status()
            if self.session_id and state['phase'] in {'SUMMARY', 'FAULT'} and self._ended_at is None:
                self._ended_at = self.monotonic()
            elapsed = max(0., (self._ended_at if self._ended_at is not None else self.monotonic()) - self._started)
            state.update(early_commit_per_track=True,
                         elapsed_seconds=elapsed if self.session_id else 0.,
                         ended_early=state['blocked_reason'] == 'ALL_TRACKS_COMPLETED')
            if state['phase'] in {'SUMMARY', 'FAULT'}:
                state['remaining_seconds'] = 0.
            state['session_report'] = [
                {k: v for k, v in row.items() if k != 'terminal'} for row in self._saved_report
            ] + state['session_report']
            state['session_report_truncated'] |= self._lifecycle_overflow
            return state

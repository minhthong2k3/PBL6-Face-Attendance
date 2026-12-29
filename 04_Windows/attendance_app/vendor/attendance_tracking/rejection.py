"""Fresh per-track hard PAD rejection for the opt-in two-face pilot.

This is not a phone detector or calibrated spoof probability. It only allows
the explicitly approved same-ID exception after repeated strong rejections.
No observation/history is transferred between faces. The session validates
frame/session/time watermarks before calling this bank.
"""
from collections import deque
from .evidence import EvidenceBank


class RejectionBank:
    def __init__(self, policy):
        self.policy = policy
        self.tracks = {}

    def reset(self, track_id=None):
        if track_id is None:
            self.tracks.clear()
        else:
            self.tracks.pop(track_id, None)

    def observe(self, obs):
        p = self.policy
        if (not EvidenceBank._context_valid(obs) or obs.pad_ok
                or obs.pad_score >= p.hard_pad_floor
                or obs.completed_at - obs.captured_at > p.max_age_seconds):
            self.reset(obs.track_id)
            return
        old = self.tracks.get(obs.track_id)
        if old is None or old['identity'] != obs.identity:
            if len(self.tracks) >= EvidenceBank.MAX_TRACKS:
                self.tracks.pop(min(self.tracks))
            old = {'identity': obs.identity, 'samples': deque(maxlen=5), 'latest': obs}
            self.tracks[obs.track_id] = old
        old['latest'] = obs
        samples = old['samples']
        while samples and obs.completed_at - samples[0].captured_at > p.window_seconds:
            samples.popleft()
        if not samples or obs.captured_at - samples[-1].captured_at >= p.min_interval:
            samples.append(obs)

    def candidate(self, track_id, identity, frame_id, now):
        old = self.tracks.get(track_id)
        if old is None or old['identity'] != identity:
            return False
        p, samples, last = self.policy, old['samples'], old['latest']
        fresh = [s for s in samples if 0 <= now - s.captured_at <= p.window_seconds]
        return bool(len(fresh) >= p.required_samples
                    and last.frame_id == frame_id
                    and last.completed_at <= now
                    and 0 <= now - last.captured_at <= p.max_age_seconds
                    and now - fresh[-1].captured_at <= p.max_age_seconds
                    and fresh[-1].captured_at - fresh[0].captured_at >= p.min_span)

"""Fresh biometric evidence, never UI-cache votes or positional identity.

Callers bind observations to session/profile and the same detection/frame,
check identity conflicts across the WHOLE frame, and enforce admission rules.
"""

from collections import deque
from dataclasses import dataclass, field
from math import ceil, isfinite


@dataclass(frozen=True)
class EvidencePolicy:
    required_samples: int = 3
    min_interval: float = 0.5
    min_span: float = 1.0
    window_seconds: float = 3.0
    max_age_seconds: float = 1.0
    mode: str = "strict_v1"
    vote_limit: int = 5
    hard_pad_floor: float = 0.5
    soft_pad_grace_seconds: float = 0.0

    @classmethod
    def windows_relaxed(cls, *, hard_pad_floor=0.5):
        """Explicit experimental Windows policy; legacy callers stay strict.

        A short soft-PAD dip may use recent positive evidence. This never
        waives identity, geometry, association, hard PAD or frame freshness.
        """
        return cls(required_samples=2, min_interval=0.3, min_span=0.3,
                   window_seconds=4.0, max_age_seconds=1.5,
                   mode="rolling_2of5_v3", vote_limit=5,
                   hard_pad_floor=hard_pad_floor, soft_pad_grace_seconds=0.6)

    def __post_init__(self):
        if self.mode not in {"strict_v1", "rolling_3of5_v2", "rolling_2of5_v3"}:
            raise ValueError("Unknown evidence policy")
        if type(self.vote_limit) is not int or not 1 <= self.vote_limit <= 1000:
            raise ValueError("vote_limit must be a positive bounded integer")
        if not isfinite(self.hard_pad_floor) or not 0 <= self.hard_pad_floor <= 1:
            raise ValueError("Invalid hard PAD floor")
        if self.mode == "rolling_3of5_v2" and (self.required_samples != 3 or self.vote_limit != 5):
            raise ValueError("rolling_3of5_v2 requires three positives among at most five votes")
        if self.mode == "rolling_2of5_v3" and (self.required_samples != 2 or self.vote_limit != 5):
            raise ValueError("rolling_2of5_v3 requires two positives among at most five votes")
        if type(self.required_samples) is not int or self.required_samples < 1:
            raise ValueError("required_samples must be a positive integer")
        for name in ("min_interval", "window_seconds", "max_age_seconds"):
            if not isfinite(getattr(self, name)) or getattr(self, name) <= 0:
                raise ValueError(f"{name} must be finite and positive")
        if not isfinite(self.min_span) or not 0 <= self.min_span <= self.window_seconds:
            raise ValueError("min_span must be finite and inside the evidence window")
        if (self.required_samples - 1) * self.min_interval > self.window_seconds:
            raise ValueError("Required samples cannot fit into the evidence window")
        if ceil(self.window_seconds / self.min_interval) > 1000:
            raise ValueError("Policy would retain too many samples")
        if (not isfinite(self.soft_pad_grace_seconds)
                or not 0 <= self.soft_pad_grace_seconds <= self.max_age_seconds):
            raise ValueError("Soft PAD grace must be finite, nonnegative and no longer than freshness")
        if self.mode != "rolling_2of5_v3" and self.soft_pad_grace_seconds != 0:
            raise ValueError("Soft PAD grace requires explicit rolling_2of5_v3 opt-in")


@dataclass(frozen=True)
class Observation:
    track_id: int
    frame_id: int
    captured_at: float
    completed_at: float
    identity: str | None
    recognition_score: float | None
    pad_score: float | None
    recognition_ok: bool
    pad_ok: bool
    quality_ok: bool
    association_ok: bool = True
    analysis_skipped: bool = False


@dataclass
class _Evidence:
    samples: deque = field(default_factory=deque)
    last_frame_id: int = -1
    last_captured_at: float = float("-inf")
    last_completed_at: float = float("-inf")
    last_observation: Observation | None = None
    last_accepted_observation: Observation | None = None
    identity: str | None = None
    reason: str = "no_samples"

    def clear(self, reason: str):
        self.samples.clear()
        self.last_accepted_observation = None
        self.identity = None
        self.reason = reason


class EvidenceBank:
    MAX_TRACKS = 64

    def __init__(self, policy: EvidencePolicy | None = None):
        self.policy = policy or EvidencePolicy()
        self._tracks: dict[int, _Evidence] = {}
        self._retired_id_floor = -1

    def reset(self, track_id: int | None = None, reason: str = "reset") -> None:
        """Clear eligibility, preserve replay watermarks. Never recycle IDs.

        New camera boot/frame numbering requires a new bank after invalidating
        the prior session. Track IDs supplied by LightweightTracker increase.
        """
        targets = self._tracks.values() if track_id is None else [self._tracks.get(track_id)]
        for state in targets:
            if state is not None:
                state.clear(reason)

    def _trim(self, state: _Evidence, now: float):
        while state.samples and now - state.samples[0].captured_at > self.policy.window_seconds:
            state.samples.popleft()

    @staticmethod
    def _context_valid(obs: Observation) -> bool:
        return bool(obs.quality_ok and obs.association_ok and obs.recognition_ok
                    and isinstance(obs.identity, str) and obs.identity.strip()
                    and obs.identity.strip() == obs.identity and obs.identity.casefold() != "unknown"
                    and obs.recognition_score is not None and isfinite(obs.recognition_score)
                    and obs.pad_score is not None and isfinite(obs.pad_score)
                    and -1.000001 <= obs.recognition_score <= 1.000001 and 0 <= obs.pad_score <= 1)

    @classmethod
    def _accepted(cls, obs: Observation) -> bool:
        return bool(cls._context_valid(obs) and obs.pad_ok)

    def _positives(self, state):
        return [sample for sample in state.samples if self._accepted(sample)]

    def observe(self, observation: Observation) -> None:
        if type(observation.track_id) is not int or observation.track_id < 0:
            raise ValueError("track_id must be a nonnegative integer")
        if observation.track_id <= self._retired_id_floor:
            return
        if observation.track_id not in self._tracks and len(self._tracks) >= self.MAX_TRACKS:
            oldest = min(self._tracks)
            del self._tracks[oldest]
            self._retired_id_floor = oldest
            if observation.track_id <= self._retired_id_floor:
                return
        state = self._tracks.setdefault(observation.track_id, _Evidence())
        if type(observation.frame_id) is not int or observation.frame_id < 0:
            state.clear("invalid_frame_id")
            return
        if observation.frame_id <= state.last_frame_id:
            if observation != state.last_observation:
                state.clear("replayed_or_conflicting_frame")
            return
        # Burn the ID even on failure. Reintroducing it cannot create a vote.
        state.last_frame_id = observation.frame_id
        if (not isfinite(observation.captured_at) or not isfinite(observation.completed_at)
                or observation.completed_at < observation.captured_at
                or observation.captured_at <= state.last_captured_at
                or observation.completed_at < state.last_completed_at):
            state.last_observation = observation
            state.clear("invalid_or_out_of_order_timestamp")
            return
        state.last_captured_at = observation.captured_at
        state.last_completed_at = observation.completed_at
        state.last_observation = observation
        self._trim(state, observation.completed_at)
        if observation.completed_at - observation.captured_at > self.policy.max_age_seconds:
            state.clear("stale_inference")
            return
        # Hard failures invalidate history even between scheduled votes. Only a
        # soft PAD rejection may retain history in the explicitly opted-in pilot.
        rolling = self.policy.mode in {"rolling_3of5_v2", "rolling_2of5_v3"}
        if not self._context_valid(observation):
            reason = ("quality_failed" if not observation.quality_ok else
                      "association_failed" if not observation.association_ok else
                      "recognition_failed" if not observation.recognition_ok else "invalid_evidence")
            state.clear(reason if rolling else "new_observation_failed")
            return
        if rolling and observation.pad_score < self.policy.hard_pad_floor:
            state.clear("hard_pad_failed")
            return
        if not rolling and not observation.pad_ok:
            state.clear("new_observation_failed")
            return
        if state.identity != observation.identity:
            state.clear("identity_changed")
            state.identity = observation.identity
        if self._accepted(observation):
            # Real observations between the scheduled votes may end a dip, but
            # never add a vote. Failed frames cannot refresh this watermark.
            state.last_accepted_observation = observation
        if not state.samples or observation.captured_at - state.samples[-1].captured_at >= self.policy.min_interval:
            state.samples.append(observation)
        state.reason = "collecting" if observation.pad_ok else "soft_pad_failed"
        # Both positive AND negative votes use the same cadence: never pick only
        # successful frames to fill the window. UI reads cannot add any vote.
        maximum = self.policy.vote_limit if rolling else ceil(self.policy.window_seconds / self.policy.min_interval) + 1
        while len(state.samples) > maximum:
            state.samples.popleft()

    def candidate(self, track_id: int, now: float) -> dict | None:
        """Recheck freshness at decision time, not only inference completion."""
        if not isfinite(now):
            return None
        state = self._tracks.get(track_id)
        if state is None:
            return None
        self._trim(state, now)
        last = state.last_observation
        positives = self._positives(state)
        if (last is None or now < last.completed_at or len(positives) < self.policy.required_samples
                or state.identity is None):
            return None
        soft_pad_grace_used = False
        if not self._accepted(last):
            accepted = state.last_accepted_observation
            if (self.policy.mode != "rolling_2of5_v3"
                    or not self._context_valid(last)
                    or last.pad_score < self.policy.hard_pad_floor
                    or accepted is None or accepted.identity != state.identity
                    or now < accepted.completed_at
                    or now - accepted.captured_at > self.policy.soft_pad_grace_seconds):
                return None
            soft_pad_grace_used = True
        if (self.policy.mode in {"rolling_3of5_v2", "rolling_2of5_v3"}
                and last.pad_score < self.policy.hard_pad_floor):
            return None
        first, counted_last = positives[0], positives[-1]
        if (now - last.captured_at > self.policy.max_age_seconds
                or now - counted_last.captured_at > self.policy.max_age_seconds
                or counted_last.captured_at - first.captured_at < self.policy.min_span):
            return None
        result = {"identity": state.identity, "track_id": track_id,
                "frame_ids": [sample.frame_id for sample in positives],
                "sample_count": len(positives), "vote_count": len(state.samples),
                "policy_id": self.policy.mode,
                "first_captured_at": first.captured_at,
                "last_captured_at": counted_last.captured_at, "latest": last}
        if self.policy.mode == "rolling_2of5_v3":
            result["soft_pad_grace_used"] = soft_pad_grace_used
        return result

    def state(self, now: float) -> dict:
        """Small UI diagnostics, not a replacement for admission-time check."""
        result = {}
        for tid, state in self._tracks.items():
            candidate = self.candidate(tid, now)
            eligible = candidate is not None
            reason = state.reason
            if eligible:
                reason = "soft_pad_grace" if candidate.get("soft_pad_grace_used") else "evidence_ready"
            elif state.samples and state.last_observation and now - state.last_observation.captured_at > self.policy.max_age_seconds:
                reason = "evidence_expired"
            result[tid] = {"sample_count": len(self._positives(state)), "reason": reason,
                           "vote_count": len(state.samples), "required_samples": self.policy.required_samples,
                           "vote_limit": self.policy.vote_limit, "policy_id": self.policy.mode,
                           "eligible": eligible}
        return result

"""Admin warning rules. Independent of attendance admission and pair resolution."""

SPOOF_WARNING_THRESHOLD = 0.002
STRONG_SAMPLES = 5
SAMPLE_INTERVAL = 0.5
WINDOW_SECONDS = 3.0
REVIEW_FRAMES = 10


def strong_window(times):
    """Check for a qualifying chain ending at the current low sample.

    Keep every raw timestamp. Anchoring the whole stream at an earlier vote
    can miss a valid window after that vote expires.
    """
    if len(times) < STRONG_SAMPLES:
        return False
    # From the right, each latest possible predecessor gives the next
    # predecessor the most room. The deque has already been trimmed to 3 s.
    last = times[-1]
    count = 1
    for previous in reversed(times):
        if last - previous >= SAMPLE_INTERVAL:
            count += 1
            if count >= STRONG_SAMPLES:
                return True
            last = previous
    return False


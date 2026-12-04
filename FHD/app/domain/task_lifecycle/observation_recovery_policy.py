"""Bounded backoff and metadata keys for observation receipt readback."""

from __future__ import annotations

PENDING = "observation_recovery_pending"
RECOVERY = "observation_recovery"
BASE_DELAY_SECONDS = 5
MAX_DELAY_SECONDS = 300
MAX_BACKOFF_EXPONENT = 6


def next_recovery_delay(attempts: int) -> float:
    """Exponential backoff with a fixed ceiling; no wall-clock dependency."""
    exponent = max(0, min(int(attempts), MAX_BACKOFF_EXPONENT))
    return float(min(MAX_DELAY_SECONDS, BASE_DELAY_SECONDS * 2**exponent))

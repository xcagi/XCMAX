"""Canonical task states. Business code must transition through these rules."""

from __future__ import annotations

from typing import Literal, get_args

TaskState = Literal[
    "created",
    "queued",
    "running",
    "waiting_approval",
    "waiting_input",
    "waiting_auth",
    "paused",
    "blocked",
    "unknown",
    "succeeded",
    "failed",
    "timed_out",
    "cancelled",
    "rejected",
]

STATES: frozenset[str] = frozenset(get_args(TaskState))

TERMINAL = frozenset({"succeeded", "failed", "timed_out", "cancelled", "rejected"})

# failed/timed_out → queued is listed here and still requires retryable=True.
_ALLOWED: dict[str, frozenset[str]] = {
    "created": frozenset({"queued"}),
    # High-risk work is queued before any worker runs, then parks for a person.
    # Rejection is also legal from the queue so a refused task cannot be claimed.
    "queued": frozenset(
        {
            "running",
            "waiting_approval",
            "waiting_input",
            "waiting_auth",
            "paused",
            "blocked",
            # Admission failure or expiry can precede worker execution.
            "failed",
            "timed_out",
            "cancelled",
            "rejected",
        }
    ),
    "running": frozenset(
        {
            "waiting_approval",
            "waiting_input",
            "waiting_auth",
            "paused",
            "blocked",
            "unknown",
            "succeeded",
            "failed",
            "timed_out",
            "cancelled",
        }
    ),
    "waiting_approval": frozenset({"queued", "paused", "blocked", "rejected", "cancelled"}),
    "waiting_input": frozenset({"queued", "paused", "blocked", "cancelled"}),
    "waiting_auth": frozenset({"queued", "paused", "blocked", "cancelled"}),
    "paused": frozenset(
        {"queued", "waiting_approval", "waiting_input", "waiting_auth", "blocked", "cancelled"}
    ),
    "blocked": frozenset({"queued", "cancelled"}),
    # An unresolved effect is neither failure nor approval. Only the existing
    # receipt reconciliation path may settle it; generic retry cannot reopen it.
    "unknown": frozenset(),
    "succeeded": frozenset(),
    "failed": frozenset({"queued"}),
    "timed_out": frozenset({"queued"}),
    "cancelled": frozenset(),
    "rejected": frozenset(),
}

NON_RETRYABLE_CODES = frozenset(
    {
        "permission_denied",
        "invalid_params",
        "approval_rejected",
        "business_rule",
    }
)

# Delay(n) = min(1 * 2^(n-1), 30), n starts at 1. Callers apply jitter.
DEFAULT_MAX_ATTEMPTS = 3
DEFAULT_MAX_WAIT_SECONDS = 30.0


def transition_allowed(
    current: str,
    target: str,
    *,
    retryable: bool = False,
) -> bool:
    """Return whether a business transition is legal.

    Same-state is not a transition. Retry edges require ``retryable``.
    ``running → queued`` is intentionally absent: only the scheduler recovery
    path may requeue an attempt that never opened a side effect.
    """
    if current not in _ALLOWED or target not in STATES:
        return False
    if target not in _ALLOWED[current]:
        return False
    if current in {"failed", "timed_out"} and target == "queued":
        return bool(retryable)
    return True


def retry_delay_seconds(retry_number: int, *, max_wait: float = DEFAULT_MAX_WAIT_SECONDS) -> float:
    """Backoff for the Nth retry. ``retry_number`` starts at 1."""
    step = max(1, int(retry_number))
    return float(min(2 ** (step - 1), max_wait))

"""Pure claim binding rules for verified desktop relay executions."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any


def claim_matches_task(claim: Any, task: dict[str, Any], digest: Callable[[Any], str]) -> bool:
    """A consumed claim is valid only for the exact task it was issued for."""
    return bool(
        getattr(claim, "task_id", None) == task.get("task_id")
        and getattr(claim, "user_id", None) == task.get("created_by_user_id")
        and getattr(claim, "kind", None) == task.get("kind")
        and digest(task.get("payload") or {}) == getattr(claim, "payload_sha256", None)
    )

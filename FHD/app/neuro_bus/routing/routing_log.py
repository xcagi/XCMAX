"""Persist routing observations in host SQL; JSONL is an optional export only."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any


def observation_only(row: dict[str, Any]) -> bool:
    """An unlabelled observation cannot become a reward or accuracy label."""
    extra = row.get("extra")
    return row.get("outcome") == "complexity_observed" or (
        isinstance(extra, dict)
        and (extra.get("source") == "task_complexity" or extra.get("training_eligible") is False)
    )


def _default_log_path() -> Path:
    from app.neuro_bus.routing.policy_paths import resolve_policy_file

    return resolve_policy_file("routing_decisions.jsonl", for_write=True)


def append_routing_decision(
    trace_id: str | None,
    features: list[float],
    action: str,
    latency_ms: float,
    outcome: str,
    reward: float | None = None,
    extra: dict[str, Any] | None = None,
    sla_hit: bool | None = None,
    success: bool | None = None,
) -> dict[str, Any]:
    row = {
        "ts": time.time(),
        "trace_id": trace_id,
        "features": features,
        "action": action,
        "latency_ms": latency_ms,
        "outcome": outcome,
        "reward": reward,
        "extra": extra or {},
        "sla_hit": sla_hit,
        "success": success,
    }
    from app.infrastructure.neuro_learning import get_learning_store

    result = get_learning_store().append(row)
    # Explicit legacy export remains compatible with offline tooling, but is
    # never used to acknowledge a failed SQL write or as the learner's source.
    if export_path := os.environ.get("XCAGI_ROUTING_LOG_PATH"):
        path = Path(export_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
    return result

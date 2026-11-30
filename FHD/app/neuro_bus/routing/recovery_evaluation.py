"""Pure holdout scoring shared by recovery advice and the existing learner.

The caller supplies independently checked original SQL observations. These
scores grant no tool authority and never update the contextual-bandit weights.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any


def _time(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed
    except ValueError:
        return None


def evaluate_recovery_strategy(
    observations: list[dict[str, Any]],
    *,
    training_family: str,
    training_finished_at: str,
) -> dict[str, Any]:
    """Count independent later task families, never children of the training task."""
    cutoff = _time(training_finished_at)
    families: dict[str, list[dict[str, Any]]] = {}
    if cutoff is not None:
        for row in observations:
            family = row.get("root_family")
            occurred = _time(row.get("baseline_started_at"))
            if (
                not isinstance(family, str)
                or not family
                or family == training_family
                or occurred is None
                or occurred <= cutoff
                or row.get("baseline_success") is not False
            ):
                continue
            families.setdefault(family, []).append(row)
    accepted: list[dict[str, Any]] = []
    for family, rows in sorted(families.items()):
        # A second successful child cannot hide a failed or unknown sibling.
        if any(type(row.get("success")) is not bool for row in rows):
            continue
        accepted.append(
            {
                "root_family": family,
                "success": all(row["success"] for row in rows),
                "run_ids": sorted({str(row["run_id"]) for row in rows}),
            }
        )
    count = len(accepted)
    rate = sum(row["success"] for row in accepted) / count if count else 0.0
    return {
        "qualified": count >= 2 and rate >= 0.8 and rate - 0.0 >= 0.5,
        "independent_sample_count": count,
        "recovery_success_rate": rate,
        "baseline_success_rate": 0.0,
        "improvement": rate,
        "holdout_families": accepted,
    }

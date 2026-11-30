"""Retort evaluation contracts shared by host dispatch and GEPA; no runtime state."""

from __future__ import annotations

import hashlib
import json
import math
import re
from typing import Any


def digest(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(
            value,
            sort_keys=True,
            ensure_ascii=False,
            separators=(",", ":"),
            allow_nan=False,
        ).encode()
    ).hexdigest()


def validate_evaluation_partitions(trainset, valset, holdout):
    """Seal distinct source groups, not just differently named copies of a task."""
    partitions = (trainset, valset, holdout)
    ids = [{str(row.get("id") or "") for row in rows} for rows in partitions]
    groups = [
        {str(row.get("source_group") or row.get("id") or "") for row in rows} for rows in partitions
    ]
    if (
        any(not rows or len(rows) > 100 for rows in partitions)
        or any("" in group for group in ids + groups)
        or any(len(group) != len(rows) for group, rows in zip(ids, partitions))
        or any(groups[i] & groups[j] or ids[i] & ids[j] for i in range(3) for j in range(i))
    ):
        raise ValueError("separate nonempty training, validation and holdout tasks required")


def dispatch_holdout_verdict(trainset, valset, holdout, *, baseline, candidate):
    """Calibrate recorded selected employees; this never proves a new dispatch wins."""
    validate_evaluation_partitions(trainset, valset, holdout)
    keys = {"match", "verified_quality", "capacity", "efficiency"}
    for weights in (baseline, candidate):
        if (
            set(weights) != keys
            or any(
                type(v) not in (float, int) or not math.isfinite(v) or v <= 0
                for v in weights.values()
            )
            or abs(sum(weights.values()) - 1) > 1e-8
        ):
            raise ValueError("invalid dispatch calibration weights")
    for row in trainset + valset + holdout:
        if (
            type(row.get("success")) is not bool
            or not row.get("employee_id")
            or not re.fullmatch(r"[0-9a-f]{64}", str(row.get("evidence_sha256", "")))
            or set(row.get("features", {})) != keys
            or any(
                type(v) not in (float, int) or not math.isfinite(v) or not 0 <= v <= 1
                for v in row["features"].values()
            )
        ):
            raise ValueError("verified selected-employee observations required")

    def scores(weights):
        return [
            1 - (sum(row["features"][key] * weights[key] for key in keys) - row["success"]) ** 2
            for row in holdout
        ]

    old, new = scores(baseline), scores(candidate)
    improved = all(a <= b + 1e-10 for a, b in zip(old, new)) and sum(new) > sum(old) + 1e-6
    return {
        "status": "candidate_for_approval" if improved else "no_verified_improvement",
        "measurement": "selected_employee_outcome_calibration",
        "automatically_applied": False,
        "holdout_digest": digest(holdout),
        "baseline_scores": old,
        "candidate_scores": new,
    }


def dispatch_experiment_verdict(control, treatment, *, rollback=False):
    """Fixed-size real A/B windows, with cost/time guardrails and no optional peeking."""
    from scipy.stats import fisher_exact

    size = 10 if rollback else 20
    groups = (control[:20], treatment[:size])
    if len(groups[0]) < 20 or len(groups[1]) < size:
        return {"status": "insufficient_evidence"}
    if any(
        type(row.get("success")) is not bool
        or not re.fullmatch(r"[0-9a-f]{64}", str(row.get("evidence_sha256", "")))
        or any(
            type(row.get(key)) not in (int, float) or not math.isfinite(row[key]) or row[key] < 0
            for key in ("cost_units", "duration_ms")
        )
        for rows in groups
        for row in rows
    ):
        return {"status": "unverified_observation"}
    all_rows = groups[0] + groups[1]
    if len({row["source_group"] for row in all_rows}) != len(all_rows):
        return {"status": "overlapping_source_groups"}
    old, new = [sum(row["success"] for row in rows) for rows in groups]
    old_rate, new_rate = old / len(groups[0]), new / len(groups[1])
    pvalue = float(
        fisher_exact(
            [[new, len(groups[1]) - new], [old, len(groups[0]) - old]],
            alternative="less" if rollback else "greater",
        ).pvalue
    )
    ratios = {}
    for key in ("cost_units", "duration_ms"):
        before = sum(row[key] for row in groups[0]) / len(groups[0])
        after = sum(row[key] for row in groups[1]) / len(groups[1])
        ratios[key] = after / before if before else (1.0 if not after else float("inf"))
    if rollback:
        rejected = (new_rate < old_rate and pvalue < 0.05) or any(v > 2 for v in ratios.values())
        status = "rollback" if rejected else "continue"
    else:
        accepted = new_rate > old_rate and pvalue < 0.05 and all(v <= 1.1 for v in ratios.values())
        status = "promote" if accepted else "no_verified_improvement"
    return {
        "status": status,
        "control_success_rate": old_rate,
        "treatment_success_rate": new_rate,
        "pvalue": pvalue,
        "cost_time_within_guardrail": all(v <= (2 if rollback else 1.1) for v in ratios.values()),
        "evidence_sha256": digest(groups),
    }

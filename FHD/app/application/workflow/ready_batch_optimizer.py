"""Optional bounded SciPy/HiGHS optimization of an already eligible ready wave.

SciPy is locked through the existing server-api/scikit-learn extra. This adapter
owns no execution, authority, queue or dependency verdict. The original resource
policy remains the baseline and independently rechecks every solver proposal.
"""

from __future__ import annotations

import math
import threading
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from importlib import import_module
from typing import Any

from app.application.workflow.resource_policy import (
    ResourceDemand,
    resources_conflict,
    select_ready_batch,
)
from app.application.workflow.workflow_types import PlanGraph

_SOLVE_LOCK = threading.Lock()
_MAX_VARIABLES = 64
_MAX_SECONDS = 0.2
_MAX_SEARCH_NODES = 256


def _solver_api() -> tuple[Any, Any, Any, str]:
    scipy, optimize = import_module("scipy"), import_module("scipy.optimize")
    return optimize.milp, optimize.Bounds, optimize.LinearConstraint, str(scipy.__version__)


def select_optimized_ready_batch(
    plan: PlanGraph,
    ready_ids: Sequence[str],
    demands: Mapping[str, Sequence[ResourceDemand]],
    *,
    max_parallel: int,
    budget_units: int | None = None,
    costs: Mapping[str, int] | None = None,
    estimates: Mapping[str, Mapping[str, Any]] | None = None,
    priorities: Mapping[str, int] | None = None,
    deadlines: Mapping[str, float] | None = None,
    waiting_since: Mapping[str, float] | None = None,
    active_demands: Sequence[ResourceDemand] = (),
    completed: Sequence[str] = (),
    now: float | None = None,
    enabled: bool = True,
    time_limit_seconds: float = 0.05,
) -> dict[str, Any]:
    """Maximize declared soft utility only within the caller's ready set.

    Utility combines age in minutes, bounded priority/deadline urgency and a
    normalized remaining critical path. All scores are positive. This is a
    current-wave objective, never an optimal schedule or proof of completion.
    Unknown durations retain the original critical-path uncertainty report.
    """
    clock = datetime.now(UTC).timestamp() if now is None else now
    policy: dict[str, Any] = {
        "max_parallel": max_parallel,
        "budget_units": budget_units,
        "costs": costs,
        "estimates": estimates,
        "priorities": priorities,
        "deadlines": deadlines,
        "waiting_since": waiting_since,
        "active_demands": active_demands,
        "completed": completed,
        "now": clock,
    }
    baseline = select_ready_batch(plan, ready_ids, demands, **policy)
    ready = set(ready_ids)
    candidates = [node.node_id for node in plan.nodes if node.node_id in ready]
    observation: dict[str, Any] = {
        "solver": "scipy.optimize.milp/HiGHS",
        "version": "",
        "optimal": False,
        "scope": "ready_batch_only",
        "objective": "priority_deadline_age_critical_path",
        "candidate_count": len(candidates),
        "max_variables": _MAX_VARIABLES,
    }

    def fallback(status: str) -> dict[str, Any]:
        return {**baseline, "optimization": {**observation, "status": status, "used": "heuristic"}}

    if not enabled:
        return fallback("disabled")
    if len(candidates) > _MAX_VARIABLES or len(active_demands) > 2048:
        return fallback("size_limit")
    if len(candidates) < 3 or max_parallel < 2:
        return fallback("not_required")
    if (
        not isinstance(time_limit_seconds, (int, float))
        or isinstance(time_limit_seconds, bool)
        or not math.isfinite(time_limit_seconds)
        or time_limit_seconds <= 0
    ):
        return fallback("invalid_time_limit")
    seconds = min(_MAX_SECONDS, float(time_limit_seconds))
    observation.update(time_limit_seconds=seconds, node_limit=_MAX_SEARCH_NODES)
    resources = {
        identity: list(demands.get(identity) or [ResourceDemand("host", "*", "*", "write")])
        for identity in candidates
    }
    if any(len(items) > 32 for items in resources.values()):
        return fallback("size_limit")
    pairs = [
        (left, right)
        for left in range(len(candidates))
        for right in range(left + 1, len(candidates))
        if any(
            resources_conflict(a, b)
            for a in resources[candidates[left]]
            for b in resources[candidates[right]]
        )
    ]
    if budget_units is None and not pairs and not active_demands:
        return fallback("not_required")
    values = [int((costs or {}).get(identity, 0)) for identity in candidates]
    if any(value > 2**53 for value in values) or (
        budget_units is not None and budget_units > 2**53
    ):
        return fallback("numeric_range")
    path_weights = baseline["critical_path"]["ordering_weight_by_node"]
    peak = max(1.0, *(float(path_weights[identity]) for identity in candidates))
    weights = []
    try:
        for identity in candidates:
            since = float((waiting_since or {}).get(identity, clock))
            age = max(0.0, clock - since) / 60
            priority = float((priorities or {}).get(identity, 0))
            due = float((deadlines or {}).get(identity, math.inf))
            urgency = 0.0 if due == math.inf else 100.0 / (1 + max(0.0, due - clock) / 60)
            path_weight = float(path_weights[identity]) / peak
            if (
                not all(
                    math.isfinite(value)
                    for value in (clock, since, age, priority, urgency, path_weight)
                )
                or age > 1e9
                or math.isnan(due)
                or due == -math.inf
            ):
                return fallback("numeric_range")
            weights.append(201 + age + max(-100.0, min(100.0, priority)) + urgency + path_weight)
    except (ValueError, TypeError, OverflowError):
        return fallback("numeric_range")
    bounds = [
        0
        if any(
            resources_conflict(item, held)
            for item in resources[identity]
            for held in active_demands
        )
        else 1
        for identity in candidates
    ]
    matrix: list[list[float]] = [[1.0] * len(candidates)]
    limits: list[float] = [float(max_parallel)]
    if budget_units is not None:
        matrix.append([float(value) for value in values])
        limits.append(float(budget_units))
    for left, right in pairs:
        row = [0.0] * len(candidates)
        row[left] = row[right] = 1.0
        matrix.append(row)
        limits.append(1.0)
    if not _SOLVE_LOCK.acquire(blocking=False):
        return fallback("busy")
    try:
        try:
            milp, Bounds, LinearConstraint, version = _solver_api()
        except (ImportError, OSError, ValueError, RuntimeError, AttributeError):
            return fallback("unavailable")
        observation["version"] = version
        result = milp(
            c=[-weight for weight in weights],
            integrality=[1] * len(candidates),
            bounds=Bounds([0] * len(candidates), bounds),
            constraints=LinearConstraint(matrix, [-math.inf] * len(limits), limits),
            options={
                "time_limit": seconds,
                "node_limit": _MAX_SEARCH_NODES,
                "mip_rel_gap": 0.0,
                "disp": False,
            },
        )
    except (ValueError, TypeError, RuntimeError, OSError, ArithmeticError):
        return fallback("solver_error")
    finally:
        _SOLVE_LOCK.release()
    status = getattr(result, "status", None)
    if not isinstance(status, int) or isinstance(status, bool):
        return fallback("unknown")
    if status != 0 or not getattr(result, "success", False):
        return fallback(
            {1: "limit_reached", 2: "infeasible", 3: "unbounded", 4: "solver_error"}.get(
                status, "unknown"
            )
        )
    try:
        vector = [float(value) for value in result.x]
        if len(vector) != len(candidates) or any(
            not math.isfinite(value)
            or abs(value - round(value)) > 1e-7
            or not -1e-7 <= value <= 1 + 1e-7
            for value in vector
        ):
            return fallback("invalid_solution")
        selected = [
            identity
            for identity, value in zip(candidates, vector, strict=True)
            if round(value) == 1
        ]
        checked = select_ready_batch(plan, selected, demands, **policy)
        if set(checked["ready"]) != set(selected):
            return fallback("invalid_solution")
        utility = dict(zip(candidates, weights, strict=True))
        if sum(utility[identity] for identity in selected) + 1e-7 < sum(
            utility[identity] for identity in baseline["ready"]
        ):
            return fallback("dominated_solution")
    except (ValueError, TypeError, AttributeError, OverflowError):
        return fallback("invalid_solution")
    occupied = [*active_demands, *(item for identity in selected for item in resources[identity])]
    blocked = {}
    for identity in ready - set(selected):
        cost = int((costs or {}).get(identity, 0))
        if budget_units is not None and checked["reserved_cost_units"] + cost > budget_units:
            blocked[identity] = "budget"
        elif len(selected) >= max_parallel:
            blocked[identity] = "parallel_quota"
        elif any(
            resources_conflict(item, held) for item in resources[identity] for held in occupied
        ):
            blocked[identity] = "resource_conflict"
        else:
            blocked[identity] = "optimization_preference"
    return {
        **checked,
        "blocked": blocked,
        "optimization": {**observation, "status": "optimal", "used": "solver", "optimal": True},
    }

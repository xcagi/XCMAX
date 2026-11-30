"""Thin OR-Tools selection adapter; the existing PlanGraph owns execution."""

from __future__ import annotations

import math
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from app.application.group_chat.dispatch_targeting import DispatchPlan


def optimize_assignments(
    plan: DispatchPlan,
    candidates: list[dict[str, Any]],
    rankings: dict[str, dict[str, Any]],
) -> tuple[dict[str, str], str]:
    """Bound complex selection without reserving or executing work.

    Capacity is an observed upper bound. Original SQL claim admission rechecks
    it under the existing lease transaction before an employee can run.
    """
    if plan.deadline_seconds is not None and any(t.estimated_seconds is None for t in plan.tasks):
        return {}, "deadline_estimate_missing"
    durations = {t.task_id: max(1, math.ceil(t.estimated_seconds or 1)) for t in plan.tasks}
    horizon = sum(durations.values())
    if horizon > 86400 * 30:
        return {}, "assignment_horizon_exceeded"
    candidate_ids = [
        row["employee_id"] for task in plan.tasks for row in rankings[task.task_id]["candidates"]
    ]
    if (
        plan.deadline_seconds is None
        and all(not task.depends_on and not task.resource_keys for task in plan.tasks)
        and len(candidate_ids) == len(set(candidate_ids))
    ):
        # Disjoint eligible pools cannot compete for employee slots. With no
        # cross-task constraints, all tasks start together and the makespan is
        # fixed; choosing each highest ready score attains the same objective.
        selected = {
            task.task_id: next(
                (
                    row["employee_id"]
                    for row in rankings[task.task_id]["candidates"]
                    if not row["busy"]
                ),
                "",
            )
            for task in plan.tasks
        }
        if all(selected.values()):
            return selected, "independent_optimal"
    try:
        from ortools.sat.python import cp_model
    except ImportError:
        return {}, "assignment_solver_unavailable"
    model = cp_model.CpModel()
    starts = {
        t.task_id: model.new_int_var(0, horizon, f"start_{i}") for i, t in enumerate(plan.tasks)
    }
    ends = {t.task_id: model.new_int_var(0, horizon, f"end_{i}") for i, t in enumerate(plan.tasks)}
    chosen: dict[tuple[str, str], Any] = {}
    employee_intervals: dict[str, list[Any]] = {}
    resources: dict[str, list[Any]] = {}
    scores: list[Any] = []
    for index, task in enumerate(plan.tasks):
        task_id = task.task_id
        interval = model.new_interval_var(
            starts[task_id], durations[task_id], ends[task_id], f"task_{index}"
        )
        for resource in task.resource_keys:
            resources.setdefault(resource, []).append(interval)
        for dependency in task.depends_on:
            model.add(starts[task_id] >= ends[dependency])
        if plan.deadline_seconds is not None:
            model.add(ends[task_id] <= math.floor(plan.deadline_seconds))
        choices = []
        for rank in rankings[task_id]["candidates"]:
            if rank["busy"]:
                continue
            employee_id = rank["employee_id"]
            presence = model.new_bool_var(f"assignment_{len(chosen)}")
            chosen[task_id, employee_id] = presence
            choices.append(presence)
            employee_intervals.setdefault(employee_id, []).append(
                model.new_optional_interval_var(
                    starts[task_id],
                    durations[task_id],
                    ends[task_id],
                    presence,
                    f"employee_{len(chosen)}",
                )
            )
            scores.append(round(rank["score"] * 10000) * presence)
        model.add_exactly_one(choices)
    by_id = {row["employee_id"]: row for row in candidates}
    for employee_id, intervals in employee_intervals.items():
        capacity = (by_id[employee_id].get("capacity") or {}).get("remaining_concurrency")
        slots = max(1, min(16, capacity)) if type(capacity) is int else 1
        model.add_cumulative(intervals, [1] * len(intervals), slots)
    for intervals in resources.values():
        model.add_no_overlap(intervals)
    makespan = model.new_int_var(0, horizon, "makespan")
    model.add_max_equality(makespan, list(ends.values()))
    model.maximize(sum(scores) * (horizon + 1) - makespan)
    solver = cp_model.CpSolver()
    solver.parameters.max_time_in_seconds = 1.0
    solver.parameters.num_search_workers = 1
    solver.parameters.random_seed = 0
    status = solver.solve(model)
    if status not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
        return {}, "assignment_" + solver.status_name(status).lower()
    return (
        {
            task_id: employee_id
            for (task_id, employee_id), var in chosen.items()
            if solver.boolean_value(var)
        },
        "cp_sat_optimal" if status == cp_model.OPTIMAL else "cp_sat_feasible",
    )

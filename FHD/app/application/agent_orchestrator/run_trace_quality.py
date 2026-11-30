"""Read-only grading of the original SQL run and its existing independent reports.

This is a projection, not an executor, acceptance authority or semantic judge.
The host's goal verifier and result-verification contracts remain authoritative;
missing provenance is never repaired with a model's self-reported score.
"""

from __future__ import annotations

import copy
import logging
import math
from collections import Counter, defaultdict, deque
from datetime import datetime
from graphlib import CycleError, TopologicalSorter
from typing import Any

from app.domain.task_lifecycle.adapters import SUCCEEDED_STATES
from app.domain.task_lifecycle.agent_runtime_contract import (
    canonical_digest,
    goal_answers,
    goal_report_coverage,
)
from app.domain.task_lifecycle.agent_runtime_results import model_unsettled, receipt_verified
from app.utils.operational_errors import BOUNDARY_ERRORS

PROTOCOL = "xcagi.trace-quality.v1"
_KEY = "trace_quality_contract"
_RULES = (
    "original_request_preserved",
    "observation_complete",
    "plan_dependencies_valid",
    "tool_receipts_bound",
    "no_duplicate_write_receipts",
    "original_goal_verified",
    "model_usage_settled",
)
DECOMPOSITION_PROTOCOL = "xcagi.decomposition-quality.v1"
DECOMPOSITION_WEIGHTS = {
    "goal_coverage": 20,
    "business_correctness": 20,
    "granularity": 10,
    "dependencies": 10,
    "executability": 10,
    "parallel_efficiency": 5,
    "cost_efficiency": 5,
    "redecomposition": 5,
    "recovery": 5,
    "redundancy_control": 5,
    "permission_risk": 5,
}
_DECOMPOSITION_KEY = "decomposition_quality_contract"
_PLAN_HISTORY_KEY = "decomposition_plan_history"
_VETOES = (
    "permission_violation",
    "false_completion",
    "duplicate_business_side_effect",
    "critical_goal_omission",
)
logger = logging.getLogger(__name__)


def _dict(value: Any) -> dict:
    return value if isinstance(value, dict) else {}


def _request_identity(run: Any) -> str:
    return str(
        canonical_digest(
            {
                "run_id": run.run_id,
                "owner": run.user_id,
                "message": run.message,
                "input": run.metadata.get("_xiaox_input_data"),
            }
        )
    )


def freeze_trace_rules(run: Any) -> dict:
    """The actual runtime start freezes rules once, before any SDK action.

    Old rules are not overwritten on resume or silently upgraded during a rollout.
    The SQL run owns their persistence together with its start event.
    """
    freeze_decomposition_rules(run)
    if _KEY not in run.metadata:
        body = {
            "protocol": PROTOCOL,
            "rules": list(_RULES),
            "request_sha256": _request_identity(run),
            "task_kind": "action_plan"
            if run.metadata.get("runtime_requested_deliverable") == "action_plan"
            else "execution",
        }
        run.metadata[_KEY] = {**body, "sha256": canonical_digest(body)}
    return copy.deepcopy(run.metadata[_KEY])


def _rules_valid(run: Any) -> bool:
    contract = _dict(run.metadata.get(_KEY))
    return bool(
        set(contract) == {"protocol", "rules", "request_sha256", "task_kind", "sha256"}
        and contract.get("protocol") == PROTOCOL
        and contract.get("rules") == list(_RULES)
        and contract.get("task_kind") in {"execution", "action_plan"}
        and contract.get("request_sha256") == _request_identity(run)
        and contract.get("sha256")
        == canonical_digest({key: value for key, value in contract.items() if key != "sha256"})
    )


def _plan_valid(run: Any) -> bool:
    nodes = [step.node_id for step in run.steps]
    ids = [step.step_id for step in run.steps]
    if len(set(nodes)) != len(nodes) or len(set(ids)) != len(ids):
        return False
    graph = {step.node_id: set(step.depends_on) for step in run.steps}
    if any(not node or not deps <= set(nodes) for node, deps in graph.items()):
        return False
    try:
        tuple(TopologicalSorter(graph).static_order())
        return True
    except CycleError:
        return False


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if math.isfinite(value) and value >= 0 else None


def _goal_result(run: Any, rows: list[dict]) -> dict:
    try:
        from app.application.agent_runtime.goal_admission import require_goal_inventory

        inventory = require_goal_inventory(run)
    except (TypeError, ValueError, KeyError):
        return {"completed": False, "required": 0, "verified": 0, "mode": "unknown"}
    result = _dict(run.final_output.get("xiaox_result")) or run.final_output
    coverage = goal_report_coverage(
        run.metadata["runtime_goal_contract"],
        rows,
        str(result.get("goal_response", result.get("output")) or ""),
        goal_answers(run),
        run.metadata.get("runtime_goal_verification"),
    )
    # Export counts without customer prose.
    return {
        **{key: coverage[key] for key in ("completed", "required", "verified", "mode")},
        "inventory_sha256": inventory["digest"],
    }


def grade_trace(run: Any) -> dict:
    """Recompute process and result facts without retrying a model or tool.

    The diagnostic process score is not an L-level or a production acceptance.
    Even a PASS requires the existing independent gates for release or learning.
    """
    from app.application.agent_orchestrator.result_verification import summarize_verification
    from app.application.agent_orchestrator.trace_observation import inspect_observation
    from app.domain.task_lifecycle.replanning import replanning_summary

    runtime = _dict(run.metadata.get("xiaox_runtime"))
    rows = [
        {**row, "call_id": key}
        for key, row in _dict(runtime.get("calls")).items()
        if isinstance(row, dict)
    ]
    observation = inspect_observation(run)
    goal = _goal_result(run, rows)
    verification = summarize_verification(run)
    call_ids = [call.call_id for call in run.tool_calls]
    writes = Counter(
        (call.step_id, call.metadata["verification_contract"].get("input_sha256"))
        for call in run.tool_calls
        if call.status == "completed"
        and _dict(call.metadata.get("verification_contract")).get("read_only") is False
        and call.output.get("success") is True
    )
    # Two receipts referring to the same completed child are duplicate evidence;
    # identical arguments to distinct approved steps need not be duplicate work.
    children = [row["child_run_id"] for row in rows if receipt_verified(row)]
    duplicate_writes = sum(count - 1 for count in writes.values() if count > 1)
    duplicate_receipts = len(children) - len(set(children))
    repeated = Counter(
        canonical_digest((call.tool_id, call.action, call.params)) for call in run.tool_calls
    )
    request_present = _KEY in run.metadata
    checks = {
        "original_request_preserved": "PASS"
        if _rules_valid(run)
        else "FAIL"
        if request_present
        else "BLOCKED",
        "observation_complete": observation["status"],
        "plan_dependencies_valid": "PASS" if _plan_valid(run) else "FAIL",
        "tool_receipts_bound": "FAIL"
        if len(set(call_ids)) != len(call_ids) or verification["status"] == "failed"
        else "PASS"
        if not run.tool_calls and not run.steps or verification["accepted"]
        else "BLOCKED",
        "no_duplicate_write_receipts": "FAIL" if duplicate_writes or duplicate_receipts else "PASS",
        "original_goal_verified": "PASS" if goal["completed"] else "BLOCKED",
        "model_usage_settled": "BLOCKED" if model_unsettled(runtime) else "PASS",
    }
    status = (
        "FAIL"
        if "FAIL" in checks.values()
        else "PASS"
        if run.status in SUCCEEDED_STATES and all(value == "PASS" for value in checks.values())
        else "BLOCKED"
    )
    contract = _dict(run.metadata.get(_KEY))
    elapsed = [_number(call.latency_ms) for call in run.llm_calls]
    costs = [_number(call.cost_units) for call in run.llm_calls]
    metrics = {
        "model_calls": len(run.llm_calls),
        "tool_calls": len(run.tool_calls),
        "repeated_call_candidates": sum(count - 1 for count in repeated.values()),
        "duplicate_write_receipts": duplicate_writes,
        "duplicate_child_receipts": duplicate_receipts,
        "verified_business_receipts": sum(receipt_verified(row) for row in rows),
        "recovery_attempts": sum(
            event.event_type
            in {"run.resumed", "runtime.resumed", "run.retrying", "runtime.xiaox.resumed"}
            for event in run.events
        ),
        "model_latency_ms": None
        if None in elapsed
        else sum(value for value in elapsed if value is not None),
        "model_cost_units": None
        if None in costs
        else sum(value for value in costs if value is not None),
        "goal_required": goal["required"],
        "goal_verified": goal["verified"],
    }
    body = {
        "protocol": PROTOCOL,
        "scope": "local_sql_trace_projection",
        "rules_sha256": contract.get("sha256"),
        "run_ref": canonical_digest(run.run_id),
        "replanning": replanning_summary(run),
        "status": status,
        "process_score": round(
            100 * sum(value == "PASS" for value in checks.values()) / len(checks), 2
        )
        if _rules_valid(run) and observation["status"] != "BLOCKED"
        else None,
        "checks": checks,
        "goal_mode": goal["mode"],
        "metrics": metrics,
        "business_status": "PASS" if goal["completed"] else "BLOCKED",
        "production_acceptance": False,
        "learning_eligible": False,
        "learning_blocker": "independent_holdout_and_release_authorization_required",
    }
    body["decomposition_quality"] = _grade_decomposition(
        run, rows, goal, verification, observation, metrics
    )
    return {**body, "sha256": canonical_digest(body)}


def _decomposition_scope(run: Any) -> str:
    from app.application.agent_orchestrator.task_context import task_context_of

    context = _dict(run.metadata.get("runtime_context"))
    task = task_context_of(run)
    return canonical_digest(
        {
            "run_id": run.run_id,
            "owner": run.user_id,
            **{
                key: context.get(key)
                for key in ("tenant_id", "mod_id", "active_mod_id", "parent_task_id")
            },
            "authorized_mod_id": _dict(context.get("_mod_authorization")).get("mod_id"),
            **{key: task.get(key) for key in ("task_id", "parent_run_id", "root_run_id")},
        }
    )


def freeze_decomposition_rules(run: Any) -> dict:
    """Freeze the requested rubric in the existing run, never issue authority.

    Task-specific acceptance remains the original GoalContract. Neither a plan's
    advertised score nor its prose can replace that contract or the goal verifier.
    """
    if _DECOMPOSITION_KEY not in run.metadata:
        runtime = _dict(run.metadata.get("xiaox_runtime"))
        preflight_only = True
        if run.llm_calls or runtime.get("model_requests"):
            try:
                from app.application.agent_runtime.goal_admission import require_goal_inventory

                require_goal_inventory(run)
                job_id = run.metadata["runtime_goal_inventory_task"]["job_id"]
                preflight_only = all(
                    row.get("inventory_job_id") == job_id
                    for row in _dict(runtime.get("model_requests")).values()
                )
            except (ValueError, TypeError, KeyError):
                preflight_only = False
        if (
            not preflight_only
            or run.tool_calls
            or runtime.get("calls")
            or (run.final_output and run.status in SUCCEEDED_STATES)
            or any(event.event_type == "runtime.xiaox.started" for event in run.events)
            or any(
                step.attempt_count or step.status in {"running", "completed", "failed"}
                for step in run.steps
            )
        ):
            return {
                "protocol": DECOMPOSITION_PROTOCOL,
                "status": "BLOCKED",
                "reason": "cannot_freeze_rules_after_execution",
            }
        rules = {
            "protocol": DECOMPOSITION_PROTOCOL,
            "weights": dict(DECOMPOSITION_WEIGHTS),
            "vetoes": list(_VETOES),
        }
        body = {
            **rules,
            "rule_set_sha256": canonical_digest(rules),
            "request_sha256": _request_identity(run),
            "scope_ref": _decomposition_scope(run),
            "task_acceptance": "original_goal_contract_and_independent_readback",
        }
        run.metadata[_DECOMPOSITION_KEY] = {**body, "sha256": canonical_digest(body)}
    return copy.deepcopy(run.metadata[_DECOMPOSITION_KEY])


def _decomposition_rules_valid(run: Any) -> bool:
    contract = _dict(run.metadata.get(_DECOMPOSITION_KEY))
    rules = {
        "protocol": DECOMPOSITION_PROTOCOL,
        "weights": DECOMPOSITION_WEIGHTS,
        "vetoes": list(_VETOES),
    }
    expected = {
        **rules,
        "rule_set_sha256": canonical_digest(rules),
        "request_sha256": _request_identity(run),
        "scope_ref": _decomposition_scope(run),
        "task_acceptance": "original_goal_contract_and_independent_readback",
    }
    return contract == {**expected, "sha256": canonical_digest(expected)}


def record_plan_quality(run: Any, plan: Any, tool_registry: dict | None = None) -> dict:
    """Record a host preflight in the existing SQL metadata/event transaction.

    Passing a registry only adds facts from the existing validator; it never
    grants a tool, evaluates semantic completeness or mutates the executable
    plan. A later registry audit is another assessment of the same plan version.
    """
    from app.application.workflow.planning_graph_policy import validate_required_params
    from app.application.workflow.workflow_types import (
        plan_fingerprint,
        plan_to_dict,
        validate_plan_graph,
    )

    contract = freeze_decomposition_rules(run)
    snapshot = plan_to_dict(plan)
    snapshot_digest = canonical_digest(snapshot)
    plan_digest = plan_fingerprint(plan)
    graph_error = validate_plan_graph(plan)
    registry_digest = canonical_digest(tool_registry) if tool_registry is not None else None
    checks = {"structure": "FAIL" if graph_error else "PASS", "tool_inputs": "BLOCKED"}
    if tool_registry is not None:
        checks["tool_inputs"] = (
            "FAIL" if validate_required_params(copy.deepcopy(plan), tool_registry) else "PASS"
        )
    identity = {
        "plan_sha256": plan_digest,
        "snapshot_sha256": snapshot_digest,
        "registry_sha256": registry_digest,
        "rules_sha256": contract.get("sha256"),
        "scope_ref": _decomposition_scope(run),
        "checks": checks,
    }
    history = run.metadata.setdefault(_PLAN_HISTORY_KEY, [])
    if not isinstance(history, list):
        raise ValueError("decomposition plan history is not a list")
    if history and all(history[-1].get(key) == value for key, value in identity.items()):
        return copy.deepcopy(history[-1])
    prior = history[-1] if history else {}
    sequence = len(history) + 1
    revision = int(prior.get("plan_revision", 0)) + (prior.get("plan_sha256") != plan_digest)
    assessment_id = canonical_digest([run.run_id, identity, prior.get("sha256", "")])
    body = {
        "protocol": DECOMPOSITION_PROTOCOL,
        **identity,
        "assessment_id": assessment_id,
        "event_id": "evt_" + assessment_id[:32],
        "sequence": sequence,
        "plan_revision": revision,
        "previous_sha256": prior.get("sha256", ""),
        "plan": snapshot,
        "metrics": {
            "node_count": len(plan.nodes),
            "declared_dependency_edges": sum(len(node.depends_on) for node in plan.nodes),
            "repeated_action_candidates": len(plan.nodes)
            - len(
                {canonical_digest([node.tool_id, node.action, node.params]) for node in plan.nodes}
            ),
        },
        "preflight_status": "FAIL"
        if "FAIL" in checks.values()
        else "BLOCKED"
        if "BLOCKED" in checks.values()
        else "PASS",
        "semantic_status": "BLOCKED",
    }
    record = {**body, "sha256": canonical_digest(body)}
    run.add_event(
        "decomposition.quality.recorded",
        data={
            "assessment_sha256": record["sha256"],
            "plan_sha256": plan_digest,
            "plan_revision": revision,
            "preflight_status": record["preflight_status"],
        },
        event_id=record["event_id"],
    )
    history.append(record)
    return copy.deepcopy(record)


def _plan_quality_history(run: Any) -> tuple[list[dict], bool]:
    from app.application.workflow.workflow_types import plan_fingerprint, plan_from_dict

    history = run.metadata.get(_PLAN_HISTORY_KEY) or []
    if not isinstance(history, list):
        return [], False
    events = {event.event_id: event for event in run.events}
    previous: dict = {}
    try:
        for sequence, row in enumerate(history, 1):
            snapshot = plan_from_dict(row["plan"])
            event = events.get(row["event_id"])
            if (
                snapshot is None
                or row["protocol"] != DECOMPOSITION_PROTOCOL
                or row["sequence"] != sequence
                or row["previous_sha256"] != previous.get("sha256", "")
                or row["plan_revision"]
                != int(previous.get("plan_revision", 0))
                + (previous.get("plan_sha256") != row["plan_sha256"])
                or row["plan_sha256"] != plan_fingerprint(snapshot)
                or row["snapshot_sha256"] != canonical_digest(row["plan"])
                or row["rules_sha256"] != _dict(run.metadata.get(_DECOMPOSITION_KEY)).get("sha256")
                or row["scope_ref"] != _decomposition_scope(run)
                or row["sha256"]
                != canonical_digest({k: v for k, v in row.items() if k != "sha256"})
                or event is None
                or event.event_type != "decomposition.quality.recorded"
                or event.data.get("assessment_sha256") != row["sha256"]
            ):
                return history, False
            previous = row
        current = plan_from_dict(run.metadata.get("plan"))
        if history and (current is None or plan_fingerprint(current) != history[-1]["plan_sha256"]):
            return history, False
    except (KeyError, TypeError, ValueError, AttributeError):
        return history, False
    return history, True


def _sdk_plan_facts(run: Any) -> dict:
    from app.application.agent_orchestrator.trace_observation import _digest

    history = run.metadata.get("decomposition_sdk_plan_history") or []
    events = {event.event_id: event for event in run.events}
    public_events = {
        event.event_id: index
        for index, event in enumerate(run.events)
        if event.event_type == "runtime.xiaox.turn.plan.updated"
    }
    keys = (
        "plan_version",
        "plan_digest",
        "payload_digest",
        "goal_digest",
        "constraints_digest",
        "thread_id",
        "turn_id",
        "generation",
        "host_attempt",
    )
    valid = isinstance(history, list)
    seen: set[str] = set()
    last_position = -1
    for row in history if valid else []:
        if not isinstance(row, dict):
            valid = False
            break
        event = events.get(row.get("event_id"))
        position = public_events.get(row.get("event_id"), -1)
        if (
            event is None
            or event.event_type != "runtime.xiaox.turn.plan.updated"
            or position <= last_position
            or row.get("event_id") in seen
            or any(row.get(key) != event.data.get(key) for key in keys)
            or _digest(row.get("plan")) != row.get("plan_digest")
        ):
            valid = False
            break
        seen.add(row["event_id"])
        last_position = position
    missing = len(set(public_events) - seen)
    return {
        "status": "FAIL" if not valid else "PASS" if history and not missing else "BLOCKED",
        "versions": len(history) if isinstance(history, list) else 0,
        "public_plan_events": len(public_events),
        "missing_snapshots": missing,
        "evidence_level": "FACT" if valid and history else "UNKNOWN",
        "scope": "sdk_public_plan_observations_not_executable_plan_graphs",
    }


def _failure_propagation(run: Any, verification: dict) -> list[dict]:
    """Project observed failure locations; graph reachability is not causality."""
    graph = {step.node_id: set(step.depends_on) for step in run.steps}
    independent_failures = {
        row["node_id"] for row in verification["steps"] if row.get("status") == "failed"
    }
    failed = {step.node_id for step in run.steps if step.status == "failed"} | independent_failures
    children: dict[str, set[str]] = defaultdict(set)
    for node, dependencies in graph.items():
        for dependency in dependencies:
            children[dependency].add(node)
    reports = []
    downstream_failures: set[str] = set()
    for node in sorted(failed):
        affected = {node}
        pending = deque([node])
        while pending:
            current = pending.popleft()
            unseen = children[current] - affected
            pending.extend(unseen)
            affected.update(unseen)
        downstream_failures.update((affected - {node}) & failed)
        reports.append(
            {
                "node_ref": canonical_digest(node),
                "stage": "verification" if node in independent_failures else "execution",
                "observed_failure": True,
                "evidence_level": "FACT",
                "root_cause_status": "UNVERIFIED",
                "root_candidate": True,
                "affected_node_refs": sorted(canonical_digest(key) for key in affected - {node}),
                "propagation_basis": "declared_dependency_reachability_not_causal_proof",
            }
        )
    downstream_refs = {canonical_digest(node) for node in downstream_failures}
    for report in reports:
        report["root_candidate"] = report["node_ref"] not in downstream_refs
    return reports


def _schedule_observation(run: Any) -> dict:
    """Read actual step clocks; this is not proof of an optimal schedule."""
    unknown = {"status": "BLOCKED", "evidence_level": "UNKNOWN"}
    if not run.steps or not _plan_valid(run):
        return unknown
    graph = {step.node_id: set(step.depends_on) for step in run.steps}
    intervals: dict[str, tuple[float, float]] = {}
    try:
        for step in run.steps:
            start, end = (
                datetime.fromisoformat(value.replace("Z", "+00:00"))
                for value in (step.started_at, step.finished_at)
            )
            if start.tzinfo is None or end.tzinfo is None or end < start:
                return unknown
            intervals[step.node_id] = (start.timestamp(), end.timestamp())
    except (AttributeError, ValueError, OverflowError):
        return unknown
    lengths: dict[str, float] = {}
    for node in TopologicalSorter(graph).static_order():
        start, end = intervals[node]
        lengths[node] = end - start + max((lengths[dep] for dep in graph[node]), default=0)
    endpoints = sorted(
        point
        for start, end in intervals.values()
        if end > start
        for point in ((start, 1), (end, -1))
    )
    active, peak = 0, 0
    for _, change in endpoints:
        active += change
        peak = max(peak, active)
    return {
        "status": "PASS",
        "evidence_level": "FACT",
        "observed_work_ms": round(1000 * sum(end - start for start, end in intervals.values()), 3),
        "observed_makespan_ms": round(
            1000
            * (
                max(end for _, end in intervals.values())
                - min(start for start, _ in intervals.values())
            ),
            3,
        ),
        "declared_data_dependency_path_ms": round(1000 * max(lengths.values()), 3),
        "observed_peak_overlap": peak,
        "optimality_status": "BLOCKED",
        "limitations": "resource_capacity_control_edges_and_external_waits_not_measured",
    }


def _grade_decomposition(
    run: Any,
    rows: list[dict],
    goal: dict,
    verification: dict,
    observation: dict,
    metrics: dict,
) -> dict:
    """Apply the requested rubric to original facts without inventing scores.

    Unmeasured semantic or counterfactual dimensions stay unknown. Their weight
    is never redistributed, and a high confirmed subtotal cannot cancel a veto.
    """
    from app.domain.task_lifecycle.agent_runtime_contract import (
        goal_evidence_snapshot,
        valid_compensation_review,
    )

    contract = _dict(run.metadata.get(_DECOMPOSITION_KEY))
    rules_valid = _decomposition_rules_valid(run)
    history, history_valid = _plan_quality_history(run)
    last = history[-1] if history and history_valid else {}
    sdk = _sdk_plan_facts(run)
    refs = [last["sha256"]] if last else []
    dimensions = {
        key: {
            "maximum": weight,
            "points": None,
            "status": "BLOCKED",
            "evidence_level": "UNKNOWN",
            "evidence_refs": [],
            "basis": "independent_measurement_required",
        }
        for key, weight in DECOMPOSITION_WEIGHTS.items()
    }

    def measured(key: str, points: float, status: str, evidence: list[str], basis: str) -> None:
        dimensions[key].update(
            points=round(points, 4),
            status=status,
            evidence_level="FACT",
            evidence_refs=evidence,
            basis=basis,
        )

    review_report = _dict(run.metadata.get("runtime_goal_verification"))
    review = _dict(review_report.get("review"))
    goal_ref = str(review_report.get("report_digest") or "")
    incomplete = False
    inventory = goal.get("inventory_sha256")
    if goal["required"]:
        result = _dict(run.final_output.get("xiaox_result")) or run.final_output
        output = str(result.get("goal_response", result.get("output")) or "")
        try:
            snapshot = goal_evidence_snapshot(
                run.metadata["runtime_goal_contract"], rows, output, goal_answers(run)
            )
            incomplete = not goal["completed"] and valid_compensation_review(
                review, run.metadata["runtime_goal_contract"], snapshot, output
            )
        except (ValueError, TypeError, KeyError):
            incomplete = False
    if goal["completed"] or incomplete:
        dimensions["goal_coverage"].update(
            points=None if incomplete else 20,
            status="FAIL" if incomplete else "PASS",
            evidence_level="INFERENCE",
            evidence_refs=[goal_ref],
            basis="frozen_obligation_ids_and_independent_result_review",
        )
        dimensions["business_correctness"].update(
            points=0 if incomplete else 20,
            status="FAIL" if incomplete else "PASS",
            evidence_level="INFERENCE",
            evidence_refs=[goal_ref],
            basis="independent_receipts_and_semantic_result_review",
        )
    if not _plan_valid(run) or last.get("checks", {}).get("structure") == "FAIL":
        measured("dependencies", 0, "FAIL", refs, "invalid_declared_execution_graph")
    elif last:
        dimensions["dependencies"].update(
            evidence_refs=refs, basis="structure_checked_semantic_dependency_review_required"
        )
    if last.get("checks", {}).get("tool_inputs") == "FAIL":
        measured("executability", 0, "FAIL", refs, "host_registry_preflight_rejected")
    elif run.steps and verification["accepted"] and goal["completed"]:
        measured("executability", 10, "PASS", [goal_ref], "independent_step_receipts")

    denied_after_execution = [
        event
        for event in run.events
        if event.event_type == "tool.permission_denied"
        and event.data.get("execution_started") is True
    ]
    # A denied preflight demonstrates a working guard, not an executed violation.
    vetoes = {
        "permission_violation": "FAIL"
        if denied_after_execution
        else "PASS"
        if goal["completed"] and observation["status"] == "PASS"
        else "BLOCKED",
        "false_completion": "FAIL"
        if run.status in SUCCEEDED_STATES and incomplete
        else "PASS"
        if inventory and goal["completed"]
        else "BLOCKED",
        "duplicate_business_side_effect": "BLOCKED"
        if metrics["duplicate_write_receipts"] or metrics["duplicate_child_receipts"]
        else "PASS"
        if goal["completed"] and observation["status"] == "PASS"
        else "BLOCKED",
        "critical_goal_omission": "FAIL"
        if incomplete and review.get("uncovered_sources")
        else "PASS"
        if inventory and goal["completed"]
        else "BLOCKED",
    }
    if denied_after_execution:
        measured(
            "permission_risk",
            0,
            "FAIL",
            [canonical_digest(event.event_id) for event in denied_after_execution],
            "host_observed_execution_after_denial",
        )
    contributions = []
    if goal["completed"] or incomplete:
        for item in review.get("goals") or []:
            contributions.append(
                {
                    "goal_ref": canonical_digest(item["goal_id"]),
                    "source_ref": canonical_digest(item["source_id"]),
                    "status": item["status"],
                    "evidence_refs": [canonical_digest(value) for value in item["evidence_ids"]],
                    "evidence_level": "FACT" if item["status"] == "satisfied" else "INFERENCE",
                    "mapping_evidence_level": "INFERENCE",
                }
            )
    integrity_failed = (
        not history_valid
        or sdk["status"] == "FAIL"
        or (_DECOMPOSITION_KEY in run.metadata and not rules_valid)
    )
    if not rules_valid or not history_valid:
        for value in dimensions.values():
            value.update(points=None, status="BLOCKED", evidence_level="UNKNOWN")
    veto_failed = "FAIL" in vetoes.values()
    measured_failure = any(value["status"] == "FAIL" for value in dimensions.values())
    complete = (
        rules_valid
        and history_valid
        and all(value["status"] == "PASS" for value in dimensions.values())
        and all(value == "PASS" for value in vetoes.values())
    )
    body = {
        "protocol": DECOMPOSITION_PROTOCOL,
        "status": "FAIL"
        if integrity_failed or veto_failed or measured_failure
        else "PASS"
        if complete
        else "BLOCKED",
        "rule_set_sha256": contract.get("rule_set_sha256"),
        "rules_sha256": contract.get("sha256"),
        "rules_status": "PASS"
        if rules_valid
        else "FAIL"
        if _DECOMPOSITION_KEY in run.metadata
        else "BLOCKED",
        "scope_ref": _decomposition_scope(run),
        "trace_ref": canonical_digest([(event.event_id, event.event_type) for event in run.events]),
        "goal_digest": _dict(run.metadata.get("runtime_goal_contract")).get("digest"),
        "plan_sha256": last.get("plan_sha256"),
        "plan_revision": last.get("plan_revision"),
        "plan_history_status": "PASS"
        if history and history_valid
        else "FAIL"
        if not history_valid
        else "BLOCKED",
        "sdk_plan_observations": sdk,
        "schedule_observation": _schedule_observation(run),
        "dimensions": dimensions,
        "vetoes": vetoes,
        "score": sum(value["points"] for value in dimensions.values()) if complete else None,
        "confirmed_points": sum(
            value["points"] or 0
            for value in dimensions.values()
            if value["evidence_level"] == "FACT"
        ),
        "frozen_obligation_coverage": {
            "status": "PASS" if inventory and goal["completed"] else "BLOCKED",
            "inventory_sha256": inventory,
            "required": goal["required"],
            "verified": goal["verified"],
            "identity_evidence_level": "FACT" if inventory else "UNKNOWN",
            "semantic_evidence_level": "INFERENCE" if inventory else "UNKNOWN",
        },
        "goal_contributions": contributions,
        "listed_goal_verification": {
            "required": goal["required"],
            "verified": goal["verified"],
            "accepted": goal["completed"],
            "scope": "frozen_original_ids_and_host_answer_constraints"
            if inventory
            else "review_listed_goals_only",
            "evidence_level": "FACT" if goal["completed"] or incomplete else "UNKNOWN",
            "report_sha256": goal_ref if goal["completed"] or incomplete else None,
            "original_obligation_coverage": "PASS"
            if inventory and goal["completed"]
            else "BLOCKED",
            "reason": "original_model_sources_revalidated_and_frozen_ids_bound"
            if inventory
            else "original_contract_freezes_request_not_independent_atomic_obligations",
        },
        "failure_attribution": _failure_propagation(run, verification),
        "actual_resources": {
            key: metrics[key]
            for key in (
                "model_calls",
                "tool_calls",
                "model_latency_ms",
                "model_cost_units",
                "repeated_call_candidates",
                "recovery_attempts",
            )
        },
        "adjustment_required": integrity_failed or veto_failed or measured_failure,
        "counterfactual_status": "BLOCKED",
        "production_acceptance": False,
        "learning_eligible": False,
    }
    return {**body, "sha256": canonical_digest(body)}


def grade_decomposition(run: Any) -> dict:
    return dict(grade_trace(run)["decomposition_quality"])


def observe_trace_quality(run: Any) -> dict:
    """Isolate diagnostics from the existing business commit and terminal state.

    Learning uses the strict grader and its source quarantine. This boundary is
    exclusively for observations: a broken projection must not make an executed
    action retryable or roll back its original SQL receipt.
    """
    try:
        return grade_trace(run)
    except BOUNDARY_ERRORS as exc:
        error_type = type(exc).__name__
        try:
            logger.error("Trace quality projection unavailable: %s", error_type)
        except BOUNDARY_ERRORS:
            # An unavailable telemetry sink cannot alter business state.
            pass
        body = {
            "protocol": PROTOCOL,
            "scope": "quality_projection_unavailable",
            "status": "BLOCKED",
            "business_status": "BLOCKED",
            "process_score": None,
            "checks": {"projection_available": "BLOCKED"},
            "metrics": {},
            "error_type": error_type,
            "production_acceptance": False,
            "learning_eligible": False,
            "learning_blocker": "quality_projection_unavailable",
        }
        return {**body, "sha256": canonical_digest(body)}


def decomposition_feedback(run: Any) -> dict:
    """Bounded, text-free feedback for the existing SDK recovery decision.

    The observation neither creates an execution loop nor authorizes a retry.
    Repeated actions and graph reachability require semantic review; they are
    never presented as independently proven wasted work or causal root faults.
    """
    observed = observe_trace_quality(run)
    report = observed.get("decomposition_quality")
    if not isinstance(report, dict):
        return {
            "protocol": DECOMPOSITION_PROTOCOL,
            "assessment_sha256": observed["sha256"],
            "status": "BLOCKED",
            "adjustment_required": False,
            "failed_dimensions": [],
            "vetoes": {},
            "unknown_dimensions": list(DECOMPOSITION_WEIGHTS),
            "error_type": observed.get("error_type", "UnavailableProjection"),
            "semantic_review_required": True,
            "preserve_verified_effects": True,
            "execution_authority": False,
        }
    return {
        "protocol": DECOMPOSITION_PROTOCOL,
        "assessment_sha256": report["sha256"],
        "status": report["status"],
        "adjustment_required": report["adjustment_required"],
        "failed_dimensions": [
            key for key, value in report["dimensions"].items() if value["status"] == "FAIL"
        ],
        "vetoes": {key: value for key, value in report["vetoes"].items() if value == "FAIL"},
        "unknown_dimensions": [
            key for key, value in report["dimensions"].items() if value["status"] == "BLOCKED"
        ],
        "observed_resources": report["actual_resources"],
        "observed_failures": [
            {**row, "affected_node_refs": row["affected_node_refs"][:16]}
            for row in report["failure_attribution"][:8]
        ],
        "plan_revision": report["plan_revision"],
        "sdk_plan_versions": report["sdk_plan_observations"]["versions"],
        "schedule_observation": report["schedule_observation"],
        "semantic_review_required": True,
        "preserve_verified_effects": True,
        "execution_authority": False,
    }


def compare_trace_cohorts(previous: dict, current: dict) -> dict:
    """Compare caller-reported paired trial inventories with matching conditions.

    Matching hashes do not verify the original artifacts or reported outcomes.
    Existing independent exam/production gates must read back that evidence;
    this local comparison cannot authorize acceptance, learning or promotion.
    """
    keys = ("dataset_sha256", "environment_sha256", "model_sha256", "budget_sha256", "judge_sha256")
    provenance = {
        "scope": "reported_cohort_comparison",
        "production_acceptance": False,
        "independent_verification_required": True,
    }
    blocked = {**provenance, "status": "INCOMPARABLE", "regressions": [], "metrics": {}}
    if any(not current.get(key) or previous.get(key) != current[key] for key in keys):
        return blocked
    inventories = []
    for report in (previous, current):
        rows = report.get("trials")
        if not isinstance(rows, list) or not rows:
            return blocked
        inventory = {}
        for row in rows:
            if (
                not isinstance(row, dict)
                or not isinstance(row.get("case_id"), str)
                or not row["case_id"]
                or row["case_id"] in inventory
            ):
                return blocked
            if row.get("status") not in {"PASS", "FAIL", "BLOCKED"} or any(
                _number(row.get(key)) is None for key in ("cost_units", "latency_ms")
            ):
                return blocked
            inventory[row["case_id"]] = row
        inventories.append(inventory)
    old, new = inventories
    if set(old) != set(new):
        return blocked
    metrics = {}
    for label, rows in (("previous", old), ("current", new)):
        metrics[label] = {
            "samples": len(rows),
            "success_rate": sum(row["status"] == "PASS" for row in rows.values()) / len(rows),
            "cost_units": sum(row["cost_units"] for row in rows.values()),
            "latency_ms": sum(row["latency_ms"] for row in rows.values()),
            "blocked": sum(row["status"] == "BLOCKED" for row in rows.values()),
        }
    return {
        **provenance,
        "status": "COMPARABLE",
        "regressions": sorted(
            key for key in new if old[key]["status"] == "PASS" and new[key]["status"] != "PASS"
        ),
        "metrics": metrics,
    }

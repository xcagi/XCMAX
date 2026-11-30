"""Read-only grading of the original SQL run and its existing independent reports.

This is a projection, not an executor, acceptance authority or semantic judge.
The host's goal verifier and result-verification contracts remain authoritative;
missing provenance is never repaired with a model's self-reported score.
"""

from __future__ import annotations

import copy
import math
from collections import Counter
from graphlib import CycleError, TopologicalSorter
from typing import Any

from app.domain.task_lifecycle.adapters import SUCCEEDED_STATES
from app.domain.task_lifecycle.agent_runtime_contract import (
    canonical_digest,
    goal_answers,
    goal_report_coverage,
    validate_runtime_goal,
)
from app.domain.task_lifecycle.agent_runtime_results import model_unsettled, receipt_verified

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
        validate_runtime_goal(run)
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
    # Raw judge prose may contain customer text. Export counts only.
    return {key: coverage[key] for key in ("completed", "required", "verified", "mode")}


def grade_trace(run: Any) -> dict:
    """Recompute process and result facts without retrying a model or tool.

    The diagnostic process score is not an L-level or a production acceptance.
    Even a PASS requires the existing independent gates for release or learning.
    """
    from app.application.agent_orchestrator.result_verification import summarize_verification
    from app.application.agent_orchestrator.trace_observation import inspect_observation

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
    return {**body, "sha256": canonical_digest(body)}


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

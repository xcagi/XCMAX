"""Exercise the existing decision boundary and summarize its durable evidence.

These local canaries perform no business/model I/O. They prove installed wiring,
not semantic model quality. The SQL observer owns diagnosis and the original
work-order service owns any authorized repair; this module never runs actions.
"""

from __future__ import annotations

from typing import Any

from app.application.agent_orchestrator.run_models import AgentRun
from app.domain.task_lifecycle.action_obligations import (
    ACTION_OBLIGATIONS_KEY,
    build_action_obligations,
    obligation_review_errors,
)
from app.domain.task_lifecycle.agent_runtime_contract import (
    AgentRuntimeContractError,
    build_goal_contract,
    goal_answers,
    goal_report_coverage,
    validate_runtime_goal,
)
from app.domain.task_lifecycle.agent_runtime_results import classify_runtime_result
from app.domain.task_lifecycle.react_progress import admit_turn

DECISION_FAILURE_CODES = frozenset(
    {
        "business_action_required",
        "action_no_progress",
        "action_budget_exhausted",
        "action_obligations_changed",
        "action_intent_required",
        "action_obligations_incomplete",
        "action_intent_unresolved",
        "action_intent_conflict",
        "goal_changed",
    }
)


def action_decision_evidence(run: Any) -> dict[str, bool] | None:
    """Recompute completion using the original verifier, without revealing goals.

    Historical runs and unfinished tasks may have no review. A completed run
    with frozen obligations must retain its original contract and review.
    """
    contract = run.metadata.get("runtime_goal_contract")
    report = run.metadata.get("runtime_goal_verification")
    frozen_completion = (
        run.status in {"completed", "succeeded"} and ACTION_OBLIGATIONS_KEY in run.metadata
    )
    if (not isinstance(contract, dict) or not isinstance(report, dict)) and not frozen_completion:
        return None
    try:
        validate_runtime_goal(run)
    except (AgentRuntimeContractError, TypeError, KeyError, ValueError):
        return {"goal_intact": False, "completion_verified": False}
    if not isinstance(report, dict):
        return {"goal_intact": True, "completion_verified": False}
    result = run.final_output.get("xiaox_result") or run.final_output
    if not isinstance(result, dict):
        return {"goal_intact": True, "completion_verified": False} if frozen_completion else None
    coverage = goal_report_coverage(
        contract,
        result.get("business_receipts") or [],
        str(result.get("goal_response", result.get("output")) or ""),
        goal_answers(run),
        report,
        obligations=run.metadata.get("runtime_action_obligations"),
    )
    return {"goal_intact": True, "completion_verified": coverage["completed"] is True}


def validate_decision_evidence(value: Any) -> dict[str, bool]:
    """Only these anonymous facts may appear in a diagnostic replay snapshot."""
    if (
        not isinstance(value, dict)
        or set(value) != {"goal_intact", "completion_verified"}
        or any(type(item) is not bool for item in value.values())
    ):
        raise ValueError("invalid decision diagnostic evidence")
    return dict(value)


def check_action_decision_contracts() -> dict[str, Any]:
    """Default startup/upgrade canary; never calls a model or acquires a lease."""
    run = AgentRun("contract-canary", "local decision contract check")
    contract = build_goal_contract(run)
    metadata = {"goal_contract": contract, "goal_answers": []}
    checks: dict[str, bool] = {}
    cases: tuple[tuple[str, list[dict[str, Any]], dict[str, Any], str], ...] = (
        ("unverified_completion", [], {}, "blocked"),
        ("unsettled_model", [], {"model_reconciliation_required": True}, "blocked"),
        ("pending_input", [], {"waiting_input": {"question": "required input"}}, "waiting_user"),
        (
            "pending_approval",
            [
                {
                    "state": "waiting_user",
                    "receipt": {"status": "waiting_user", "pending_approval": True},
                }
            ],
            {},
            "waiting_user",
        ),
    )
    for name, rows, state, expected in cases:
        result = {"ok": True, "output": "untrusted completion claim"}
        actual = classify_runtime_result(result, rows, {**metadata, **state}, "reply", "completed")
        checks[name] = actual == expected and result.get("ok") is False
    intent: dict[str, Any] = {
        "goals": [
            {
                "goal_id": "action",
                "source_id": "request",
                "source": run.message,
                "kind": "write",
                "status": "unmet",
                "evidence_ids": [],
                "reason": "local canary",
            }
        ],
        "violations": [],
        "uncovered_sources": [],
        "feedback": "",
    }
    manifest = build_action_obligations(contract, [], intent, report_digest="0" * 64)
    downgraded = {**intent, "goals": [{**intent["goals"][0], "kind": "reply"}]}
    checks["action_obligation_not_downgraded"] = bool(
        obligation_review_errors(downgraded, manifest)
    )
    run.metadata["runtime_goal_digest"] = contract["digest"]
    budget = {"runtime_config": {"max_model_calls": 1}}
    checks["bounded_continuation"] = (
        admit_turn(run, budget, []) == ""
        and admit_turn(run, budget, []) == "action_budget_exhausted"
    )
    run.metadata["runtime_goal_contract"] = contract
    run.message = "different task"
    try:
        validate_runtime_goal(run)
    except AgentRuntimeContractError as exc:
        checks["original_goal_frozen"] = exc.code == "goal_changed"
    else:
        checks["original_goal_frozen"] = False
    failed = sorted(name for name, passed in checks.items() if not passed)
    if failed:
        raise RuntimeError("action_decision_contract_check_failed:" + ",".join(failed))
    return {
        "status": "passed",
        "evidence_mode": "local_contract_canary",
        "checks": checks,
        "real_model_quality": "not_measured",
    }

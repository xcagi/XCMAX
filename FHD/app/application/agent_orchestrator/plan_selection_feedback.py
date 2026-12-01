"""Read selected-plan outcomes from the original ledger; propose, never promote.

This is evidence projection for the existing NeuroBus reflection workflow, not a
learner, execution loop or second history store. An accepted local replacement
is deliberately not presented as completion of the parent's original goal.
"""

from __future__ import annotations

import copy
import math
from datetime import datetime
from typing import Any

from app.application.agent_orchestrator.plan_revision import frozen_verified_results, goal_digest
from app.application.agent_orchestrator.result_verification import (
    _accepted_report_valid,
    _binding_valid,
    latest_step_call,
    summarize_verification,
)
from app.application.agent_orchestrator.run_models import AgentRun, active_plan_steps
from app.application.agent_orchestrator.task_models import mod_id_of_run, tenant_id_of_run
from app.domain.task_lifecycle.agent_runtime_contract import (
    canonical_digest,
    validate_goal_contract,
)
from app.domain.task_lifecycle.results import (
    execution_result_error,
    execution_result_outcome_unknown,
    execution_result_proven_not_executed,
)
from app.utils.operational_errors import RECOVERABLE_ERRORS

_CONTEXT_KEYS = (
    "model_version",
    "environment_version",
    "budget_digest",
    "judge_version",
    "dataset_digest",
)
_HISTORY_CONTEXT_KEYS = tuple(key for key in _CONTEXT_KEYS if key != "dataset_digest")
_SUCCESS_SCOPE = "verified_selected_revision_effects"
_COST_SCOPE = "selected_revision_tool_calls"
_DURATION_SCOPE = "selected_revision_call_makespan"
_MAX_HISTORY = 32


class SelectionFeedbackBlocked(ValueError):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def _scope(run: AgentRun) -> tuple[str, str, str]:
    return str(run.user_id), tenant_id_of_run(run), mod_id_of_run(run)


def _finite(value: Any, *, maximum: float | None = None) -> bool:
    return (
        type(value) in {int, float}
        and math.isfinite(value)
        and value >= 0
        and (maximum is None or value <= maximum)
    )


def goal_comparison_digest(contract: dict[str, Any]) -> str:
    """Compare frozen business goals across runs without discarding their scope."""
    original = validate_goal_contract(contract)
    instance_fields = {
        "run_id",
        "parent_run_id",
        "parent_task_id",
        "root_run_id",
        "session_id",
        "conversation_id",
    }
    comparable = {
        "protocol": original["protocol"],
        "request": original["request"],
        "scope": {
            key: value for key, value in original["scope"].items() if key not in instance_fields
        },
    }
    return str(canonical_digest(comparable))


def _selection(run: AgentRun) -> tuple[dict, dict, dict]:
    state = run.metadata.get("plan_selection")
    if not isinstance(state, dict) or state.get("schema") != "plan_selection.v1":
        raise SelectionFeedbackBlocked("selection_evidence_missing")
    try:
        digest = canonical_digest(
            {key: value for key, value in state.items() if key != "record_digest"}
        )
    except (ValueError, TypeError, OverflowError) as exc:
        raise SelectionFeedbackBlocked("selection_record_invalid") from exc
    if state.get("record_digest") != digest:
        raise SelectionFeedbackBlocked("selection_record_changed")
    if (state.get("owner_id"), state.get("tenant_id"), state.get("mod_id")) != _scope(run):
        raise SelectionFeedbackBlocked("selection_scope_changed")
    if state.get("run_id") != run.run_id or state.get("child_goal_digest") != goal_digest(run):
        raise SelectionFeedbackBlocked("selection_goal_changed")
    for key in ("decision_id", "context_digest", "candidate_set_digest", "original_goal_digest"):
        if not isinstance(state.get(key), str) or not state[key]:
            raise SelectionFeedbackBlocked("selection_identity_missing")
    try:
        original_goal = validate_goal_contract(state.get("original_goal_contract"))
        comparison = goal_comparison_digest(original_goal)
    except (ValueError, TypeError, KeyError) as exc:
        raise SelectionFeedbackBlocked("selection_parent_goal_invalid") from exc
    if (
        original_goal["digest"] != state["original_goal_digest"]
        or comparison != state.get("goal_comparison_digest")
        or original_goal["scope"].get("owner_id") != run.user_id
        or str(original_goal["scope"].get("tenant_id") or "") != tenant_id_of_run(run)
        or original_goal["scope"].get("run_id") != state.get("parent_run_id")
    ):
        raise SelectionFeedbackBlocked("selection_parent_goal_changed")
    revision = run.metadata.get("plan_revision") or {}
    version, history = state.get("activated_version"), revision.get("history") or []
    if (
        type(version) is not int
        or version <= 0
        or version != revision.get("version")
        or len(history) != version
        or not isinstance(history[-1], dict)
        or history[-1].get("version") != version
        or state.get("selected_revision_digest") != canonical_digest(history[-1].get("proposal"))
    ):
        raise SelectionFeedbackBlocked("selection_version_changed")
    rows = state.get("evaluations")
    if not isinstance(rows, list) or not 1 <= len(rows) <= 32:
        raise SelectionFeedbackBlocked("selection_evaluation_missing")
    selected = [
        row
        for row in rows
        if isinstance(row, dict) and row.get("candidate_id") == state.get("selected_candidate_id")
    ]
    if len(selected) != 1 or not state.get("selected_candidate_id"):
        raise SelectionFeedbackBlocked("selection_evaluation_ambiguous")
    baseline = state.get("baseline_call_ids")
    if (
        not isinstance(baseline, list)
        or any(not isinstance(item, str) for item in baseline)
        or len(set(baseline)) != len(baseline)
    ):
        raise SelectionFeedbackBlocked("selection_baseline_missing")
    evaluation = {
        **selected[0],
        "predictions": copy.deepcopy(
            (state.get("forecasts") or {}).get(state["selected_candidate_id"]) or {}
        ),
    }
    return state, evaluation, history[-1]


def _prediction(evaluation: dict, key: str, scope: str) -> dict[str, Any]:
    row = (evaluation.get("predictions") or {}).get(key)
    if not isinstance(row, dict):
        return {"value": None, "source": "unknown", "scope": scope}
    value = row.get("value")
    if (
        row.get("source") not in {"model", "measured", "simulated", "host", "historical"}
        or row.get("scope") != scope
        or not _finite(value, maximum=1 if key == "success_probability" else None)
    ):
        value = None
    return {"value": value, "source": row.get("source", "unknown"), "scope": row.get("scope")}


def _call_makespan(calls: list[Any]) -> float | None:
    if not calls:
        return None
    try:
        spans = [
            (datetime.fromisoformat(c.started_at), datetime.fromisoformat(c.finished_at))
            for c in calls
        ]
        if any(start.tzinfo is None or end.tzinfo is None or end < start for start, end in spans):
            return None
        return round(
            (max(end for _, end in spans) - min(start for start, _ in spans)).total_seconds()
            * 1000,
            3,
        )
    except (ValueError, TypeError, OverflowError):
        return None


def selection_outcome(run: AgentRun) -> dict[str, Any]:
    """Recompute a local outcome; unknown, waiting and preserved work stay unlabeled."""
    state, evaluation, revision = _selection(run)
    candidates = (state.get("candidate_set") or {}).get("candidates") or []
    selected = [
        row
        for row in candidates
        if isinstance(row, dict) and row.get("candidate_id") == state["selected_candidate_id"]
    ]
    strategy = selected[0].get("strategy") if len(selected) == 1 else None
    fingerprint = evaluation.get("fingerprint")
    proposal = revision.get("proposal") or {}
    node_ids = {item for group in (proposal.get("replacements") or {}).values() for item in group}
    preserved = set(state["baseline_call_ids"])
    for row in (run.metadata.get("plan_revision") or {}).get("history") or []:
        preserved.update(
            item.get("call_id")
            for item in (row.get("local_failure") or {}).get("preserved_results") or []
            if isinstance(item, dict)
        )
    calls = [
        call
        for call in run.tool_calls
        if call.node_id in node_ids and call.call_id not in preserved
    ]
    identities = [call.call_id for call in calls]
    if len(identities) != len(set(identities)):
        raise SelectionFeedbackBlocked("selection_duplicate_receipts")
    report = summarize_verification(run)
    verified = [item for item in frozen_verified_results(run) if item["call_id"] in identities]
    contract_reads = []
    for step in active_plan_steps(run):
        call = latest_step_call(run, step)
        if (
            step.status == "completed"
            and call is not None
            and call.call_id in identities
            and call.status == "completed"
            and (call.metadata.get("verification_contract") or {}).get("read_only") is True
            and (call.metadata.get("verification") or {}).get("status") == "not_required"
            and not execution_result_error(call.output)
            and not execution_result_outcome_unknown(call.output, include_execution=True)
            and _accepted_report_valid(run, step, call)
        ):
            contract_reads.append(call)
    unknown = any(
        call.status == "running"
        or execution_result_outcome_unknown(call.output, include_execution=True)
        for call in run.tool_calls
    )
    success: bool | None = None
    reason = "selection_result_unverified"
    if unknown:
        reason = "selection_outcome_unknown"
    elif run.status not in {"completed", "failed"}:
        reason = "selection_outcome_pending"
    elif not calls or not node_ids:
        reason = "selection_new_effect_missing"
    elif (
        run.status == "completed"
        and report.get("accepted") is True
        and verified
        and node_ids
        <= ({item["node_id"] for item in verified} | {call.node_id for call in contract_reads})
    ):
        success, reason = True, ""
    elif run.status == "failed":
        steps = {step.step_id: step for step in active_plan_steps(run) if step.status == "failed"}
        for call in calls:
            found_step = steps.get(call.step_id)
            if (
                found_step is not None
                and latest_step_call(run, found_step) is call
                and call.status == "failed"
                and execution_result_proven_not_executed(call.output)
                and _binding_valid(
                    run,
                    step,
                    call,
                    run.metadata.get("runtime_context") or {},
                    call.metadata.get("verification_contract"),
                )
            ):
                success, reason = False, ""
                break
    cost = (
        sum(call.cost_units for call in calls)
        if calls and all(_finite(c.cost_units) for c in calls) and not unknown
        else None
    )
    duration = _call_makespan(calls) if not unknown else None
    predictions = {
        key: _prediction(evaluation, key, scope)
        for key, scope in (
            ("success_probability", _SUCCESS_SCOPE),
            ("cost_units", _COST_SCOPE),
            ("duration_ms", _DURATION_SCOPE),
        )
    }
    probability = predictions["success_probability"]["value"]
    source = {
        "schema": "plan_selection_outcome.v1",
        "run_id": run.run_id,
        "owner_id": str(run.user_id),
        "tenant_id": tenant_id_of_run(run),
        "mod_id": mod_id_of_run(run),
        "decision_id": state["decision_id"],
        "candidate_set_digest": state["candidate_set_digest"],
        "context_digest": state["context_digest"],
        "original_goal_digest": state["original_goal_digest"],
        "goal_comparison_digest": state["goal_comparison_digest"],
        "child_goal_digest": state["child_goal_digest"],
        "plan_version": state["activated_version"],
        "selected_candidate_id": state["selected_candidate_id"],
        "selected_strategy": strategy
        if strategy
        in {
            "direct",
            "serial",
            "parallel",
            "delegation",
            "hybrid",
            "recovery",
            "wait",
            "compensation",
        }
        else None,
        "plan_fingerprint": fingerprint
        if isinstance(fingerprint, str)
        and len(fingerprint) == 64
        and all(char in "0123456789abcdef" for char in fingerprint)
        else None,
        "policy_version": state.get("policy_version"),
        "evaluation_context": copy.deepcopy(state.get("evaluation_context") or {}),
        "success": success,
        "success_scope": _SUCCESS_SCOPE,
        "blocked_reason": reason,
        "original_goal_completion": "unknown",
        "cost_units": cost,
        "cost_scope": _COST_SCOPE,
        "duration_ms": duration,
        "duration_scope": _DURATION_SCOPE,
        "predictions": predictions,
        "verified_call_ids": sorted(item["call_id"] for item in verified),
        "contract_verified_read_call_ids": sorted(call.call_id for call in contract_reads),
        "observed_call_ids": sorted(identities),
        "receipt_digest": canonical_digest(
            [call.to_dict() for call in sorted(calls, key=lambda c: c.call_id)]
        ),
        "brier_score": (probability - int(success)) ** 2
        if success is not None and probability is not None
        else None,
        "cost_error_units": cost - predictions["cost_units"]["value"]
        if cost is not None and predictions["cost_units"]["value"] is not None
        else None,
        "duration_error_ms": duration - predictions["duration_ms"]["value"]
        if duration is not None and predictions["duration_ms"]["value"] is not None
        else None,
    }
    return {**source, "observation_id": canonical_digest(source)}


def calibrate_selection_outcomes(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Brier/reliability summaries, without relabeling missing outcomes or training."""
    if len(rows) > 256:
        raise SelectionFeedbackBlocked("selection_calibration_window_exceeded")
    unique: dict[str, dict] = {}
    for row in rows:
        identity = row.get("observation_id")
        if (
            not isinstance(identity, str)
            or not identity
            or identity != canonical_digest({k: v for k, v in row.items() if k != "observation_id"})
        ):
            raise SelectionFeedbackBlocked("selection_observation_changed")
        key = row.get("decision_id")
        if not isinstance(key, str) or not key:
            raise SelectionFeedbackBlocked("selection_observation_identity_missing")
        if key in unique and unique[key] != row:
            raise SelectionFeedbackBlocked("selection_conflicting_observation")
        unique[key] = row
    labeled = [row for row in unique.values() if type(row.get("success")) is bool]
    predicted = [
        row
        for row in labeled
        if _finite(
            (row.get("predictions", {}).get("success_probability") or {}).get("value"), maximum=1
        )
    ]
    bins = []
    for index in range(10):
        group = [
            row
            for row in predicted
            if min(int(row["predictions"]["success_probability"]["value"] * 10), 9) == index
        ]
        if group:
            bins.append(
                {
                    "lower": index / 10,
                    "upper": (index + 1) / 10,
                    "count": len(group),
                    "predicted": sum(
                        row["predictions"]["success_probability"]["value"] for row in group
                    )
                    / len(group),
                    "observed": sum(row["success"] for row in group) / len(group),
                }
            )
    return {
        "observations": len(unique),
        "labeled": len(labeled),
        "unknown": len(unique) - len(labeled),
        "predicted": len(predicted),
        "success_rate": sum(row["success"] for row in labeled) / len(labeled) if labeled else None,
        "brier_score": sum(
            (row["predictions"]["success_probability"]["value"] - int(row["success"])) ** 2
            for row in predicted
        )
        / len(predicted)
        if predicted
        else None,
        "bins": bins,
        "scope": _SUCCESS_SCOPE,
        "status": "observational",
        "policy_updated": False,
    }


def selection_history(
    repository: Any, run: AgentRun, *, limit: int = _MAX_HISTORY
) -> dict[str, Any]:
    """Inspect a bounded SQL window, then filter exact authority and context."""
    if type(limit) is not int or not 1 <= limit <= _MAX_HISTORY:
        raise SelectionFeedbackBlocked("selection_history_limit_invalid")
    state = run.metadata.get("plan_selection") or {}
    context = state.get("evaluation_context") or {}
    if not isinstance(state.get("goal_comparison_digest"), str) or any(
        not isinstance(context.get(key), str) or not context[key] for key in _HISTORY_CONTEXT_KEYS
    ):
        return {
            "status": "BLOCKED",
            "blocked_reason": "selection_context_incomplete",
            "outcomes": [],
            "calibration": calibrate_selection_outcomes([]),
        }
    rows = []
    # Do not use the repository's post-filter scanning mode: one owner-window
    # is bounded before tenant/context filtering, even on large legacy tables.
    for previous in repository.list_recent(user_id=run.user_id, limit=limit):
        if previous.run_id == run.run_id or _scope(previous) != _scope(run):
            continue
        try:
            outcome = selection_outcome(previous)
        except (SelectionFeedbackBlocked, ValueError, TypeError, KeyError):
            continue
        if (
            outcome["goal_comparison_digest"] == state.get("goal_comparison_digest")
            and outcome["policy_version"] == state.get("policy_version")
            and all(
                outcome["evaluation_context"].get(key) == context[key]
                for key in _HISTORY_CONTEXT_KEYS
            )
        ):
            rows.append(outcome)
    return {
        "status": "observational",
        "outcomes": rows,
        "calibration": calibrate_selection_outcomes(rows),
        "window_limit": limit,
    }


def compare_selection_cohorts(
    repository: Any,
    reference: AgentRun,
    *,
    baseline_run_ids: list[str],
    candidate_run_ids: list[str],
) -> dict[str, Any]:
    """Compare original SQL receipts for frozen paired cases; never grant release."""
    cohorts = []
    for ids in (baseline_run_ids, candidate_run_ids):
        if (
            not 1 <= len(ids) <= 64
            or len(set(ids)) != len(ids)
            or any(not isinstance(item, str) or not item for item in ids)
        ):
            raise SelectionFeedbackBlocked("selection_cohort_invalid")
        cohort = {}
        for identity in ids:
            run = repository.get(identity)
            if run is None or _scope(run) != _scope(reference):
                raise SelectionFeedbackBlocked("selection_cohort_scope_changed")
            row = selection_outcome(run)
            context = row["evaluation_context"]
            case = context.get("case_id")
            if (
                not isinstance(case, str)
                or not case
                or case in cohort
                or any(
                    not isinstance(context.get(key), str) or not context[key]
                    for key in _CONTEXT_KEYS
                )
            ):
                raise SelectionFeedbackBlocked("selection_cohort_context_incomplete")
            cohort[case] = row
        cohorts.append(cohort)
    baseline, candidate = cohorts
    if set(baseline) != set(candidate) or set(baseline_run_ids) & set(candidate_run_ids):
        raise SelectionFeedbackBlocked("selection_cohort_cases_changed")
    pairs = [(baseline[key], candidate[key]) for key in sorted(baseline)]
    if any(
        a["goal_comparison_digest"] != b["goal_comparison_digest"]
        or any(
            a["evaluation_context"][key] != b["evaluation_context"][key] for key in _CONTEXT_KEYS
        )
        for a, b in pairs
    ):
        raise SelectionFeedbackBlocked("selection_cohort_context_changed")
    labeled = [
        (a, b) for a, b in pairs if type(a["success"]) is bool and type(b["success"]) is bool
    ]
    return {
        "status": "comparable" if len(labeled) == len(pairs) else "incomplete",
        "case_ids": sorted(baseline),
        "pairs": len(pairs),
        "labeled_pairs": len(labeled),
        "success_rate_delta": sum(int(b["success"]) - int(a["success"]) for a, b in labeled)
        / len(labeled)
        if labeled
        else None,
        "cost_units_delta": sum(b["cost_units"] - a["cost_units"] for a, b in pairs) / len(pairs)
        if all(a["cost_units"] is not None and b["cost_units"] is not None for a, b in pairs)
        else None,
        "duration_ms_delta": sum(b["duration_ms"] - a["duration_ms"] for a, b in pairs) / len(pairs)
        if all(a["duration_ms"] is not None and b["duration_ms"] is not None for a, b in pairs)
        else None,
        "evidence_digest": canonical_digest(
            [[a["observation_id"], b["observation_id"]] for a, b in pairs]
        ),
        "success_scope": _SUCCESS_SCOPE,
        "causal_improvement_proven": False,
        "production_acceptance": False,
        "release_authorized": False,
    }


def selection_learning_candidate(run: AgentRun) -> dict[str, Any]:
    if not run.metadata.get("plan_selection"):
        return {}
    source = selection_outcome(run)
    if source["success"] is None:
        raise SelectionFeedbackBlocked(source["blocked_reason"])
    return {
        "candidate_id": source["observation_id"],
        "kind": "candidate_plan_selection",
        "source": source,
        "stage": "proposed",
        "acceptance": "BLOCKED",
        "blocked_reason": "independent_holdout_and_release_authority_required",
        "automatically_applied": False,
        "governance": {
            "owner": "existing_evolution_reflection",
            "target": "soft_constraints",
            "stages": ["proposed", "shadow", "canary", "promoted"],
            "training": "existing_OnlineLearner_after_independent_admission",
            "rollback": "restore_previously_authorized_policy_version",
            "required_evidence": [
                "frozen_paired_holdout",
                "independent_judge",
                "release_authority",
                "canary_receipts",
                "rollback_readback",
            ],
        },
    }


def selection_learning_metadata(run: AgentRun) -> dict[str, Any]:
    if not run.metadata.get("plan_selection"):
        return {}
    state, _, _ = _selection(run)
    return {
        "selection_decision_id": state["decision_id"],
        "selection_candidate_id": state["selected_candidate_id"],
        "selection_policy_version": str(state.get("policy_version") or ""),
        "selection_policy_promotion": "independent_evaluation_required",
    }


def propose_selection_learning(repository: Any, run: AgentRun) -> None:
    """Called after original terminal commit; bus retry never executes a plan."""
    if not run.metadata.get("plan_selection"):
        return
    try:
        committed = repository.get(run.run_id)
        if committed is None or _scope(committed) != _scope(run):
            raise SelectionFeedbackBlocked("selection_source_uncommitted")
        if canonical_digest(committed.metadata.get("plan_selection")) != canonical_digest(
            run.metadata.get("plan_selection")
        ):
            raise SelectionFeedbackBlocked("selection_source_changed")
        candidate = selection_learning_candidate(committed)
    except (SelectionFeedbackBlocked, ValueError, TypeError, KeyError) as exc:
        run.metadata["selection_learning"] = {
            "acceptance": "BLOCKED",
            "blocked_reason": getattr(exc, "code", "selection_evidence_invalid"),
            "automatically_applied": False,
        }
        return
    previous = run.metadata.get("selection_learning") or {}
    if previous.get("candidate_id") == candidate["candidate_id"] and previous.get("queued") is True:
        return
    from app.mod_sdk.neuro_bus_runtime import publish_neuro_event_runtime

    try:
        queued = publish_neuro_event_runtime(
            "evolution.reflect",
            {
                "action": "propose",
                "target": "soft_constraints",
                "deduplication_key": candidate["candidate_id"],
                "critique": "原 SQL 候选选优结果待独立留出、影子和灰度复验；没有发布授权",
                "proposal": candidate,
                "evidence": candidate["source"],
            },
            "ai_service",
        )
    except RECOVERABLE_ERRORS:
        queued = False
    run.metadata["selection_learning"] = {
        **candidate,
        "queued": bool(queued),
        "delivery_status": "queued" if queued else "neurobus_unavailable",
    }

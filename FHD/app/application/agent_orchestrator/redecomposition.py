"""Decision context and lifetime limits for the existing native decision owner.

These functions never invoke a model, execute a tool or save a second plan. The
host reserves attempts with the original run's SQL CAS before validating a
proposal; Codex chooses the alternative and the existing execution gates remain
responsible for its authority and actual spend.
"""

from __future__ import annotations

import copy
import hashlib
import json
import math
import time
from typing import Any

from app.application.agent_orchestrator.run_models import AgentRun, utc_now_iso
from app.application.agent_runtime.verification_budget import (
    budget_exceeded_payload,
    extract_ai_cost_budget_units,
)
from app.application.workflow.workflow_types import PlanGraph, plan_from_dict, plan_to_dict

_MAX_ATTEMPTS = 4
_MAX_WITHOUT_PROGRESS = 2


class RedecompositionBlocked(ValueError):
    """A proposal may stop without changing or replaying the original work."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _digest(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(
            value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
        ).encode()
    ).hexdigest()


def _state(run: AgentRun) -> tuple[dict[str, Any], list[dict[str, Any]], dict[str, int]]:
    state = run.metadata.get("plan_revision", {})
    if not isinstance(state, dict):
        raise RedecompositionBlocked("revision_state_invalid", "计划修订账本无效，保留原任务")
    version = state.get("version", 0)
    attempts = state.get("attempts", [])
    limits = state.get("limits", {})
    if (
        type(version) is not int
        or version < 0
        or not isinstance(attempts, list)
        or not isinstance(limits, dict)
    ):
        raise RedecompositionBlocked("revision_state_invalid", "计划修订计数或上限无效")
    selected = {}
    for key, maximum in (
        ("max_attempts", _MAX_ATTEMPTS),
        ("max_without_progress", _MAX_WITHOUT_PROGRESS),
    ):
        value = limits.get(key, maximum)
        if type(value) is not int or not 0 <= value <= maximum:
            raise RedecompositionBlocked("revision_state_invalid", "原任务重拆上限无效")
        selected[key] = value
    if len(attempts) > _MAX_ATTEMPTS:
        raise RedecompositionBlocked("revision_state_invalid", "原任务重拆历史超过宿主上限")
    identities = set()
    for row in attempts:
        if (
            not isinstance(row, dict)
            or not isinstance(row.get("attempt_id"), str)
            or not row["attempt_id"]
            or row["attempt_id"] in identities
            or type(row.get("base_version")) is not int
            or not 0 <= row["base_version"] <= version
            or any(
                not isinstance(row.get(key), str) or len(row[key]) != 64
                for key in ("proposal_digest", "progress_digest")
            )
        ):
            raise RedecompositionBlocked("revision_state_invalid", "原任务重拆历史身份无效")
        identities.add(row["attempt_id"])
    return state, attempts, selected


def _progress(run: AgentRun) -> tuple[list[dict[str, Any]], str]:
    from app.application.agent_orchestrator.plan_revision import frozen_verified_results

    artifacts = frozen_verified_results(run)
    # Re-verification timestamps and counters can change without a new effect.
    # Only independently accepted output content and original call identity count.
    progress = [
        {key: row.get(key) for key in ("node_id", "call_id", "input_digest", "output_digest")}
        for row in artifacts
    ]
    return artifacts, _digest(sorted(progress, key=lambda row: str(row.get("node_id", ""))))


def _budget_check(
    run: AgentRun, *, estimated_cost_units: int = 0, estimated_duration_ms: int = 0
) -> None:
    if (
        type(estimated_cost_units) is not int
        or estimated_cost_units < 0
        or type(estimated_duration_ms) is not int
        or estimated_duration_ms < 0
    ):
        raise RedecompositionBlocked("revision_estimate_invalid", "替代方案成本和时长估计无效")
    reserved = run.metadata.get("reserved_cost_units", 0)
    if type(reserved) is not int or reserved < 0:
        raise RedecompositionBlocked("revision_budget_invalid", "原任务预留费用无效")
    runtime = run.metadata.get("xiaox_runtime") or {}
    if not isinstance(runtime, dict):
        raise RedecompositionBlocked("revision_budget_invalid", "原任务运行预算无效")
    from app.application.agent_runtime.verification_budget import verification_reserve

    _calls, review_cost = verification_reserve(runtime)
    if rejection := budget_exceeded_payload(
        run,
        additional_cost_units=reserved + review_cost + estimated_cost_units,
        scope="plan_revision",
    ):
        raise RedecompositionBlocked(rejection["error_code"], rejection["message"])
    # Existing native runs freeze the execution deadline separately from review.
    # A new plan cannot acquire a new wall-clock envelope.
    deadline = runtime.get("execution_deadline_at", runtime.get("deadline_at"))
    if runtime.get("active_budget"):
        from app.application.agent_runtime.verification_budget import runtime_time_remaining

        if estimated_duration_ms / 1000 >= runtime_time_remaining(run, runtime):
            raise RedecompositionBlocked("runtime_budget_exhausted", "原任务剩余时长不足以重拆")
    elif deadline is not None:
        if type(deadline) not in (int, float) or not math.isfinite(deadline):
            raise RedecompositionBlocked("revision_budget_invalid", "原任务时限无效")
        if time.time() + estimated_duration_ms / 1000 >= deadline:
            raise RedecompositionBlocked("runtime_budget_exhausted", "原任务剩余时长不足以重拆")


def reserve_redecomposition_attempt(
    run: AgentRun,
    *,
    attempt_id: str,
    expected_version: int,
    proposal: dict[str, Any],
) -> dict[str, Any]:
    """Reserve once on a detached snapshot; caller MUST CAS-persist before use.

    Rejections after reservation still consume the original task's attempt. The
    record is immutable, so a crash, new plan or retry cannot refill the limit.
    """
    if run.status in {"completed", "cancelled", "paused", "rejected"}:
        raise RedecompositionBlocked("revision_run_inactive", "原任务已结束或暂停，不允许重拆")
    state, attempts, limits = _state(run)
    if type(expected_version) is not int or expected_version != state.get("version", 0):
        raise RedecompositionBlocked("revision_conflict", "原计划已变化，请重新读取任务证据")
    if not isinstance(attempt_id, str) or not 0 < len(attempt_id) <= 160:
        raise RedecompositionBlocked("revision_attempt_invalid", "计划修订尝试身份无效")
    if not isinstance(proposal, dict):
        raise RedecompositionBlocked("revision_proposal_invalid", "替代计划必须是结构化对象")
    proposal_digest = _digest(proposal)
    previous = next((row for row in attempts if row["attempt_id"] == attempt_id), None)
    if previous is not None:
        if (
            previous["base_version"] != expected_version
            or previous["proposal_digest"] != proposal_digest
        ):
            raise RedecompositionBlocked("revision_attempt_conflict", "同一尝试不能更换替代计划")
        return copy.deepcopy(previous)
    _budget_check(run)
    if len(attempts) >= limits["max_attempts"]:
        raise RedecompositionBlocked("revision_attempts_exhausted", "原任务累计重拆次数已达上限")
    _artifacts, progress_digest = _progress(run)
    if (
        sum(row["progress_digest"] == progress_digest for row in attempts)
        >= limits["max_without_progress"]
    ):
        raise RedecompositionBlocked("revision_no_progress", "没有新增已核验成果，停止重复重拆")
    record = {
        "attempt_id": attempt_id,
        "base_version": expected_version,
        "proposal_digest": proposal_digest,
        "progress_digest": progress_digest,
        "created_at": utc_now_iso(),
    }
    run.metadata["plan_revision"] = {
        **copy.deepcopy(state),
        "version": expected_version,
        "attempts": [*copy.deepcopy(attempts), record],
        "limits": limits,
    }
    return copy.deepcopy(record)


def validate_redecomposition_candidate(
    run: AgentRun,
    plan: PlanGraph,
    *,
    estimated_cost_units: int = 0,
    estimated_duration_ms: int = 0,
) -> str:
    """Reject repeat/no-op plans and preserve the original spend and time limits."""
    from app.application.agent_orchestrator.plan_revision import plan_fingerprint

    state, _attempts, _limits = _state(run)
    _budget_check(
        run,
        estimated_cost_units=estimated_cost_units,
        estimated_duration_ms=estimated_duration_ms,
    )
    current = plan_from_dict(run.metadata.get("plan"))
    if current is None:
        raise RedecompositionBlocked("revision_plan_missing", "原任务执行图缺失")
    fingerprint = str(plan_fingerprint(plan))
    history = state.get("history", [])
    if not isinstance(history, list) or any(not isinstance(row, dict) for row in history):
        raise RedecompositionBlocked("revision_state_invalid", "原计划历史无效")
    seen = {
        value
        for row in history
        for key in ("fingerprint", "base_fingerprint")
        if isinstance(value := row.get(key), str)
    }
    seen.add(plan_fingerprint(current))
    if fingerprint in seen:
        raise RedecompositionBlocked(
            "revision_duplicate_plan", "替代计划与已尝试计划等价，必须改变实际执行方法"
        )
    return fingerprint


def build_redecomposition_context(run: AgentRun) -> dict[str, Any]:
    """Read-only evidence for the existing Codex thread, never new authority."""
    from app.application.agent_orchestrator.plan_revision import (
        FailureImpact,
        classify_local_failure,
        failure_impact,
        goal_digest,
    )
    from app.domain.task_lifecycle.results import execution_result_outcome_unknown

    state, attempts, limits = _state(run)
    plan = plan_from_dict(run.metadata.get("plan"))
    if plan is None:
        raise RedecompositionBlocked("revision_plan_missing", "原任务执行图缺失")
    failures = [
        classify_local_failure(run, step)
        for step in run.steps
        if (
            step.status == "failed"
            or (
                step.status in {"running", "retrying", "waiting_user"}
                and execution_result_outcome_unknown(step.output, include_execution=True)
            )
        )
        and step.step_id not in (state.get("superseded_step_ids") or [])
    ]
    impact = (
        failure_impact(plan, [failure.node_id for failure in failures])
        if failures
        else FailureImpact(
            root_node_ids=[],
            affected_node_ids=[],
            independent_node_ids=[node.node_id for node in plan.nodes],
            implicit_edges=[],
            unknown_dependencies=False,
        )
    )
    artifacts, progress_digest = _progress(run)
    verified = {str(row.get("node_id") or "") for row in artifacts}
    return {
        "protocol": "local_redecomposition_context.v1",
        "run_id": run.run_id,
        "parent_run_id": str(
            (run.metadata.get("runtime_context") or {}).get("parent_run_id") or ""
        ),
        "base_version": state.get("version", 0),
        "goal_digest": goal_digest(run),
        "original_goal": run.message,
        "active_plan": {
            **{key: value for key, value in plan_to_dict(plan).items() if key != "metadata"},
            "node_contracts": copy.deepcopy(plan.metadata.get("node_contracts") or {}),
        },
        "failures": [failure.model_dump(mode="json") for failure in failures],
        "impact": impact.model_dump(mode="json"),
        "verified_results": artifacts,
        "remaining_nodes": [node.node_id for node in plan.nodes if node.node_id not in verified],
        "progress_digest": progress_digest,
        "attempts_used": len(attempts),
        "limits": limits,
        "cost_budget_units": extract_ai_cost_budget_units(run.metadata),
        "cost_spent_units": run.metadata.get("ai_cost_units_total", 0),
        "capability_discovery": ["capability_search", "capability_describe"],
        "evidence_lookup": "task_evidence",
        "decision_owner": "original_native_runtime",
        "constraints": [
            "保留原始目标、条件、身份和已核验成果；只重新分解剩余工作",
            "未知副作用先核对原请求和业务事实；不得把超时当作未执行",
            "替代方案须比较成功依据、成本、风险、收益和粒度；目录发现不授予权限",
            "新动作仍通过原工具权限、审批、预算、去重和独立核验",
            "学习建议仅来自原 SQL 独立留出证据，不授予权限或重置预算；方案仍由原决策线程选择",
        ],
    }


def recovery_learning_metadata(run: AgentRun) -> dict[str, Any]:
    """Project verified lineage to the existing memory path, never publish a policy."""
    state, attempts, _limits = _state(run)
    has_candidates = bool(run.metadata.get("strategy_candidates"))
    if not attempts and not state.get("history") and not has_candidates:
        return {}
    history = state.get("history") or []
    metadata = {
        "recovery_attempt_count": len(attempts),
        "recovery_plan_version": state.get("version", 0),
        "recovery_lineage_sha256": _digest(state),
        "recovery_strategy_history": json.dumps(
            [
                {
                    key: row.get(key, (row.get("proposal") or {}).get(key))
                    for key in (
                        "version",
                        "reason",
                        "replacements",
                        "fingerprint",
                        "selected_strategy",
                    )
                    if key in row or key in (row.get("proposal") or {})
                }
                for row in history
                if isinstance(row, dict)
            ],
            ensure_ascii=False,
            sort_keys=True,
        ),
        "recovery_policy_promotion": "independent_evaluation_required",
    }
    if has_candidates:
        from app.application.agent_orchestrator.strategy_assessment import candidate_quality

        metadata["recovery_strategy_quality"] = json.dumps(
            candidate_quality(run), ensure_ascii=False, sort_keys=True
        )
    return metadata


def recovery_learning_candidate(run: AgentRun) -> dict[str, Any]:
    """Propose evaluation from actual local effects, never infer policy improvement.

    The caller must bind this projection to the committed original run before
    publishing it. A prior preserved receipt cannot count as a recovery success.
    Neither a self-reported score nor an incoming 'approved' flag is consumed.
    """
    from app.application.agent_orchestrator.plan_revision import goal_digest
    from app.application.agent_orchestrator.result_verification import summarize_verification
    from app.domain.task_lifecycle.results import execution_result_outcome_unknown

    state, _attempts, _limits = _state(run)
    history = state.get("history") or []
    if not history:
        return {}
    if run.status not in {"completed", "failed"}:
        raise RedecompositionBlocked("recovery_outcome_pending", "恢复任务尚未取得终态证据")
    if any(
        call.status == "running"
        or execution_result_outcome_unknown(call.output, include_execution=True)
        for call in run.tool_calls
    ):
        raise RedecompositionBlocked("recovery_outcome_unknown", "未知副作用不能作为学习结果")
    artifacts, progress_digest = _progress(run)
    preserved = {
        artifact["call_id"]
        for row in history
        for artifact in (row.get("local_failure") or {}).get("preserved_results", [])
        if isinstance(artifact, dict) and isinstance(artifact.get("call_id"), str)
    }
    replacement_ids = {
        identity
        for row in history
        for group in ((row.get("proposal") or {}).get("replacements") or {}).values()
        for identity in group
    }
    recovered = [
        row["call_id"]
        for row in artifacts
        if row.get("node_id") in replacement_ids and row["call_id"] not in preserved
    ]
    report = summarize_verification(run)
    if run.status == "completed" and (report.get("accepted") is not True or not recovered):
        raise RedecompositionBlocked(
            "recovery_effect_unverified", "缺少替代任务新增的独立核验成果，不能学习恢复成功"
        )
    failure_codes = sorted(
        {
            str(failure.get("error_code") or "unknown")
            for row in history
            for failure in (row.get("local_failure") or {}).get("failures", [])
            if isinstance(failure, dict)
        }
    )
    context = run.metadata.get("runtime_context") or {}
    source = {
        "run_id": run.run_id,
        "owner_id": run.user_id,
        "tenant_id": str(context.get("tenant_id") or ""),
        "mod_id": str(context.get("mod_id") or context.get("active_mod_id") or ""),
        "plan_version": state.get("version", 0),
        "goal_digest": goal_digest(run),
        "lineage_digest": _digest(state),
        "progress_digest": progress_digest,
        "verified_replacement_call_ids": sorted(recovered),
        "failure_codes": failure_codes,
        "observed_outcome": "verified_local_effect" if run.status == "completed" else "failed",
        "fingerprints": [row.get("fingerprint") for row in history],
    }
    if run.metadata.get("strategy_candidates"):
        from app.application.agent_orchestrator.strategy_assessment import candidate_quality

        source["strategy_quality"] = candidate_quality(run)
    return {
        "candidate_id": _digest(source),
        "kind": "local_recovery_strategy",
        "source": source,
        "stage": "proposed",
        "acceptance": "BLOCKED",
        "blocked_reason": "independent_holdout_and_release_authority_required",
        "automatically_applied": False,
    }

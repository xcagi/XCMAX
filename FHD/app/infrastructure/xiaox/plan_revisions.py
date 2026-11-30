"""Expose original-run revisions to the existing Codex MCP decision owner."""

from __future__ import annotations

import copy
import time
from typing import Any

from pydantic import ValidationError

from app.application.agent_orchestrator.budget import (
    apply_ai_budget_metadata,
    budget_exceeded_payload,
    extract_ai_cost_budget_units,
)
from app.application.agent_orchestrator.plan_revision import PlanRevision, PlanRevisionError
from app.application.agent_orchestrator.plan_revision_storage import prepare_plan_revision
from app.application.agent_orchestrator.redecomposition import (
    RedecompositionBlocked,
    build_redecomposition_context,
    reserve_redecomposition_attempt,
    validate_redecomposition_candidate,
)
from app.application.agent_orchestrator.run_models import active_plan_steps
from app.application.agent_orchestrator.task_models import mod_id_of_run, tenant_id_of_run
from app.application.workflow.workflow_types import plan_from_dict
from app.infrastructure.xiaox.binding import XiaoxBindingError, canonical_digest


def bound_revision_child(bridge: Any, binding: Any, call_id: str) -> tuple[Any, dict, Any]:
    binding = bridge.store.check_current(binding.run_id, generation=binding.metadata["generation"])
    call = binding.metadata.get("calls", {}).get(call_id)
    if not isinstance(call, dict):
        raise XiaoxBindingError("call_missing", "当前原任务没有该调用")
    bridge.authorized_action_spec(binding, call)
    child = bridge.store.repository.get(str(call.get("child_run_id") or ""))
    if child is None:
        raise XiaoxBindingError("revision_child_missing", "原子任务尚未持久登记")
    if (
        child.user_id != binding.run.user_id
        or tenant_id_of_run(child) != tenant_id_of_run(binding.run)
        or mod_id_of_run(child) != mod_id_of_run(binding.run)
        or (child.metadata.get("runtime_context") or {}).get("parent_run_id") != binding.run_id
        or (child.metadata.get("task_context") or {}).get("task_id") != call.get("child_task_id")
    ):
        raise XiaoxBindingError("owner_changed", "子任务不属于原账号、租户、Mod 和父任务")
    return binding, call, child


def recovery_context(bridge: Any, binding: Any, call_id: str) -> dict[str, Any]:
    binding, _call, child = bound_revision_child(bridge, binding, call_id)
    from app.infrastructure.xiaox.receipts import _safe_output

    return {
        "success": True,
        "call_id": call_id,
        "parent_run_id": binding.run_id,
        "original_goal": copy.deepcopy(binding.run.metadata.get("runtime_goal_contract") or {}),
        "recovery": _safe_output(build_redecomposition_context(child)),
        "revision_schema": PlanRevision.model_json_schema(),
        "submission_tool": "revise_task_plan",
        "capability_tools": ["capability_search", "capability_describe"],
    }


def _parent_reservation(binding: Any, call_id: str, child: Any, cost: int) -> tuple[Any, int]:
    """Reopen only the original call's remaining envelope in its original ledger."""
    from app.application.agent_runtime.verification_budget import verification_reserve
    from app.domain.task_lifecycle.agent_runtime_results import model_unsettled

    metadata = binding.metadata
    if metadata.get("active_phase") == "verification" or metadata.get("waiting_input"):
        raise XiaoxBindingError("waiting_user", "原任务当前不能修改执行计划")
    if model_unsettled(metadata):
        raise XiaoxBindingError("reconciliation_required", "原模型请求或费用尚待核对")
    deadline = metadata.get("execution_deadline_at", metadata.get("deadline_at"))
    if deadline is not None and time.time() >= float(deadline):
        raise XiaoxBindingError("runtime_budget_exhausted", "原任务执行时限已耗尽")
    calls = metadata.get("calls") or {}
    current = calls[call_id]
    target_id = current["child_task_id"]
    if any(
        row.get("child_task_id") != target_id
        and (
            row.get("state") not in {"completed", "failed", "cancelled", "rejected", "blocked"}
            or (row.get("receipt") or {}).get("pending_approval")
        )
        for row in calls.values()
    ):
        raise XiaoxBindingError("call_in_progress", "原任务其它业务效果仍在执行或等待审批")
    reserved = int(binding.run.metadata.get("reserved_cost_units") or 0)
    already = int(current.get("reservation_units") or 0)
    _calls, review_cost = verification_reserve(metadata)
    child_limit = extract_ai_cost_budget_units(child.metadata)
    remaining_child = (
        max(child_limit - int(child.metadata.get("ai_cost_units_total") or 0), 0)
        if child_limit is not None
        else cost
    )
    other_reserved = max(reserved - already, 0)
    parent_limit = extract_ai_cost_budget_units(binding.run.metadata)
    available = (
        max(
            parent_limit
            - int(binding.run.metadata.get("ai_cost_units_total") or 0)
            - other_reserved
            - review_cost,
            0,
        )
        if parent_limit is not None
        else remaining_child
    )
    reservation = min(remaining_child, available)
    if reservation < cost:
        raise XiaoxBindingError("budget_exceeded", "原父子任务剩余预算不足，未切换计划")
    if budget_exceeded_payload(
        binding.run,
        additional_cost_units=other_reserved + reservation + review_cost,
        scope="plan_revision",
    ):
        raise XiaoxBindingError("budget_exceeded", "原父任务剩余预算不足，未切换计划")
    parent = copy.deepcopy(binding.run)
    parent_meta = parent.metadata["xiaox_runtime"]
    for row in parent_meta["calls"].values():
        if row.get("child_task_id") == target_id:
            row.update(state="queued", reservation_units=reservation, reservation_state="held")
    parent.metadata["reserved_cost_units"] = other_reserved + reservation
    return parent, reservation


def submit_revision(bridge: Any, binding: Any, args: dict[str, Any]) -> dict[str, Any]:
    """Validate, atomically publish, then notify the original AgentTaskDispatcher."""
    call_id = str(args.get("call_id") or "")
    binding, _call, child = bound_revision_child(bridge, binding, call_id)
    attempt_id = args.get("attempt_id")
    if not isinstance(attempt_id, str):
        raise XiaoxBindingError("invalid_attempt", "重拆尝试必须使用稳定的字符串标识")
    proposal = args.get("revision")
    try:
        revision = PlanRevision.model_validate(proposal)
        proposal = revision.model_dump(mode="json")
        state = child.metadata.get("plan_revision") or {}
        # A lost ACK returns the same original task, never submits another version.
        if revision.base_version < state.get("version", 0):
            attempt = next(
                (
                    row
                    for row in state.get("attempts", [])
                    if row.get("attempt_id") == attempt_id
                ),
                None,
            )
            if (
                attempt
                and attempt.get("proposal_digest") == canonical_digest(proposal)
                and any(
                    row.get("base_version") == revision.base_version
                    and row.get("proposal") == revision.model_dump(mode="json")
                    for row in state.get("history", [])
                )
            ):
                return {
                    "success": True,
                    "revision_committed": True,
                    "replayed": True,
                    "plan_version": state["version"],
                    "receipt": bridge._evidence(binding, call_id),
                }
            raise XiaoxBindingError("revision_conflict", "原计划版本已经变化")
        reserved = copy.deepcopy(child)
        reserve_redecomposition_attempt(
            reserved,
            attempt_id=attempt_id,
            expected_version=revision.base_version,
            proposal=proposal,
        )
        if not bridge.store.repository.save_if_unchanged(reserved, child):
            raise XiaoxBindingError("revision_conflict", "原任务进展已变化，请重新读取证据")
        child = bridge.store.repository.get(child.run_id)
        candidate = prepare_plan_revision(child, revision)
        graph = plan_from_dict(candidate.metadata["plan"])
        assert graph is not None
        digests = args.get("schema_digests")
        if not isinstance(digests, dict) or set(digests) != {
            node.node_id for node in revision.nodes
        }:
            raise XiaoxBindingError("schema_changed", "替代节点必须逐项绑定当前能力契约摘要")
        cost = 0
        for node in revision.nodes:
            admitted = bridge.preflight_action(
                binding,
                {
                    "tool_id": node.tool_id,
                    "action": node.action,
                    "params": node.params,
                    "schema_digest": digests[node.node_id],
                },
                for_revision=True,
                allow_references_from=set(node.depends_on),
            )
            if isinstance(admitted, dict):
                raise XiaoxBindingError(
                    str(admitted.get("error_code") or "revision_params_invalid"),
                    str(admitted.get("message") or "替代任务未通过原始能力准入检查"),
                )
            spec, parameters = admitted.spec, admitted.params
            if parameters != node.params:
                raise XiaoxBindingError(
                    "revision_params_noncanonical", "替代参数必须使用能力 schema 的规范形式"
                )
            if node.risk != spec.risk or node.idempotent != spec.idempotent:
                raise XiaoxBindingError(
                    "revision_policy_mismatch", "替代任务风险和幂等属性必须使用宿主契约"
                )
            if revision.contracts[node.node_id].output_schema != spec.output_schema:
                raise XiaoxBindingError(
                    "revision_output_mismatch", "替代任务输出合同必须来自宿主能力目录"
                )
            level = binding.context.get("execution_autonomy_level")
            if level in {1, 2} and not (admitted.safe_read or admitted.isolated_artifact):
                raise XiaoxBindingError(
                    "autonomy_level_denied", "当前自治等级不允许自动扩展业务写入计划"
                )
            cost += int(spec.cost_units or 0)
        validate_redecomposition_candidate(
            child,
            graph,
            estimated_cost_units=max(cost, revision.estimated_cost_units),
            estimated_duration_ms=revision.estimated_duration_ms,
        )
        if bridge.orchestrator._preflight_resume_plan(
            candidate, child.metadata.get("runtime_context") or {}
        ):
            raise XiaoxBindingError(
                "revision_preflight_failed", "替代图未通过当前权限、参数与依赖复核"
            )
        # Re-read after validation: revocation, consumed budget or another model
        # action must win before the child and original reservation publish.
        binding, _call, latest = bound_revision_child(bridge, binding, call_id)
        if latest.to_dict() != child.to_dict():
            raise XiaoxBindingError("revision_conflict", "原任务已有新的回执或进度")
        parent, reservation = _parent_reservation(
            binding, call_id, child, max(cost, revision.estimated_cost_units)
        )
        apply_ai_budget_metadata(
            candidate,
            {
                "ai_cost_budget_units": int(child.metadata.get("ai_cost_units_total") or 0)
                + reservation
            },
        )
        if not bridge.store.repository.commit_plan_revision(
            candidate,
            child,
            parent=parent,
            parent_previous=binding.run,
        ):
            raise XiaoxBindingError("revision_conflict", "计划或父任务预算并发变化，修订未提交")
    except (PlanRevisionError, RedecompositionBlocked) as exc:
        raise XiaoxBindingError(exc.code, str(exc)) from exc
    except ValidationError as exc:
        raise XiaoxBindingError("revision_contract_invalid", "替代计划不符合严格修订合同") from exc
    except ValueError as exc:
        if isinstance(exc, XiaoxBindingError):
            raise
        raise XiaoxBindingError("revision_rejected", str(exc)) from exc
    # Existing startup/coordinator already scans the same durable queue. A crash
    # here leaves the queued original run recoverable without a second scheduler.
    from app.application.agent_orchestrator.task_dispatcher import get_agent_task_dispatcher

    get_agent_task_dispatcher().notify()
    return {
        "success": True,
        "revision_committed": True,
        "verified": False,
        "run_id": candidate.run_id,
        "plan_version": candidate.metadata["plan_revision"]["version"],
        "receipt": bridge._evidence(bridge.store.get(binding.run_id), call_id),
    }


def revised_receipt_matches(child: Any, call: dict[str, Any]) -> bool:
    """Bind a revised graph to its immutable original call and every active step."""
    state = child.metadata.get("plan_revision") or {}
    history = state.get("history") or []
    if not history or state.get("version") != len(history):
        return False
    original = (history[0].get("plan") or {}).get("nodes") or []
    if len(original) != 1 or canonical_digest(
        {key: original[0].get(key) for key in ("tool_id", "action", "params")}
    ) != call.get("fingerprint"):
        return False
    nodes = (child.metadata.get("plan") or {}).get("nodes") or []
    steps = {step.node_id: step for step in active_plan_steps(child)}
    if set(steps) != {node.get("node_id") for node in nodes}:
        return False
    return all(
        (node.get("tool_id"), node.get("action"), node.get("params"), node.get("depends_on") or [])
        == (
            steps[node["node_id"]].tool_id,
            steps[node["node_id"]].action,
            steps[node["node_id"]].params,
            steps[node["node_id"]].depends_on,
        )
        for node in nodes
    )

"""Shared public response and ownership helpers for Agent API routers."""

from __future__ import annotations

import copy
import logging
import time
import uuid
from collections.abc import Callable
from dataclasses import replace
from typing import Any, TypeVar, cast

from fastapi.responses import JSONResponse

from app.application.agent_orchestrator import AgentOrchestrator
from app.application.agent_orchestrator.approval_grant import issue_approval_grant
from app.application.agent_orchestrator.run_lifecycle import requires_retry_reconciliation
from app.application.agent_orchestrator.run_models import AgentRun, utc_now_iso
from app.application.agent_orchestrator.task_dispatcher import notify_agent_task_dispatcher
from app.application.agent_orchestrator.task_execution_models import AgentTaskExecution
from app.application.agent_orchestrator.task_execution_repository import (
    get_task_execution_repository,
)
from app.application.agent_orchestrator.task_models import (
    AgentTask,
    attention_for_status,
    mod_id_of_run,
    tenant_id_of_run,
)
from app.application.agent_orchestrator.task_progress import fallback_task_progress_snapshot
from app.application.agent_orchestrator.unified_task import (
    run_owned_by as run_owned_by,
)
from app.application.agent_orchestrator.unified_task import (
    scoped_tasks as scoped_tasks,
)
from app.application.agent_orchestrator.unified_task import task_capabilities
from app.application.agent_orchestrator.unified_task import (
    task_scope_matches as task_scope_matches,
)
from app.domain.task_lifecycle.adapters import canonical_execution_state, canonicalize
from app.infrastructure.auth.agent_principal import AgentPrincipal
from app.infrastructure.xiaox.binding import (
    XiaoxBindingError,
    XiaoxBindingStore,
    canonical_digest,
    prepare_xiaox_resume,
)
from app.utils.json_safe import json_safe

logger = logging.getLogger(__name__)

PUBLIC_AGENT_ERROR = "Agent 执行失败，详细信息已记录"
PUBLIC_AGENT_SERVICE_ERROR = "Agent 服务暂时不可用，请稍后重试"
PUBLIC_APPROVAL_ERROR = "approval_grant 无效、过期或与当前步骤不匹配"
_XIAOX_CONTROL_MESSAGES = {
    "reconciliation_required": "原任务执行结果尚需核对，暂不能恢复或重试",
    "conversation_changed": "原会话已清空、删除或授权已变更，无法恢复；已保存的任务回执仍可核对。",
    "owner_changed": "任务身份或授权已变化，请确认当前账号与原任务的业务范围",
    "identity_override": "续跑不能修改原任务的运行范围，请从原任务继续操作",
    "run_inactive": "终态任务不能恢复；重新执行业务请提交新任务",
}
_INTERNAL_ERROR_KEYS = frozenset({"error", "exception", "stack_trace", "traceback"})
_XIAOX_PUBLIC_CONTROL_CODES = {
    "autonomy_level_denied": "autonomy_level_denied",
    "binding_conflict": "binding_conflict",
    "binding_missing": "binding_missing",
    "budget_exceeded": "budget_exceeded",
    "call_conflict": "call_conflict",
    "call_in_progress": "call_in_progress",
    "call_limit": "call_limit",
    "call_missing": "call_missing",
    "conversation_changed": "conversation_changed",
    "durable_storage_required": "durable_storage_required",
    "evidence_mismatch": "evidence_mismatch",
    "goal_changed": "goal_changed",
    "goal_mismatch": "goal_mismatch",
    "goal_required": "goal_required",
    "identity_override": "identity_override",
    "input_not_requested": "input_not_requested",
    "invalid_call": "invalid_call",
    "invalid_config": "invalid_config",
    "invalid_cost": "invalid_cost",
    "invalid_request": "invalid_request",
    "invalid_thread": "invalid_thread",
    "invalid_ttl": "invalid_ttl",
    "owner_changed": "owner_changed",
    "reconciliation_required": "reconciliation_required",
    "resume_context_missing": "resume_context_missing",
    "run_inactive": "run_inactive",
    "runtime_budget_exhausted": "runtime_budget_exhausted",
    "runtime_changed": "runtime_changed",
    "scope_conflict": "scope_conflict",
    "token_expired": "token_expired",
    "token_invalid": "token_invalid",
    "waiting_user": "waiting_user",
}
_TaskResult = TypeVar("_TaskResult", AgentRun, AgentTask)


def project_execution_failure(
    result: _TaskResult, execution: AgentTaskExecution | None
) -> _TaskResult:
    """Expose a stopped lease without rewriting business receipts or stored state."""
    if execution is None or result.status not in {"queued", "planning", "running", "retrying"}:
        return result
    state = canonical_execution_state(execution.state)
    if state not in {"failed", "unknown"}:
        return result
    code = "needs_verification" if state == "unknown" else execution.last_error_code
    uncertain = state == "unknown" or code == "needs_verification"
    status = (
        "unknown" if state == "unknown" else "blocked" if code == "needs_verification" else "failed"
    )
    metadata = dict(result.metadata)
    if uncertain or code == "retries_exhausted":
        metadata["non_retryable"] = True
    if uncertain:
        recovery = metadata.get("recovery")
        metadata["recovery"] = {
            **(recovery if isinstance(recovery, dict) else {}),
            "state": "manual_reconciliation_required",
            "error_code": code or "needs_verification",
        }
    updated_at = execution.finished_at or execution.updated_at or result.updated_at
    changes: dict[str, Any] = {
        "status": status,
        "metadata": metadata,
        "updated_at": updated_at,
    }
    if isinstance(result, AgentTask):
        progress = result.to_dict()["progress"]
        stage = fallback_task_progress_snapshot(
            status=status, attempt=result.attempt, updated_at=updated_at
        )["stage"]
        metadata["progress"] = {
            **progress,
            "status": status,
            "stage": "执行结果待人工核对" if uncertain else stage,
            "updated_at": updated_at,
        }
        changes["attention_state"] = attention_for_status(status)
    return replace(result, **changes)


def without_runtime_identity(raw: dict[str, Any]) -> dict[str, Any]:
    """Discard caller identity fields before resolving any server principal."""
    context = dict(raw)
    for key in (
        "workspace_root",
        "node_outputs",
        "active_skills",
        "tenant_id",
        "execution_autonomy_level",
        "user_id",
        "actor_id",
        "local_user_id",
        "authenticated_local_user_id",
        "_mod_authorization",
        "_actor_authorization",
        "_credential_authorization",
        "_tool_approval_scope",
        "_workbook_write_review",
        "_bulk_preview_scope",
        "_bulk_preview_scopes",
        "mutation_policy",
        "service_source",
        "template_base_dir",
        "route_module",
        "mod_id",
        "active_mod_id",
        "authenticated_username",
        "authenticated_display_name",
        "_dataset_access_context_trusted",
        "dataset_access_context",
    ):
        context.pop(key, None)
    return context


def authenticated_runtime_context(raw: dict[str, Any], principal: AgentPrincipal) -> dict[str, Any]:
    from app.infrastructure.workspace import workspace_root

    context = without_runtime_identity(raw)
    context["workspace_root"] = str(workspace_root())
    if context.get("source") == "admin_employee_workspace":
        if not principal.is_admin:
            from fastapi import HTTPException

            raise HTTPException(status_code=403, detail="员工管理工作空间仅限管理员")
        # This surface reports the actual host workspace, never a caller-supplied
        # display path masquerading as an isolated checkout or cloud machine.
        for key in ("worktree_path", "cwd", "workspace_path", "workspace_isolation"):
            context.pop(key, None)
        context["workspace_path"] = context["workspace_root"]
        context["workspace_isolation"] = "host_workspace"
    context.update(user_id=principal.user_id, actor_id=principal.user_id)
    if principal.tenant_id:
        context["tenant_id"] = principal.tenant_id
    if principal.mod_authorization:
        context["_mod_authorization"] = dict(principal.mod_authorization)
        context["mod_id"] = str(principal.mod_authorization["mod_id"])
    if principal.actor_authorization:
        context["_actor_authorization"] = dict(principal.actor_authorization)
    return context


def request_runtime_context(request: Any, raw: dict[str, Any] | None = None) -> dict[str, Any]:
    from app.infrastructure.auth.agent_principal import require_agent_principal

    return authenticated_runtime_context(
        dict(raw or {}), require_agent_principal(request, x_user_id=None)
    )


def success(data: Any, **extra: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {"success": True, "data": json_safe(data)}
    payload.update(extra)
    return payload


def redact_internal_errors(value: Any) -> Any:
    """Remove persisted exception details before crossing the public API boundary."""
    if isinstance(value, dict):
        return {
            key: (
                PUBLIC_AGENT_ERROR
                if str(key).lower() in _INTERNAL_ERROR_KEYS and child
                else redact_internal_errors(child)
            )
            for key, child in value.items()
            if key != "_credential_authorization"
        }
    if isinstance(value, list):
        return [redact_internal_errors(item) for item in value]
    if isinstance(value, tuple):
        return [redact_internal_errors(item) for item in value]
    return value


def public_run_dict(run: Any, *, read_run: Callable[[str], Any] | None = None) -> dict[str, Any]:
    # to_dict shares metadata with the stored run: redact only the recursive copy.
    data = cast("dict[str, Any]", redact_internal_errors(run.to_dict()))
    metadata = data.get("metadata") or {}
    if (
        metadata.get("runtime_type") == "xiaox"
        or (metadata.get("runtime_context") or {}).get("source") == "xiaox_runtime"
    ):
        from app.application.agent_runtime.gateway import public_runtime_result

        data = public_runtime_result(data)
    if isinstance(data.get("metadata"), dict):
        data["metadata"].pop("_tool_approval_grants", None)
        context = data["metadata"].get("runtime_context")
        if isinstance(context, dict):
            for key in ("_actor_authorization", "_mod_authorization", "_credential_authorization"):
                context.pop(key, None)
        if data["metadata"].get("child_results"):
            from app.application.agent_orchestrator.run_audit_scope import project_child_results
            from app.application.agent_orchestrator.run_repository import get_agent_run_repository

            data["metadata"]["child_results"] = redact_internal_errors(
                project_child_results(
                    run, read_run or (lambda run_id: get_agent_run_repository().get(run_id))
                )
            )
    return data


def public_event_dict(event: Any) -> dict[str, Any]:
    data = cast("dict[str, Any]", redact_internal_errors(event.to_dict()))
    if event.event_type.startswith("runtime."):
        from app.application.agent_runtime.gateway import public_runtime_result

        return cast("dict[str, Any]", public_runtime_result(data))
    return data


def internal_error_response(operation: str) -> JSONResponse:
    logger.exception("%s failed", operation)
    return JSONResponse(
        {"success": False, "message": PUBLIC_AGENT_SERVICE_ERROR},
        status_code=500,
    )


def run_response(
    run: Any, *, principal: AgentPrincipal, read_run: Callable[[str], Any] | None = None
) -> dict[str, Any]:
    if run_owned_by(run, principal):
        from app.application.agent_orchestrator.run_repository import get_agent_run_repository
        from app.infrastructure.xiaox.receipt_projection import (
            projection_allowed,
            refresh_xiaox_receipts,
        )

        parent = run if run.metadata.get("runtime_type") == "xiaox" else None
        context = run.metadata.get("runtime_context") or {}
        if (
            parent is None
            and context.get("source") == "xiaox_runtime"
            and context.get("parent_run_id")
        ):
            parent = get_agent_run_repository().get(str(context["parent_run_id"]))
        if parent is not None and run_owned_by(parent, principal):
            refreshed = refresh_xiaox_receipts(parent)
            if parent.run_id == run.run_id:
                run = refreshed
    execution = get_task_execution_repository().get(run.run_id)
    run = project_execution_failure(run, execution)
    approval = issue_approval_grant(run, principal_id=principal.user_id)
    if (
        approval is None
        and run_owned_by(run, principal)
        and run.status == "waiting_user"
        and run.metadata.get("runtime_type") == "xiaox"
        and projection_allowed(run)
    ):
        # The parent has no business steps. Reuse the verified child's existing
        # frozen-action grant; never mint a parent grant or recreate its action.
        store = XiaoxBindingStore()
        rows = store.receipt_snapshot(run.run_id)
        if not any(row.get("state") == "unknown" for row in rows):
            for row in rows:
                if not (row.get("receipt") or {}).get("pending_approval"):
                    continue
                child = store.repository.get(row["child_run_id"])
                if child is not None and run_owned_by(child, principal):
                    approval = issue_approval_grant(child, principal_id=principal.user_id)
                    if approval:
                        break
    extra: dict[str, Any] = {"capabilities": task_capabilities(run)}
    if approval:
        extra["approval"] = approval
    if execution is not None:
        extra["execution"] = execution.to_dict()
    return success(public_run_dict(run, read_run=read_run), **extra)


def run_reference_response(run: Any) -> dict[str, Any]:
    task_context = run.metadata.get("task_context")
    task_id = str(task_context.get("task_id") or "") if isinstance(task_context, dict) else ""
    return success({"run_id": str(run.run_id), "status": str(run.status), "task_id": task_id})


def owned_run(
    orchestrator: AgentOrchestrator,
    run_id: str,
    principal: AgentPrincipal,
) -> tuple[Any | None, JSONResponse | None]:
    run = orchestrator.get_run(run_id)
    if run is None:
        return None, JSONResponse(
            {"success": False, "message": "agent run 不存在"}, status_code=404
        )
    if not run_owned_by(run, principal):
        return None, JSONResponse(
            {"success": False, "message": "无权访问该 agent run"}, status_code=403
        )
    return run, None


def enqueue_run(run: Any, *, requested_by: str) -> None:
    get_task_execution_repository().enqueue(run, requested_by=requested_by)
    notify_agent_task_dispatcher()


def sync_execution_terminal_state(run: Any) -> None:
    state = {
        "paused": "paused",
        "blocked": "blocked",
        "completed": "completed",
        "failed": "failed",
        "cancelled": "cancelled",
    }.get(str(run.status or ""))
    if state:
        get_task_execution_repository().transition(run.run_id, state)


def _children(store: XiaoxBindingStore, run: Any) -> list[Any]:
    children = {}
    for call in (run.metadata.get("xiaox_runtime") or {}).get("calls", {}).values():
        child = store.repository.get(str(call.get("child_run_id") or ""))
        if child is None:
            task = store.repository.get_task(
                user_id=run.user_id, task_id=call["child_task_id"], tenant_id=tenant_id_of_run(run)
            )
            child = store.repository.get(task.active_run_id) if task else None
        if child is None:
            continue
        if (
            child.user_id != run.user_id
            or tenant_id_of_run(child) != tenant_id_of_run(run)
            or mod_id_of_run(child) != mod_id_of_run(run)
            or (child.metadata.get("runtime_context") or {}).get("parent_run_id") != run.run_id
        ):
            raise XiaoxBindingError("owner_changed", "原子任务归属已变化")
        children[child.run_id] = child
    return list(children.values())


def guard_xiaox_child_control(
    run: Any,
    *,
    action: str,
    principal: Any,
    orchestrator: Any,
    parent_control: tuple[str, int] | None = None,
) -> JSONResponse | None:
    context = run.metadata.get("runtime_context") or {}
    parent_id = str(context.get("parent_run_id") or "")
    if context.get("source") != "xiaox_runtime" or not parent_id:
        return None
    code = "xiaox_child_retry_forbidden" if action == "retry" else "xiaox_parent_control_required"
    message = (
        "请先核对原父任务；不能绕过父任务预算重新执行子任务"
        if action == "retry"
        else "请从原父任务恢复，原子任务授权或预算不能单独重建"
    )
    try:
        if action == "retry":
            raise XiaoxBindingError(code, message)
        store = XiaoxBindingStore(orchestrator._repo)
        binding = store.get(parent_id)
        parent, metadata = binding.run, binding.metadata
        store._validate_authority(parent, metadata)
        store._validate_control(parent)
        commands = store.repository.latest_task_control(parent_id)
        managed = (
            parent_control == (parent_id, metadata.get("generation"))
            and commands is not None
            and commands.action == "resume"
            and commands.requested_by == principal.user_id
        )
        held = any(
            call.get("child_run_id") == run.run_id and call.get("reservation_state") == "held"
            for call in metadata.get("calls", {}).values()
        )
        if (
            parent.user_id != run.user_id
            or tenant_id_of_run(parent) != tenant_id_of_run(run)
            or mod_id_of_run(parent) != mod_id_of_run(run)
            or parent.status not in {"queued", "planning", "running", "retrying", "waiting_user"}
            or (
                (metadata.get("revoked") or float(metadata.get("expires_at", 0)) <= time.time())
                and not managed
            )
            or not held
            or requires_retry_reconciliation(parent)
            or metadata.get("model_reconciliation_required")
        ):
            raise XiaoxBindingError(code, message)
    except XiaoxBindingError:
        logger.warning(
            "Xiaox child control denied: action=%s run_id=%s parent_run_id=%s",
            action,
            run.run_id,
            parent_id,
            exc_info=True,
        )
        return JSONResponse(
            {"success": False, "error_code": code, "parent_run_id": parent_id, "message": message},
            status_code=409,
        )
    return None


def control_xiaox_run(
    run: Any,
    *,
    action: str,
    principal: Any,
    orchestrator: Any,
    body: dict[str, Any] | None = None,
) -> JSONResponse:
    """Called only after the normal route's authenticated ownership check."""
    from app.application.agent_runtime.gateway import run_runtime_task
    from app.application.agent_runtime.goal_verification_task import (
        can_replay_normalized_review,
        restart_invalid_provenance_review,
        settled_output_limit,
    )
    from app.application.agent_runtime.verification_budget import JOB_KEY
    from app.domain.task_lifecycle.agent_runtime_results import model_unsettled
    from app.infrastructure.xiaox.receipt_projection import (
        missing_model_read_evidence,
        reconcile_model_receipts,
    )

    store = XiaoxBindingStore(orchestrator._repo)
    data = body or {}
    try:
        if action in {"pause", "cancel"}:
            # Existing durable control commands fence callbacks immediately;
            # revoke the grant before stopping any already-published child.
            method = orchestrator.pause_run if action == "pause" else orchestrator.cancel_run
            controlled = method(run.run_id, requested_by=principal.user_id)
            if controlled is not None:
                sync_execution_terminal_state(controlled)
            store.close(run.run_id, "paused" if action == "pause" else "cancelled")
            for child in _children(store, store.repository.get(run.run_id)):
                controlled_child = method(child.run_id, requested_by=principal.user_id)
                if controlled_child is not None:
                    sync_execution_terminal_state(controlled_child)
            if (controlled.metadata.get("xiaox_runtime") or {}).get("calls"):
                store.receipt_snapshot(run.run_id)
            return JSONResponse(run_response(store.repository.get(run.run_id), principal=principal))

        binding = store.get(run.run_id)
        context = binding.context
        if principal.actor_authorization != context.get("_actor_authorization") or (
            principal.mod_authorization or None
        ) != (context.get("_mod_authorization") or None):
            raise XiaoxBindingError("owner_changed", "恢复需要原任务的可信登录与业务范围")
        store._validate_authority(run, binding.metadata)
        if run.status in {"completed", "cancelled", "rejected"}:
            raise XiaoxBindingError("run_inactive", "终态任务不能恢复；重新执行业务请提交新任务")
        if run.status == "paused" and action == "resume" and model_unsettled(binding.metadata):
            original_generation = binding.metadata.get("generation")
            reconcile_model_receipts(store, binding.run)
            binding = store.get(run.run_id)
            run = binding.run
            if run.status != "paused" or binding.metadata.get("generation") != original_generation:
                raise XiaoxBindingError("binding_conflict", "对账期间原任务状态已变化")
            store._validate_authority(run, binding.metadata)
        missing = next(
            (
                key
                for key, call in (binding.metadata.get("model_requests") or {}).items()
                if call.get("state") in {"reserved", "unknown"}
                and call.get("gateway_receipt_state") == "receipt_missing"
            ),
            None,
        )
        analysis = (
            missing_model_read_evidence(run)
            if missing
            and action == "resume"
            and not ({"message", "attachment_upload_ids"} & data.keys())
            else None
        )
        if missing and analysis is None:
            return JSONResponse(
                {
                    "success": False,
                    "error_code": "model_receipt_missing",
                    "message": f"原模型请求 {missing} 的终态回执缺失，原任务及工具回执已保留。",
                },
                status_code=409,
            )
        if model_unsettled(binding.metadata) and any(
            call.get("state") in {"reserved", "unknown"}
            and call.get("gateway_receipt_state") == "settling"
            for call in (binding.metadata.get("model_requests") or {}).values()
        ):
            return JSONResponse(
                {
                    "success": False,
                    "error_code": "reconciliation_required",
                    "message": "模型网关仍在结算原请求，尚未返回终态回执。原任务已保留。",
                },
                status_code=409,
            )
        if requires_retry_reconciliation(run) or (
            model_unsettled(binding.metadata) and analysis is None
        ):
            raise XiaoxBindingError("reconciliation_required", "原任务结果尚需核对，不能续跑")
        rows = store.receipt_snapshot(run.run_id)
        if any(row.get("state") in {"unknown", "claimed"} for row in rows):
            raise XiaoxBindingError("reconciliation_required", "原调用结果尚未确定，不能重放")
        review_limit = (
            settled_output_limit(run, rows)
            if action == "retry" and not ({"message", "attachment_upload_ids"} & data.keys())
            else 0
        )
        replay_review = (
            action == "retry"
            and not ({"message", "attachment_upload_ids"} & data.keys())
            and can_replay_normalized_review(run, rows)
        )
        restart_review = (
            action == "retry"
            and not ({"message", "attachment_upload_ids"} & data.keys())
            and not replay_review
            and restart_invalid_provenance_review(run, rows)
        )
        review_job = run.metadata.get(JOB_KEY) or {}
        if (
            action == "retry"
            and review_job.get("state") == "blocked"
            and (
                review_job.get("error_code")
                in {
                    "goal_verification_output_incomplete",
                    "goal_verification_invalid_gap",
                }
                or review_job.get("output_limit_retry")
                or review_job.get("replay_contract_review")
            )
            and not (review_limit or replay_review or restart_review)
        ):
            from app.application.agent_runtime.verification_budget import verification_call_capacity

            exhausted = (
                review_job.get("error_code") == "goal_verification_invalid_gap"
                and verification_call_capacity(binding.metadata) <= 0
            )
            return JSONResponse(
                {
                    "success": False,
                    "error_code": "goal_verification_not_resumable",
                    "message": (
                        "原核验报告无效，本轮核验额度已用完。完整答复和原回执已保留。"
                        if exhausted
                        else "原核验未满足只续跑核验的条件，原任务与回执已保留。"
                    ),
                },
                status_code=409,
            )
        prompt = run.metadata.get("_xiaox_system_prompt")
        if not isinstance(prompt, str):
            raise XiaoxBindingError(
                "resume_context_missing", "原任务缺少服务端运行指令，请重新发起任务"
            )
        actions = run.metadata.get("runtime_allowed_actions")
        gate = None
        original_input = copy.deepcopy(run.metadata.get("_xiaox_input_data"))
        if run.metadata.get("runtime_gate_required"):
            from app.application.employee_runtime.agent import restore_xiaox_employee_gate

            restored_actions, gate = restore_xiaox_employee_gate(
                str(context.get("employee_id") or ""),
                context,
                input_data=original_input,
            )
            if sorted(restored_actions) != sorted(actions or []):
                raise XiaoxBindingError("owner_changed", "原员工能力目录已变化，请重新发起任务")
        raw_context = data.get("runtime_context") or {}
        if not isinstance(raw_context, dict) or set(raw_context) - {"turn_id"}:
            raise XiaoxBindingError("identity_override", "续跑不能修改原任务的运行范围")
        request_id = (
            data.get("request_id") or raw_context.get("turn_id") or f"control_{uuid.uuid4().hex}"
        )
        if not isinstance(request_id, str) or not request_id.strip() or len(request_id) > 160:
            raise XiaoxBindingError("invalid_request", "续跑请求标识无效")
        context["turn_id"] = request_id
        message = data.get("message")
        if message is not None and (
            not isinstance(message, str) or not message.strip() or len(message) > 16000
        ):
            raise XiaoxBindingError("invalid_request", "补充信息无效")
        turn_input = original_input
        if "attachment_upload_ids" in data:
            if not binding.metadata.get("waiting_input") or not message:
                raise XiaoxBindingError("input_not_requested", "只有原任务等待补充时可以提交新附件")
            upload_ids = data["attachment_upload_ids"]
            if (
                not isinstance(upload_ids, list)
                or not 1 <= len(upload_ids) <= 4
                or any(
                    not isinstance(item, str) or not item or len(item) > 80 for item in upload_ids
                )
                or len(set(upload_ids)) != len(upload_ids)
            ):
                raise XiaoxBindingError("invalid_request", "附件引用格式无效")
            # References are untrusted turn data. The compiler must resolve
            # current ownership, expiry and bytes again before any model request.
            turn_input = {**(original_input or {}), "attachment_upload_ids": upload_ids}
        request_key = canonical_digest({"turn_id": request_id, "owner": run.user_id})
        duplicate = request_key in (run.metadata.get("runtime_requests") or {})
        prepare = None
        command = None
        if not duplicate:
            if (
                binding.metadata.get("coordinator_active")
                and not binding.metadata.get("revoked")
                and float(binding.metadata.get("expires_at", 0)) > time.time()
            ):
                raise XiaoxBindingError("binding_conflict", "原任务仍有活动执行者")
            command = store.repository.request_task_control(
                run.run_id, "resume", requested_by=principal.user_id
            )
            generation = binding.metadata.get("generation")
            if not isinstance(generation, int) or isinstance(generation, bool):
                raise XiaoxBindingError("binding_missing", "原运行授权版本无效")

            def resume(parent, metadata):
                if metadata.get("generation") != generation or parent.status in {
                    "completed",
                    "cancelled",
                    "rejected",
                }:
                    raise XiaoxBindingError("binding_conflict", "原任务状态已变化")
                if replay_review:
                    if not can_replay_normalized_review(parent, rows):
                        raise XiaoxBindingError("evidence_mismatch", "原核验检查点已变化")
                    parent.metadata[JOB_KEY].update(
                        state="pending", next_attempt_at=0, replay_contract_review=True
                    )
                    parent.add_event(
                        "runtime.goal.verification.requeued", "仅重新校验已保存的核验响应"
                    )
                if restart_review:
                    if not restart_invalid_provenance_review(parent, rows):
                        raise XiaoxBindingError("evidence_mismatch", "原核验检查点已变化")
                    job = parent.metadata[JOB_KEY]
                    job["provenance_review_restart"] = {
                        "report": copy.deepcopy(parent.metadata["runtime_goal_verification"]),
                        "progress": job.pop("progress"),
                        "review_repair": job.pop("review_repair", None),
                        "prior_requests": list(metadata.get("model_requests") or {}),
                    }
                    job.update(state="pending", next_attempt_at=0)
                    parent.add_event(
                        "runtime.goal.verification.requeued", "沿用原候选和回执重新独立核验"
                    )
                if review_limit:
                    if settled_output_limit(parent, rows) != review_limit:
                        raise XiaoxBindingError("evidence_mismatch", "原核验检查点已变化")
                    job = parent.metadata[JOB_KEY]
                    job["output_limit_retry"] = {
                        "previous_limit": review_limit,
                        "original_progress": job.pop("progress"),
                    }
                    job.update(state="pending", next_attempt_at=0)
                    parent.add_event(
                        "runtime.goal.verification.requeued", "仅续跑原候选答案的独立核验"
                    )
                if analysis:
                    if missing_model_read_evidence(parent) != analysis:
                        raise XiaoxBindingError("evidence_mismatch", "原回执已变化，不能恢复")
                    model_key, reads = analysis
                    # Keep the original request, its budget reservation and attempt number.
                    # Only the already-audited missing terminal releases the execution gate.
                    metadata["model_requests"][model_key]["state"] = "receipt_missing"
                    metadata["model_reconciliation_required"] = False
                    metadata["receipt_only_analysis"] = {
                        "reads": reads,
                        "previous_thread_id": metadata.pop("thread_id", None),
                    }
                    parent.add_event(
                        "runtime.model.receipt_only_resume",
                        "仅沿用已核验的读取回执恢复分析",
                        {"model_request_id": model_key, "read_call_ids": list(reads)},
                    )
                previous_status = parent.status
                prepare_xiaox_resume(
                    parent, requested_by=principal.user_id, command_id=command.command_id
                )
                if canonicalize("agent", previous_status) == "running":
                    # Record intent only: enqueue_resume must verify the yielded
                    # execution and persist its wait before requeueing this run.
                    parent.status = previous_status

            children = [child for child in _children(store, run) if child.status == "paused"]
            if not children:
                prepare = resume
            else:
                # The parent command is the authority to resume its still-reserved
                # paused child through the original frozen-plan transaction.
                from app.fastapi_routes.domains.agent.agent_routes import _control_agent_run

                try:
                    store.update(
                        run.run_id,
                        resume,
                        retry_failed=action == "retry" and run.status == "failed",
                    )
                except (XiaoxBindingError, ValueError):
                    store.repository.mark_task_control(
                        command.command_id, "rejected", applied_at=utc_now_iso()
                    )
                    raise
                for child in children:
                    response = _control_agent_run(
                        child.run_id,
                        action="resume",
                        principal=principal,
                        parent_control=(run.run_id, generation),
                    )
                    if isinstance(response, JSONResponse) and response.status_code >= 400:
                        store.repository.mark_task_control(
                            command.command_id, "rejected", applied_at=utc_now_iso()
                        )
                        store.update(
                            run.run_id, lambda parent, metadata: setattr(parent, "status", "paused")
                        )
                        return response
        result = run_runtime_task(
            run_id=run.run_id,
            task=message or run.message,
            system_prompt=prompt,
            runtime_context=context,
            input_data=turn_input,
            allowed_actions=actions,
            gate=gate,
            completion_mode=run.metadata.get("runtime_completion_mode", "business"),
            start_queued=True,
            answer_to_waiting_input=bool(message and binding.metadata.get("waiting_input")),
            _prepare_queued_resume=prepare,
        )
        if command is not None:
            store.repository.mark_task_control(
                command.command_id,
                "applied"
                if result.get("execution_state") in {"queued", "running", "waiting_user"}
                else "rejected",
                applied_at=utc_now_iso(),
            )
        response = run_response(store.repository.get(run.run_id), principal=principal)
        response["runtime_result"] = result
        code = (
            202
            if result.get("execution_state") in {"queued", "running", "waiting_user"}
            else 200
            if result.get("ok")
            else 409
        )
        return JSONResponse(response, status_code=code)
    except (XiaoxBindingError, ValueError) as exc:
        logger.warning(
            "Xiaox run control denied: action=%s run_id=%s", action, run.run_id, exc_info=True
        )
        # Exception attributes can contain internal details; only static public codes cross HTTP.
        raw_error_code = getattr(exc, "code", None)
        error_code = _XIAOX_PUBLIC_CONTROL_CODES.get(
            raw_error_code if isinstance(raw_error_code, str) else "", "runtime_control_denied"
        )
        return JSONResponse(
            {
                "success": False,
                "error_code": error_code,
                "message": _XIAOX_CONTROL_MESSAGES.get(
                    error_code, "任务操作未完成，请刷新原任务并核对状态、授权和执行结果"
                ),
            },
            status_code=409,
        )


__all__ = [
    "PUBLIC_APPROVAL_ERROR",
    "control_xiaox_run",
    "guard_xiaox_child_control",
    "enqueue_run",
    "internal_error_response",
    "owned_run",
    "project_execution_failure",
    "public_event_dict",
    "public_run_dict",
    "run_reference_response",
    "run_response",
    "success",
    "sync_execution_terminal_state",
]

"""Adapters for super-employee invocation and paired desktop relay tasks."""

from __future__ import annotations

import copy
from typing import Any

from app.application.group_chat.constants import _SUPER_EMPLOYEE_RELAY_KINDS
from app.application.group_chat.protocols import (
    CreateRelayTask,
    EmployeeProviders,
    MobileRelay,
    SuperEmployee,
)
from app.utils.operational_errors import RECOVERABLE_ERRORS


def submit_super_employee_assignment(
    employee_id: str, task: str, input_data: dict[str, Any], context: dict[str, Any]
) -> dict[str, Any] | None:
    """Adapt a host-known employee to its original SQL external-tool child."""
    from app.application.agent_orchestrator.approval_grant import authorization_scope_hash
    from app.application.agent_orchestrator.run_repository import get_agent_run_repository
    from app.application.agent_orchestrator.task_context import task_context_of
    from app.application.super_employee.canonical import external_service, submit
    from app.application.super_employee.profiles import (
        CLAUDE_PROFILE,
        CODEX_PROFILE,
        CURSOR_PROFILE,
        TRAE_PROFILE,
    )
    from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest

    profile = next(
        (
            item
            for item in (CODEX_PROFILE, CLAUDE_PROFILE, CURSOR_PROFILE, TRAE_PROFILE)
            if item.employee_id == employee_id
        ),
        None,
    )
    if profile is None:
        return None
    parent = get_agent_run_repository().get(str(context.get("run_id") or ""))
    step = (
        next((row for row in parent.steps if row.step_id == context.get("step_id")), None)
        if parent
        else None
    )
    call = (
        next(
            (row for row in reversed(parent.tool_calls) if step and row.step_id == step.step_id),
            None,
        )
        if parent
        else None
    )
    if (
        parent is None
        or step is None
        or call is None
        or parent.status != "running"
        or step.status != "running"
        or call.status != "running"
        or call.call_id != context.get("call_id")
        or (call.step_id, call.node_id, call.tool_id, call.action, call.params)
        != (step.step_id, step.node_id, step.tool_id, step.action, step.params)
        or step.node_id != context.get("node_id")
        or (step.tool_id, step.action) != ("employee", "execute")
        or step.params.get("employee_id") != employee_id
        or step.params.get("task") != task
        or (step.params.get("input") or {}) != input_data
        or str(parent.user_id) != str(context.get("user_id"))
        or authorization_scope_hash(parent.metadata.get("runtime_context") or {})
        != authorization_scope_hash(context)
        # An approval scope may survive same-user session renewal. A running
        # parent's call still belongs to its exact frozen authorization seal.
        or any(
            (parent.metadata.get("runtime_context") or {}).get(key) != context.get(key)
            for key in ("_actor_authorization", "_mod_authorization", "_credential_authorization")
        )
    ):
        return {
            "success": False,
            "error_code": "employee_parent_required",
            "message": "超级员工派工缺少原持久父任务",
        }
    identity = task_context_of(parent)
    trusted = dict(context)
    trusted.pop("_tool_approval_scope", None)
    trusted.update(
        parent_run_id=parent.run_id,
        parent_task_id=identity["task_id"],
        root_run_id=identity["root_run_id"],
        employee_id=employee_id,
        request_id=canonical_digest([parent.run_id, step.node_id, employee_id]),
        mode="task",
        source="mobile_ai_group" if input_data.get("group_id") else "employee_runtime",
    )
    trusted.update(
        {
            key: copy.deepcopy(input_data[key])
            for key in (
                "group_id",
                "group_name",
                "work_order_id",
                "original_task",
                "assigned_task",
                "assignment_focus",
                "branch",
                "branch_context",
            )
            if key in input_data
        }
    )
    result = submit(
        external_service(profile.tool_name),
        user_id=int(parent.user_id),
        message=task,
        context=trusted,
    )
    state = str(result.get("execution_state") or "blocked")
    completed = state == "completed" and result.get("success") is True
    admitted = state in {"waiting_approval", "queued", "running"}
    data = {
        **result,
        "employee_id": employee_id,
        "status": "waiting_user" if state == "waiting_approval" else state,
        "validation_scope": "canonical_agent_run",
        "business_success": False,
        "success": completed or admitted,
    }
    return {
        "success": completed or admitted,
        "employee_id": employee_id,
        "data": data,
        "execution_state": state,
        "retryable": False,
        "message": "超级员工原任务已登记；业务结果以独立验收为准",
    }


class EmployeeTransport:
    def __init__(
        self,
        providers: EmployeeProviders,
        create_relay: CreateRelayTask,
        runtime_context: dict[str, Any] | None = None,
    ) -> None:
        self.providers = providers
        self.create_relay = create_relay
        self.runtime_context = dict(runtime_context or {})

    def invoke_super_employee_task(
        self, *, employee_id: str, task: str, input_data: dict[str, Any], user_id: int
    ) -> dict[str, Any]:
        from app.application.group_chat.employee_registry import _group_runtime_context

        runtime = _group_runtime_context(
            self.runtime_context, {"employee_id": employee_id, "task": task, "input": input_data}
        )
        service = self.providers.super_employee(employee_id)
        branch_context = str(input_data.get("branch_context") or input_data.get("branch") or "")
        result = service.invoke(
            user_id=int(user_id),
            message=task,
            context={
                **runtime,
                "mode": "task",
                "source": "mobile_ai_group",
                "group_id": input_data.get("group_id"),
                "group_name": input_data.get("group_name"),
                "work_order_id": input_data.get("work_order_id"),
                "original_task": input_data.get("original_task") or task,
                "assigned_task": input_data.get("assigned_task") or task,
                "assignment_focus": input_data.get("assignment_focus") or "",
                **({"branch": branch_context} if branch_context else {}),
            },
        )
        raw_dispatch = result.get("dispatch")
        dispatch = raw_dispatch if isinstance(raw_dispatch, dict) else {}
        raw_assistant = result.get("assistant_message")
        assistant = raw_assistant if isinstance(raw_assistant, dict) else {}
        status = str(dispatch.get("status") or assistant.get("status") or "queued").strip()
        accepted = dispatch.get("accepted") is True or status in {
            "queued",
            "accepted",
            "assigned",
            "running",
            "completed",
            "done",
        }
        uncertain = (
            dispatch.get("reconciliation_required") is True
            or dispatch.get("outcome") == "unknown"
            or status in {"dispatch_unknown", "dispatching", "dispatch_pending", "unknown"}
        )
        if uncertain:
            accepted, status = False, "unknown"
        summary = str(assistant.get("body") or "").strip()
        if not summary:
            summary = "已进入超级员工执行队列。"
        return {
            "success": accepted,
            "status": status or ("queued" if accepted else "failed"),
            "summary": summary,
            "risk": "执行已交给对应超级员工；完成状态以该超级员工会话和派工回执为准。"
            if accepted
            else str(dispatch.get("reason") or "超级员工执行入口未接受任务"),
            "dispatch_request_id": str(dispatch.get("request_id") or ""),
            "task_id": str(dispatch.get("task_id") or ""),
            "dispatcher": str(dispatch.get("dispatcher") or ""),
            "run_id": str(result.get("run_id") or result.get("agent_run_id") or ""),
            "agent_run_id": str(result.get("agent_run_id") or ""),
            "agent_task_id": str(result.get("task_id") or ""),
            "approval": result.get("approval"),
            "state_dimensions": copy.deepcopy(result.get("state_dimensions") or {}),
            "branch_context": branch_context,
            "reconciliation_required": uncertain,
        }

    def create_super_employee_relay_task(
        self, *, employee_id: str, task: str, input_data: dict[str, Any], user_id: int
    ) -> dict[str, Any] | None:
        kind = _SUPER_EMPLOYEE_RELAY_KINDS.get(employee_id)
        if not kind:
            return None
        try:
            relay = self.providers.relay()
            desktop = EmployeeTransport.latest_relay_desktop(
                relay.list_desktops(user_id=int(user_id))
            )
            relay_id = str((desktop or {}).get("relay_id") or "").strip()
            if not relay_id:
                return None
        except RECOVERABLE_ERRORS:
            return None
        unknown = {
            "success": False,
            "status": "unknown",
            "execution_state": "unknown",
            "reconciliation_required": True,
            "summary": "桌面派工结果待核对，未重新派工。",
            "risk": "原派工可能已被接纳，禁止跨执行端重复提交。",
            "dispatcher": "mobile_relay",
            "relay_id": relay_id,
        }
        try:
            relay_task = relay.create_task(
                user_id=int(user_id),
                relay_id=relay_id,
                kind=kind,
                payload=dict(input_data.get("_relay_payload") or {}),
                runtime_context=dict(input_data.get("_runtime_context") or {}),
            )
        except RECOVERABLE_ERRORS:
            return unknown
        if not isinstance(relay_task, dict):
            return unknown
        relay_task_id = str(relay_task.get("task_id") or "").strip()
        if not relay_task_id:
            return unknown
        return {
            "success": True,
            "status": str(relay_task.get("status") or "queued"),
            "summary": f"已接单，正在电脑执行端处理。任务号：{relay_task_id[:8]}。",
            "risk": "暂无阻塞；执行完成后会自动回到群里汇报。",
            "dispatch_request_id": relay_task_id,
            "task_id": relay_task_id,
            "dispatcher": "mobile_relay",
            "relay_id": relay_id,
            "branch_context": str(
                input_data.get("branch_context") or input_data.get("branch") or ""
            ),
        }

    @staticmethod
    def latest_relay_desktop(desktops: list[dict[str, Any]]) -> dict[str, Any] | None:
        candidates = [
            item
            for item in desktops
            if isinstance(item, dict)
            and str(item.get("relay_id") or "").strip()
            and (str(item.get("status") or "").strip().lower() == "paired")
        ]
        if not candidates:
            return None

        def sort_key(item: dict[str, Any]) -> str:
            return (
                str(item.get("last_seen_at") or "").strip()
                or str(item.get("updated_at") or "").strip()
                or str(item.get("paired_at") or "").strip()
                or str(item.get("created_at") or "").strip()
            )

        return max(candidates, key=sort_key)

    @staticmethod
    def mobile_relay_service() -> MobileRelay:
        from app.domain.shared_services.mobile_relay_service import MobileRelayService

        return MobileRelayService()

    @staticmethod
    def super_employee_service(employee_id: str) -> SuperEmployee:
        from app.application.claude_super_employee_service import ClaudeSuperEmployeeService
        from app.application.codex_super_employee_service import CodexSuperEmployeeService
        from app.application.cursor_super_employee_service import CursorSuperEmployeeService
        from app.application.trae_super_employee_service import TraeSuperEmployeeService

        if employee_id == "codex-super-employee":
            return CodexSuperEmployeeService()
        if employee_id == "cursor-super-employee":
            return CursorSuperEmployeeService()
        if employee_id == "trae-super-employee":
            return TraeSuperEmployeeService()
        return ClaudeSuperEmployeeService()

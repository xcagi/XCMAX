"""Employee result validation, execution evidence and fallback assignment."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from inspect import isawaitable
from typing import Any

from app.application.group_chat.constants import _SUPER_EMPLOYEE_IDS, EmployeeExecutorFn
from app.application.group_chat.evidence import ExecutionResultPolicy
from app.application.group_chat.protocols import InvokeSuperTask
from app.domain.task_lifecycle.results import execution_result_outcome_unknown
from app.utils.operational_errors import RECOVERABLE_ERRORS


class EmployeeExecution:
    def __init__(
        self,
        *,
        execute: EmployeeExecutorFn,
        has_custom_executor: Callable[[], bool],
        invoke_super: InvokeSuperTask,
    ) -> None:
        self.execute = execute
        self.has_custom_executor = has_custom_executor
        self.invoke_super = invoke_super

    async def execute_employee_work(
        self,
        *,
        group: dict[str, Any],
        member: dict[str, Any],
        task: str,
        assigned_task: str,
        assignment_focus: str,
        work_order_id: str,
        user_id: int,
        sender_name: str,
        branch_context: str = "",
    ) -> dict[str, Any]:
        employee_id = str(member.get("employee_id") or "").strip()
        employee_name = str(member.get("name") or employee_id).strip()
        input_data = {
            "source": "ai_group_chat",
            "client_surface": "ai_group",
            "invoke_mode": "group_dispatch",
            "trigger": "ai_group_dispatch",
            "allow_medium_risk": True,
            "group_id": str(group.get("id") or ""),
            "group_name": str(group.get("name") or ""),
            "work_order_id": work_order_id,
            "employee_id": employee_id,
            "employee_name": employee_name,
            "original_task": task,
            "assigned_task": assigned_task,
            "assignment_focus": assignment_focus,
            "sender_name": sender_name,
        }
        if isinstance(member.get("dispatch_contract"), dict):
            input_data["dispatch_contract"] = member["dispatch_contract"]
            input_data["dispatch_selection"] = member.get("dispatch_selection") or {}
        if branch_context:
            input_data["branch"] = branch_context
            input_data["branch_context"] = branch_context
        try:
            if employee_id in _SUPER_EMPLOYEE_IDS and (not self.has_custom_executor()):
                raw = await asyncio.to_thread(
                    self.invoke_super,
                    employee_id=employee_id,
                    task=assigned_task,
                    input_data=input_data,
                    user_id=int(user_id),
                )
            else:
                executor_result = self.execute(employee_id, assigned_task, input_data, int(user_id))
                raw = await executor_result if isawaitable(executor_result) else executor_result
            result = (
                raw
                if isinstance(raw, dict)
                else {"success": False, "status": "failed", "message": str(raw)}
            )
            success = bool(result.get("success"))
            summary = ExecutionResultPolicy.execution_summary(result)
            result_status = str(result.get("status") or "").strip().lower()
            missing_evidence = (
                success
                and (not self.has_custom_executor())
                and (result_status in {"completed", "done"})
                and ExecutionResultPolicy.completed_report_lacks_required_evidence(
                    assigned_task or task, summary, result
                )
            )
            if success and ExecutionResultPolicy.summary_indicates_unfinished(summary):
                success = False
            if missing_evidence:
                success = False
            # A model's refusal text cannot prove that the original task did
            # not run. Cross-employee replacement requires durable handoff
            # authorization and reconciliation, not a second group invocation.
            uncertain = execution_result_outcome_unknown(result, include_execution=True)
            if uncertain:
                success = False
            status = str(result.get("status") or "").strip().lower()
            if uncertain:
                status = "unknown"
            elif not status or (status in {"completed", "done"} and (not success)):
                status = (
                    "done"
                    if success
                    else "failed"
                    if ExecutionResultPolicy.summary_indicates_failed(summary)
                    else "blocked"
                )
            report = {
                "work_order_id": work_order_id,
                "employee_id": employee_id,
                "employee_name": employee_name,
                "task": assigned_task,
                "original_task": task,
                "assignment_focus": assignment_focus,
                "branch_context": branch_context,
                "status": status,
                "success": success,
                "summary": summary,
                "risk": "回报缺少改动文件、命令、测试、构建或安装证据，不能自动验收。"
                if missing_evidence
                else ExecutionResultPolicy.execution_risk(result, success),
                "raw": ExecutionResultPolicy.compact_result(result),
            }
            if uncertain:
                report["reconciliation_required"] = True
                report["risk"] = "原执行效果待核对，不允许直接改派或重放。"
            return report
        except RECOVERABLE_ERRORS as exc:
            return {
                "work_order_id": work_order_id,
                "employee_id": employee_id,
                "employee_name": employee_name,
                "task": assigned_task,
                "original_task": task,
                "assignment_focus": assignment_focus,
                "branch_context": branch_context,
                "status": "unknown",
                "success": False,
                "summary": str(exc)[:500],
                "reconciliation_required": True,
                "risk": "执行入口回执中断，须先核对原任务和回收执行权，再决定是否恢复。",
                "raw": {"error": str(exc)[:500], "outcome_unknown": True},
            }

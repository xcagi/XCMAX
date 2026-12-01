"""Create assignments and persist execution reports for a work order."""

from __future__ import annotations

import asyncio
import uuid
from copy import deepcopy
from typing import Any

from app.application.group_chat.dispatch_targeting import DispatchTargeting
from app.application.group_chat.message_formatting import ChatFormatting
from app.application.group_chat.protocols import MessageFactory, MessageStore
from app.utils.operational_errors import RECOVERABLE_ERRORS

GROUP_CONTRACT_PROTOCOL = "group.work_order.contract.v1"


class WorkDispatch:
    def __init__(
        self,
        messages: MessageStore,
        make_row: MessageFactory,
        *,
        runtime_context: dict[str, Any] | None = None,
    ) -> None:
        self.messages = messages
        self.make_row = make_row
        self.runtime_context = dict(runtime_context or {})

    async def dispatch_work(
        self,
        *,
        group: dict[str, Any],
        members: list[dict[str, Any]],
        task: str,
        user_id: int,
        sender_name: str,
        branch_context: str = "",
        persist: bool = False,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        group_id = str(group.get("id") or "")
        assignments = DispatchTargeting.build_dispatch_assignments(task, members)
        from app.application.group_chat.employee_registry import _GROUP_TURN
        from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest

        turn = _GROUP_TURN.get() or {}
        original = next(
            (
                row
                for row in self.messages.read()
                if turn.get("id")
                and row.get("kind") == "work_order"
                and str(row.get("user_id")) == str(user_id)
                and row.get("group_id") == group_id
                and (row.get("payload") or {}).get("group_message_id") == turn["id"]
            ),
            None,
        )
        work_order_id = (
            str(original["work_order_id"])
            if original
            else canonical_digest(
                [GROUP_CONTRACT_PROTOCOL, str(user_id), group_id, str(turn["id"])]
            )[:32]
            if turn.get("id")
            else uuid.uuid4().hex
        )
        target_names = [str(a.get("name") or a.get("employee_id") or "") for a in assignments]
        work_order_row = self.make_row(
            user_id=user_id,
            group_id=group_id,
            role="ai",
            sender_id="ai-group-dispatcher",
            sender_name="工作流调度",
            sender_avatar="",
            body=ChatFormatting.format_work_order_message(
                task, target_names, assignments=assignments, branch_context=branch_context
            ),
            kind="work_order",
            status="assigned" if assignments else "blocked",
            work_order_id=work_order_id,
            payload={
                "protocol": GROUP_CONTRACT_PROTOCOL,
                "group_message_id": str(turn.get("id") or ""),
                "task_id": "group_work_" + work_order_id,
                "task": task,
                "branch_context": branch_context,
                "target_employee_ids": [str(a.get("employee_id") or "") for a in assignments],
                "assignments": [
                    {
                        "employee_id": str(a.get("employee_id") or ""),
                        "employee_name": str(a.get("name") or a.get("employee_id") or ""),
                        "focus": str(a.get("assignment_focus") or ""),
                        "task": str(a.get("assigned_task") or task),
                    }
                    for a in assignments
                ],
            },
        )
        if original is not None:
            if original.get("payload") != work_order_row["payload"]:
                return [], self._blocked_reports(
                    original, "group_work_order_changed", "原工单已绑定其他分工；须修订原任务"
                )
            work_order_row = original
        messages: list[dict[str, Any]] = [work_order_row]
        if persist and original is None:
            self.messages.append([work_order_row])
        if not assignments:
            return (
                messages,
                [
                    {
                        "work_order_id": work_order_id,
                        "status": "blocked",
                        "task": task,
                        "branch_context": branch_context,
                        "target_employee_ids": [],
                    }
                ],
            )
        work_orders = await self._submit_contract_plan(work_order_row, sender_name=sender_name)
        for member, report in zip(assignments, work_orders, strict=True):
            row = self.make_row(
                user_id=user_id,
                group_id=group_id,
                role="ai",
                sender_id=str(member.get("employee_id") or ""),
                sender_name=str(member.get("name") or member.get("employee_id") or ""),
                sender_avatar=str(member.get("avatar") or ""),
                body=ChatFormatting.format_work_report_message(member, report),
                kind="work_report",
                status=str(report.get("status") or ""),
                work_order_id=work_order_id,
                payload=report,
            )
            prior = self.messages.read() if persist else []
            duplicate = next(
                (
                    item
                    for item in prior
                    if item.get("kind") == "work_report"
                    and item.get("work_order_id") == work_order_id
                    and item.get("sender_id") == row["sender_id"]
                    and item.get("payload") == report
                ),
                None,
            )
            messages.append(duplicate or row)
            if persist and duplicate is None:
                self.messages.append([row])
        return (messages, work_orders)

    @staticmethod
    def _report(order: dict, assignment: dict, **result: Any) -> dict[str, Any]:
        payload = order["payload"]
        return {
            "protocol": GROUP_CONTRACT_PROTOCOL,
            "work_order_id": order["work_order_id"],
            "employee_id": assignment["employee_id"],
            "employee_name": assignment["employee_name"],
            "task": assignment["task"],
            "original_task": payload["task"],
            "assignment_focus": assignment["focus"],
            "branch_context": payload["branch_context"],
            **result,
        }

    @classmethod
    def _blocked_reports(cls, order: dict, code: str, message: str) -> list[dict[str, Any]]:
        return [
            cls._report(
                order,
                assignment,
                success=False,
                business_success=False,
                status="blocked",
                summary=message,
                risk=message,
                raw={"error_code": code},
            )
            for assignment in order["payload"]["assignments"]
        ]

    async def _submit_contract_plan(self, order: dict, *, sender_name: str) -> list[dict[str, Any]]:
        """Submit one existing PlanGraph; individual employees never execute here."""
        from app.application.agent_orchestrator import AgentOrchestrator
        from app.application.agent_orchestrator.run_repository import get_agent_run_repository
        from app.application.agent_orchestrator.run_sql_repository import (
            SQLAlchemyAgentRunRepository,
        )
        from app.application.agent_orchestrator.task_dispatcher import notify_agent_task_dispatcher
        from app.application.agent_orchestrator.task_execution_repository import (
            get_task_execution_repository,
        )
        from app.application.employee_runtime.orchestrator import EmployeeOrchestrator
        from app.application.group_chat.employee_registry import _group_runtime_context
        from app.domain.employee.collaboration_graph import CollaborationGraph
        from app.infrastructure.auth.agent_mod_scope import AgentModAuthorizationError, _bound_actor

        payload = order["payload"]
        try:
            context = _group_runtime_context(self.runtime_context, payload)
            actor = _bound_actor(context)
            if (
                str(actor.id) != str(order["user_id"])
                or context.get("group_id") != order["group_id"]
                or not payload["group_message_id"]
                or context.get("group_message_id") != payload["group_message_id"]
            ):
                raise AgentModAuthorizationError("group work order identity changed")
        except AgentModAuthorizationError:
            return self._blocked_reports(
                order, "tool_identity_required", "工单缺少原群消息的可信登录身份"
            )
        if not context.get("tenant_id"):
            return self._blocked_reports(
                order, "contract_scope_required", "工单缺少原任务的租户范围"
            )
        repository = get_agent_run_repository()
        if not isinstance(repository, SQLAlchemyAgentRunRepository):
            return self._blocked_reports(
                order, "durable_storage_required", "工单执行需要原 SQL 任务账本"
            )
        context.pop("_tool_approval_scope", None)
        context.update(
            task_id=payload["task_id"],
            source="group_chat",
            _employee_assignment_plan=True,
            employee_collaboration_skip=True,
        )
        original = repository.get_task(
            user_id=str(actor.id), task_id=payload["task_id"], tenant_id=str(context["tenant_id"])
        )
        if original is not None:
            return self._read_contract_reports(order)
        proposals = [
            {
                "task_id": f"work_{index}",
                "employee_id": assignment["employee_id"],
                "objective": assignment["task"],
                "input": {
                    "group_id": order["group_id"],
                    "work_order_id": order["work_order_id"],
                    "original_task": payload["task"],
                    "assigned_task": assignment["task"],
                    "assignment_focus": assignment["focus"],
                    "sender_name": sender_name,
                    **(
                        {
                            "branch": payload["branch_context"],
                            "branch_context": payload["branch_context"],
                        }
                        if payload["branch_context"]
                        else {}
                    ),
                },
            }
            for index, assignment in enumerate(payload["assignments"])
        ]
        plan = EmployeeOrchestrator(CollaborationGraph()).build_plan(
            "xcagi-assistant", payload["task"], assignments=proposals, runtime_context=context
        )
        if plan is None:
            raise ValueError("群工单缺少有效的任务合同")
        plan.plan_id = "group-work-" + order["work_order_id"]
        plan.metadata["group_work_order"] = self._binding(order)
        await asyncio.to_thread(
            AgentOrchestrator(repository=repository).start_run_from_plan,
            user_id=str(actor.id),
            message=payload["task"],
            plan=plan,
            runtime_context=context,
            auto_execute=False,
            execution_queue=get_task_execution_repository(),
        )
        notify_agent_task_dispatcher()
        return self._read_contract_reports(order)

    @staticmethod
    def _binding(order: dict) -> dict[str, Any]:
        return {
            "group_id": order["group_id"],
            "work_order_id": order["work_order_id"],
            **deepcopy(order["payload"]),
        }

    def _read_contract_reports(self, order: dict) -> list[dict[str, Any]]:
        """Read original SQL and independent evidence; group text cannot prove success."""
        from app.application.agent_orchestrator.business_action_ledger import canonical_hash
        from app.application.agent_orchestrator.result_verification import (
            latest_step_call,
            pending_execution_receipt,
            verify_step_result,
        )
        from app.application.agent_orchestrator.run_repository import get_agent_run_repository
        from app.application.agent_orchestrator.run_sql_repository import (
            SQLAlchemyAgentRunRepository,
        )
        from app.application.agent_orchestrator.task_background import task_execution_context
        from app.application.agent_orchestrator.tool_permission import actor_tool_denial
        from app.application.agent_orchestrator.verification_recovery import _read_context
        from app.application.employee_runtime.orchestrator import _project_collaboration_result
        from app.application.workflow.workflow_types import plan_from_dict
        from app.domain.task_lifecycle.results import execution_result_pending_state
        from app.infrastructure.auth.agent_mod_scope import AgentModAuthorizationError, _bound_actor

        unavailable = self._blocked_reports(
            order, "group_receipt_unavailable", "原工单执行回执尚未通过核验"
        )
        try:
            actor = _bound_actor(self.runtime_context)
            repository = get_agent_run_repository()
            if (
                not self.runtime_context.get("tenant_id")
                or str(actor.id) != str(order["user_id"])
                or not isinstance(repository, SQLAlchemyAgentRunRepository)
            ):
                return unavailable
            task = repository.get_task(
                user_id=str(actor.id),
                task_id=order["payload"]["task_id"],
                tenant_id=str(self.runtime_context["tenant_id"]),
            )
            run = repository.get(task.active_run_id) if task else None
            raw_plan = run.metadata.get("plan") if run else None
            plan = plan_from_dict(raw_plan)
            if (
                run is None
                or plan is None
                or run.user_id != str(actor.id)
                or plan.metadata.get("group_work_order") != self._binding(order)
                or run.plan_id != "group-work-" + order["work_order_id"]
                or run.metadata.get("plan_sha256") != canonical_hash(raw_plan)
                or str((run.metadata.get("runtime_context") or {}).get("tenant_id"))
                != str(self.runtime_context["tenant_id"])
            ):
                return unavailable
            current_context = _read_context(run, self.runtime_context)
            projected = _project_collaboration_result("xcagi-assistant", plan, run)
            results = {row["node_id"]: row for row in projected["node_results"]}
            reports = []
            for index, assignment in enumerate(order["payload"]["assignments"]):
                node_id = plan.metadata["assignment_task_ids"][f"work_{index}"]
                step = next(row for row in run.steps if row.node_id == node_id)
                receipt = latest_step_call(run, step)
                observed = {
                    **current_context,
                    **task_execution_context(run, step),
                    "run_id": run.run_id,
                    "step_id": step.step_id,
                    "node_id": node_id,
                }
                verification: dict[str, Any] = {}
                if receipt is not None and not actor_tool_denial(
                    step.tool_id, step.action, self.runtime_context, step.params
                ):
                    verification = verify_step_result(
                        run=run, step=step, call=receipt, context=observed
                    )
                verified = bool(results[node_id]["success"] and verification.get("accepted"))
                status: str = (
                    "done" if verified else "blocked" if step.status == "completed" else step.status
                )
                if (
                    not verified
                    and receipt is not None
                    and pending_execution_receipt(receipt.output)
                ):
                    status = execution_result_pending_state(receipt.output) or status
                if status == "waiting_user":
                    status = "waiting_approval"
                if status == "pending":
                    status = "queued"
                if not verified and verification.get("code") == "external_receipt_only":
                    status = "needs_review"
                message = (
                    "原任务交付回执已独立核验"
                    if verified
                    else str(
                        {
                            "waiting_approval": "原任务等待审批，业务尚未完成",
                            "queued": "原任务已登记，等待执行",
                            "running": "原任务正在执行，等待独立验收",
                            "needs_review": "外部执行回执已确认，业务目标仍待独立验收",
                        }.get(status)
                        or step.error
                        or run.error
                        or "原任务尚未通过独立验收"
                    )
                )
                reports.append(
                    self._report(
                        order,
                        assignment,
                        status=status,
                        success=verified,
                        business_success=verified,
                        summary=message,
                        risk="未发现阻塞。" if verified else message,
                        raw={
                            "agent_run_id": run.run_id,
                            "task_id": node_id,
                            "step_id": step.step_id,
                            "parent_task_id": order["payload"]["task_id"],
                            "parent_status": run.status,
                            "verification_source": "original_sql",
                            "verification_code": verification.get("code") or "result_pending",
                            **(
                                {"delivery": deepcopy(projected["node_outputs"][node_id])}
                                if verified
                                else {}
                            ),
                        },
                    )
                )
            return reports
        except (AgentModAuthorizationError,) + RECOVERABLE_ERRORS:
            return unavailable

    def sync_contract_progress_for_group(self, *, user_id: int, group_id: str) -> None:
        rows = self.messages.read()
        for order in rows:
            if (
                order.get("kind") != "work_order"
                or str(order.get("user_id")) != str(user_id)
                or order.get("group_id") != group_id
                or (order.get("payload") or {}).get("protocol") != GROUP_CONTRACT_PROTOCOL
            ):
                continue
            reports = self._read_contract_reports(order)
            for report in reports:
                previous = next(
                    (
                        row
                        for row in reversed(rows)
                        if row.get("work_order_id") == order["work_order_id"]
                        and row.get("sender_id") == report["employee_id"]
                        and row.get("kind") in {"work_report", "work_progress"}
                    ),
                    None,
                )
                if previous is not None and previous.get("payload") == report:
                    continue
                row = self.make_row(
                    user_id=user_id,
                    group_id=group_id,
                    role="ai",
                    sender_id=report["employee_id"],
                    sender_name=report["employee_name"],
                    sender_avatar="",
                    body=ChatFormatting.format_work_report_message(
                        {"name": report["employee_name"]}, report
                    ),
                    kind="work_progress",
                    status=report["status"],
                    work_order_id=order["work_order_id"],
                    payload=report,
                )
                self.messages.append([row])
                rows.append(row)
            if (
                reports
                and all(
                    report.get("success") is True
                    and (report.get("raw") or {}).get("parent_status") == "completed"
                    for report in reports
                )
                and not any(
                    row.get("kind") == "work_acceptance"
                    and row.get("work_order_id") == order["work_order_id"]
                    for row in rows
                )
            ):
                acceptance = self.make_row(
                    user_id=user_id,
                    group_id=group_id,
                    role="ai",
                    sender_id="xcagi-assistant",
                    sender_name="小C助理",
                    sender_avatar="",
                    body=ChatFormatting.format_work_acceptance_message(
                        work_order=order,
                        final_reports=[
                            {
                                "payload": report,
                                "status": report["status"],
                                "sender_name": report["employee_name"],
                            }
                            for report in reports
                        ],
                        ok_count=len(reports),
                        total=len(reports),
                        all_ok=True,
                    ),
                    kind="work_acceptance",
                    status="completed",
                    work_order_id=order["work_order_id"],
                    payload={
                        "protocol": GROUP_CONTRACT_PROTOCOL,
                        "status": "completed",
                        "completed": len(reports),
                        "total": len(reports),
                        "agent_run_id": reports[0]["raw"]["agent_run_id"],
                        "task_ids": [report["raw"]["task_id"] for report in reports],
                    },
                )
                self.messages.append([acceptance])
                rows.append(acceptance)

    def initial_relay_progress_from_report(
        self, *, user_id: int, group_id: str, report_row: dict[str, Any]
    ) -> dict[str, Any] | None:
        task_id = ChatFormatting.report_relay_task_id(report_row)
        if not task_id:
            return None
        status = str(report_row.get("status") or "").strip().lower()
        if status not in {"queued", "accepted", "assigned", "running", "processing", "in_progress"}:
            return None
        payload = report_row.get("payload") if isinstance(report_row.get("payload"), dict) else {}
        if not isinstance(payload, dict):
            payload = {}
        raw = payload.get("raw") if isinstance(payload.get("raw"), dict) else {}
        if not isinstance(raw, dict):
            raw = {}
        task = {
            "task_id": task_id,
            "relay_id": str(raw.get("relay_id") or ""),
            "kind": str(raw.get("kind") or ""),
        }
        return self.make_row(
            user_id=user_id,
            group_id=group_id,
            role="ai",
            sender_id=str(report_row.get("sender_id") or ""),
            sender_name=str(report_row.get("sender_name") or "负责人"),
            sender_avatar=str(report_row.get("sender_avatar") or ""),
            body=ChatFormatting.format_relay_progress_message(
                report=report_row, task=task, status=status
            ),
            kind="work_progress",
            status=status,
            work_order_id=str(report_row.get("work_order_id") or ""),
            payload={
                "work_order_id": str(report_row.get("work_order_id") or ""),
                "employee_id": str(report_row.get("sender_id") or ""),
                "employee_name": str(report_row.get("sender_name") or ""),
                "status": status,
                "summary": ChatFormatting.relay_progress_summary(status, task_id),
                "raw": task,
            },
        )

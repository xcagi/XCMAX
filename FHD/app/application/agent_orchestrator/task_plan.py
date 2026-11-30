"""Plan snapshot and approval staging for server-backed tasks."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, cast

from app.application.agent_orchestrator.run_models import AgentRun
from app.application.agent_orchestrator.task_models import AgentTask, TaskControlCommand
from app.application.workflow.workflow_types import (
    PlanGraph,
    normalize_workflow_risk,
    plan_from_dict,
    plan_to_dict,
)


class UnifiedTaskPlanMixin:
    if TYPE_CHECKING:
        _repo: Any

    def start_run_from_plan(
        self,
        *,
        user_id: str,
        message: str,
        plan: PlanGraph,
        runtime_context: dict[str, Any] | None = None,
        auto_execute: bool = True,
        persist: bool = True,
    ) -> AgentRun:
        raise NotImplementedError

    def get_run(self, run_id: str) -> AgentRun | None:
        return cast("AgentRun | None", self._repo.get(run_id))

    def list_task_runs(self, *, user_id: str, task_id: str) -> list[AgentRun]:
        return cast("list[AgentRun]", self._repo.list_task_runs(user_id=user_id, task_id=task_id))

    def list_run_scopes(self, *, user_id: str) -> dict[str, list[tuple[str, str, str]]]:
        return cast(
            "dict[str, list[tuple[str, str, str]]]",
            self._repo.list_run_scopes(user_id=user_id),
        )

    def recent_task_refs(
        self, *, user_id: str | None = None, tenant_id: str | None = None, limit: int = 200
    ) -> list[tuple[str, str, str]]:
        return cast(
            "list[tuple[str, str, str]]",
            self._repo.recent_task_refs(user_id=user_id, tenant_id=tenant_id, limit=limit),
        )

    def task_keys(self, *, user_id: str) -> set[tuple[str, str]]:
        return cast("set[tuple[str, str]]", self._repo.task_keys(user_id=user_id))

    def get_task(
        self,
        *,
        user_id: str,
        task_id: str,
        tenant_id: str | None = None,
    ) -> AgentTask | None:
        return cast(
            "AgentTask | None",
            self._repo.get_task(user_id=user_id, task_id=task_id, tenant_id=tenant_id),
        )

    def save_task(self, task: AgentTask) -> AgentTask:
        return cast("AgentTask", self._repo.save_task(task))

    def latest_task_control(self, run_id: str) -> TaskControlCommand | None:
        return cast("TaskControlCommand | None", self._repo.latest_task_control(run_id))

    def list_tasks(
        self,
        *,
        user_id: str,
        tenant_id: str | None = None,
        limit: int = 50,
        include_archived: bool = False,
        offset: int = 0,
    ) -> list[AgentTask]:
        return cast(
            "list[AgentTask]",
            self._repo.list_tasks(
                user_id=user_id,
                tenant_id=tenant_id,
                limit=limit,
                include_archived=include_archived,
                offset=offset,
            ),
        )

    def archive_task(
        self,
        *,
        user_id: str,
        task_id: str,
        tenant_id: str | None = None,
    ) -> AgentTask | None:
        from app.application.agent_orchestrator.run_models import utc_now_iso

        return cast(
            "AgentTask | None",
            self._repo.archive_task(
                user_id=user_id,
                task_id=task_id,
                archived_at=utc_now_iso(),
                tenant_id=tenant_id,
            ),
        )

    def save_run(self, run: AgentRun) -> AgentRun:
        return cast("AgentRun", self._repo.save(run))

    def create_task_run(self, run: AgentRun, *, initial_only: bool = True) -> tuple[AgentRun, bool]:
        return cast(
            "tuple[AgentRun, bool]", self._repo.create_task_run(run, initial_only=initial_only)
        )

    def start_task_from_plan(
        self,
        *,
        user_id: str,
        message: str,
        plan: PlanGraph,
        runtime_context: dict[str, Any] | None = None,
        persist: bool = True,
    ) -> AgentRun:
        """Create a durable task at a real approval checkpoint."""
        run = self.start_run_from_plan(
            user_id=user_id,
            message=message,
            plan=plan,
            runtime_context=runtime_context,
            auto_execute=False,
            persist=persist,
        )
        if run.status != "queued":
            return cast("AgentRun", run)
        step = next((item for item in run.steps if item.status == "pending"), None)
        if step is None:
            return cast("AgentRun", run)
        from app.application.agent_orchestrator.run_repair import RunRepair

        auto_mode = str((runtime_context or {}).get("chat_approval_mode") or "").strip() == "auto"
        if auto_mode and RunRepair.can_auto_execute(step, runtime_context):
            # 自动审批模式：共享自治策略已授权，不留审批断点，交给调用方派发。
            return cast("AgentRun", self._repo.save(run)) if persist else run
        step.status = "waiting_user"
        run.status = "waiting_user"
        run.metadata["task_model"] = {
            "version": 1,
            "execution": "agent_run",
            "approval": "required_before_first_tool",
            "evidence": "steps_tool_calls_events_artifacts",
        }
        run.metadata["provided_plan"] = self._plan_snapshot(plan)
        run.add_event(
            "task.approval_required",
            f"任务 {step.node_id} 等待审批",
            {
                "step_id": step.step_id,
                "node_id": step.node_id,
                "tool_id": step.tool_id,
                "action": step.action,
            },
        )
        return cast("AgentRun", self._repo.save(run)) if persist else run

    def revise_plan(
        self,
        run_id: str,
        proposed: PlanGraph,
        *,
        expected_revision: int,
        actor_id: str,
        reason: str,
        runtime_context: dict[str, Any],
    ) -> AgentRun:
        from app.application.agent_orchestrator.orchestrator import _execution_registry
        from app.application.agent_orchestrator.plan_revision import revise_plan
        from app.application.agent_orchestrator.tool_permission import seal_server_context

        context = seal_server_context(runtime_context)
        return revise_plan(
            self._repo,
            run_id,
            proposed,
            expected_revision=expected_revision,
            actor_id=actor_id,
            reason=reason,
            runtime_context=context,
            registry=_execution_registry(context, proposed),
        )

    def invalidate_dependencies(
        self,
        run_id: str,
        source_node_ids: set[str],
        *,
        reason: str,
        receipt_id: str | dict[str, str],
        runtime_context: dict[str, Any],
    ) -> AgentRun:
        from app.application.agent_orchestrator.dependency_recovery import invalidate_dependencies
        from app.application.agent_orchestrator.tool_permission import seal_server_context

        return invalidate_dependencies(
            self,
            run_id,
            source_node_ids,
            reason=reason,
            receipt_id=receipt_id,
            context=seal_server_context(runtime_context),
        )

    def restore_dependency_evidence(
        self,
        run_id: str,
        invalidation_id: str,
        *,
        runtime_context: dict[str, Any],
    ) -> AgentRun:
        from app.application.agent_orchestrator.dependency_recovery import (
            restore_dependency_evidence,
        )
        from app.application.agent_orchestrator.tool_permission import seal_server_context

        return restore_dependency_evidence(
            self,
            run_id,
            invalidation_id,
            context=seal_server_context(runtime_context),
        )

    @staticmethod
    def _plan_snapshot(plan: PlanGraph) -> dict[str, Any]:
        return plan_to_dict(plan)

    @staticmethod
    def plan_from_snapshot(snapshot: dict[str, Any]) -> PlanGraph:
        plan = plan_from_dict(snapshot)
        if plan is None:
            raise ValueError("持久化任务计划不能为空")
        plan.risk_level = normalize_workflow_risk(plan.risk_level)
        for node in plan.nodes:
            node.risk = normalize_workflow_risk(node.risk)
        return plan


__all__ = ["UnifiedTaskPlanMixin"]

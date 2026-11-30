"""Stage approved tasks for background dispatch and recover expired executions."""

from __future__ import annotations

import copy
from typing import TYPE_CHECKING, Any, cast

from app.application.agent_orchestrator.artifact_attachment import (
    ArtifactAttachmentMixin,
)
from app.application.agent_orchestrator.budget import apply_ai_budget_metadata
from app.application.agent_orchestrator.run_lifecycle import (
    RunLifecycleMixin,
    requires_retry_reconciliation,
)
from app.application.agent_orchestrator.run_models import AgentRun, utc_now_iso
from app.application.agent_orchestrator.runtime_context import merge_runtime_context
from app.application.agent_orchestrator.task_plan import UnifiedTaskPlanMixin

_WORKER_EXECUTION_FAILED = "worker_execution_failed"
_WORKER_LEASE_EXPIRED = "worker_lease_expired"
_NON_IDEMPOTENT_RECOVERY_BLOCKED = "non_idempotent_recovery_blocked"


def task_execution_context(run: AgentRun, step: Any) -> dict[str, Any]:
    task_context = run.metadata.get("task_context")
    task_context = task_context if isinstance(task_context, dict) else {}
    runtime = run.metadata.get("runtime_context")
    runtime = runtime if isinstance(runtime, dict) else {}
    tenant = str(runtime.get("tenant_id") or task_context.get("tenant_id") or "")
    tenant_part = f":{tenant}" if tenant else ""
    preview_part = ""
    if (step.tool_id, step.action) == ("elt_import", "preview"):
        from app.application.agent_orchestrator.business_action_ledger import canonical_hash

        preview_part = f":preview:{canonical_hash(step.params)}"
    return {
        "task_id": str(task_context.get("task_id") or ""),
        "task_attempt": int(task_context.get("attempt") or 1),
        "idempotency_key": f"agent:{run.run_id}{tenant_part}:{step.step_id}{preview_part}",
        **(
            {"business_action_id": f"agent:{run.run_id}:{step.step_id}"}
            if step.tool_id == "catalog_products_v1"
            and step.action in {"append_price", "correct_price"}
            else {}
        ),
    }


def apply_approved_step(
    run: AgentRun,
    step: Any,
    *,
    approved_by: str,
    runtime_context: dict[str, Any] | None = None,
    approval_claims: dict[str, Any] | None = None,
) -> None:
    """Apply an already validated approval without performing storage I/O."""
    from app.application.agent_orchestrator.approval_grant import _params_hash

    context = merge_runtime_context(run, runtime_context)
    run.metadata["runtime_context"] = context
    from app.application.agent_orchestrator.approval_grant import (
        approval_receipt_claims,
    )

    receipt = run.metadata.get("approval_receipt")
    receipt = (
        dict(receipt)
        if isinstance(receipt, dict) and receipt.get("step_id") == step.step_id
        else {}
    )
    receipt.update(
        step_id=step.step_id,
        tool_id=step.tool_id,
        action=step.action,
        approved_by=str(approved_by or ""),
        **approval_receipt_claims(run, step, claims=approval_claims),
    )
    run.metadata["approval_receipt"] = receipt
    apply_ai_budget_metadata(run, context)
    step.status = "pending"
    run.status = "queued"
    run.error = ""
    run.metadata["dispatch"] = {
        "state": "queued",
        "approved_step_id": step.step_id,
        "approved_by": str(approved_by or ""),
        "queued_at": utc_now_iso(),
    }
    run.add_event(
        "step.approved",
        f"步骤 {step.node_id} 已确认继续",
        {
            "task_id": str((run.metadata.get("task_context") or {}).get("task_id") or run.run_id),
            "params_sha256": _params_hash(step),
            "plan_sha256": str(run.metadata.get("plan_sha256") or ""),
            "step_id": step.step_id,
            "node_id": step.node_id,
            "tool_id": step.tool_id,
            "action": step.action,
            "approved_by": str(approved_by or ""),
        },
    )
    run.add_event(
        "task.queued",
        "任务已进入后台执行队列",
        {
            "step_id": step.step_id,
            "node_id": step.node_id,
            "approved_by": str(approved_by or ""),
        },
    )


class BackgroundTaskExecutionMixin:
    if TYPE_CHECKING:
        _apply_requested_control: Any
        _execute_with_durable_lease: Any
        _find_waiting_step: Any
    _repo: Any

    def stage_clarification_answer(
        self,
        run_id: str,
        *,
        step_id: str,
        parameters: dict[str, Any],
        requested_by: str,
        queue: Any = None,
        parent_snapshot: AgentRun | None = None,
    ) -> AgentRun | None:
        from app.application.agent_orchestrator.clarification import (
            apply_clarification_answer,
        )

        run = self._repo.get(run_id)
        if run is None:
            return None
        if str(requested_by or "") != run.user_id:
            return None
        previous = copy.deepcopy(run)
        apply_clarification_answer(
            run, step_id=step_id, parameters=parameters, answered_by=requested_by
        )
        run.status = "queued"
        run.metadata["dispatch"] = {
            "state": "queued",
            "approved_step_id": "",
            "requested_by": str(requested_by),
            "queued_at": utc_now_iso(),
        }
        run.add_event("task.queued", "已补充信息，任务等待继续执行")
        if queue is not None:
            from app.application.agent_orchestrator.run_sql_repository import (
                SQLAlchemyAgentRunRepository,
            )
            from app.application.agent_orchestrator.task_execution_sql_repository import (
                SQLAlchemyTaskExecutionRepository,
            )
            from app.db.models.agent import AgentTaskExecutionRecord
            from app.domain.task_lifecycle.adapters import LEASED_STATES, execution_requeue_allowed

            if not isinstance(self._repo, SQLAlchemyAgentRunRepository) or not isinstance(
                queue, SQLAlchemyTaskExecutionRepository
            ):
                return None
            queue._ensure_schema()
            with self._repo.transaction() as db:
                with queue.transaction(read_only=True) as queue_db:
                    if db.get_bind() is not queue_db.get_bind():
                        return None
                execution = db.get(AgentTaskExecutionRecord, run_id, with_for_update=True)
                if execution is not None and (
                    execution.state in LEASED_STATES
                    or not execution_requeue_allowed(str(execution.state))
                ):
                    return None
                if parent_snapshot is not None and (
                    parent_snapshot.user_id != run.user_id
                    or (run.metadata.get("runtime_context") or {}).get("parent_run_id")
                    != parent_snapshot.run_id
                    or not self._repo.save_if_unchanged_in_session(
                        db, parent_snapshot, copy.deepcopy(parent_snapshot)
                    )
                ):
                    return None
                if not self._repo.save_if_unchanged_in_session(db, run, previous):
                    return None
                queue.enqueue_in_session(db, run, requested_by=requested_by)
            return cast("AgentRun", self._repo.get(run_id))
        if not self._repo.save_if_unchanged(run, previous):
            return None
        return cast("AgentRun", self._repo.get(run_id))

    def stage_run_for_dispatch(
        self,
        run_id: str,
        *,
        requested_by: str = "",
    ) -> AgentRun | None:
        previous = self._repo.get(run_id)
        if previous is None or previous.status != "queued":
            return cast("AgentRun | None", previous)
        if (previous.metadata.get("dispatch") or {}).get("state") == "queued":
            return cast("AgentRun", previous)
        run = copy.deepcopy(previous)
        run.error = ""
        run.metadata["dispatch"] = {
            "state": "queued",
            "approved_step_id": "",
            "requested_by": str(requested_by or ""),
            "queued_at": utc_now_iso(),
        }
        run.add_event(
            "task.queued",
            "任务已进入后台执行队列",
            {"requested_by": str(requested_by or "")},
        )
        self._repo.save_if_unchanged(run, previous)
        return cast("AgentRun | None", self._repo.get(run_id))

    def stage_approved_run(
        self,
        run_id: str,
        *,
        approved_by: str,
        approved_step_id: str,
        runtime_context: dict[str, Any] | None = None,
        authenticated_binding: dict[str, Any] | None = None,
        authenticated_actor_binding: dict[str, Any] | None = None,
        approval_claims: dict[str, Any] | None = None,
    ) -> AgentRun | None:
        run = self._repo.get(run_id)
        if run is None:
            return None
        step = self._find_waiting_step(run, approved_step_id=approved_step_id)
        if step is None:
            return cast("AgentRun | None", self._repo.save(run))
        from app.application.agent_orchestrator.session_renewal import (
            renew_approval_session,
        )

        renew_approval_session(
            run,
            principal_id=approved_by,
            authenticated_binding=authenticated_binding,
            authenticated_actor_binding=authenticated_actor_binding,
        )
        apply_approved_step(
            run,
            step,
            approved_by=approved_by,
            runtime_context=runtime_context,
            approval_claims=approval_claims,
        )
        return cast("AgentRun | None", self._repo.save(run))

    def stage_resume_run(
        self,
        run_id: str,
        *,
        requested_by: str = "",
        runtime_context: dict[str, Any] | None = None,
        authenticated_binding: dict[str, Any] | None = None,
        authenticated_actor_binding: dict[str, Any] | None = None,
    ) -> AgentRun | None:
        run = self._repo.get(run_id)
        if run is None or run.status != "paused":
            return cast("AgentRun | None", run)
        if requires_retry_reconciliation(run):
            raise ValueError("任务执行结果尚需人工核对，不能恢复执行")
        from app.application.agent_orchestrator.session_renewal import (
            renew_approval_session,
        )

        renew_approval_session(
            run,
            principal_id=requested_by,
            authenticated_binding=authenticated_binding,
            authenticated_actor_binding=authenticated_actor_binding,
            operation="resume",
        )
        control = run.metadata.get("control")
        resume_status = str(control.get("resume_status") or "") if isinstance(control, dict) else ""
        context = merge_runtime_context(run, runtime_context)
        command = self._repo.request_task_control(run_id, "resume", requested_by=requested_by)
        run.metadata["runtime_context"] = context
        run.metadata["control"] = {
            "state": "queued",
            "requested_by": requested_by,
            "command_id": command.command_id,
        }
        needs_approval = resume_status == "waiting_user" or any(
            step.status == "waiting_user" for step in run.steps
        )
        run.status = "waiting_user" if needs_approval else "queued"
        if run.status == "queued":
            run.metadata["dispatch"] = {
                "state": "queued",
                "approved_step_id": "",
                "requested_by": requested_by,
                "queued_at": utc_now_iso(),
            }
        run.add_event(
            "run.resumed",
            "Agent run 已恢复并等待后台执行",
            {"requested_by": requested_by, "command_id": command.command_id},
        )
        stored = self._repo.save(run)
        self._repo.mark_task_control(command.command_id, "applied", applied_at=utc_now_iso())
        return cast("AgentRun | None", stored)

    def execute_dispatched_run(
        self,
        run_id: str,
        *,
        recovered: bool = False,
    ) -> AgentRun | None:
        run = self._repo.get(run_id)
        if run is None:
            return None
        from app.application.agent_orchestrator.plan_revision import remaining_dependency_recovery

        if run.metadata.get("dependency_compensation") and not remaining_dependency_recovery(run):
            from app.application.agent_orchestrator.dependency_recovery import (
                execute_dependency_compensation_checkpoint,
            )

            if run.status not in {"queued", "running"}:
                return cast("AgentRun | None", run)
            if self._apply_requested_control(run):
                return cast("AgentRun | None", self._repo.get(run_id))
            return execute_dependency_compensation_checkpoint(
                self, run, runtime_context=dict(run.metadata.get("runtime_context") or {})
            )
        if requires_retry_reconciliation(run):
            from app.application.agent_orchestrator.result_verification import verification_blocked

            if (
                recovered
                and verification_blocked(run)
                and run.status in {"queued", "running", "retrying"}
            ):
                run.status, run.error = "blocked", "原执行回执已保存，等待独立结果核验"
                run.metadata["execution"] = {
                    **(run.metadata.get("execution") or {}),
                    "state": "idle",
                    "finished_at": utc_now_iso(),
                }
                run.add_event("verification.recovery_parked", run.error)
                return cast("AgentRun | None", self._repo.save(run))
            return cast("AgentRun | None", run)
        if run.status not in {"queued", "running", "retrying"}:
            return cast("AgentRun | None", run)
        if recovered and not self._prepare_expired_execution_recovery(run):
            return cast("AgentRun | None", self._repo.save(run))
        if self._apply_requested_control(run):
            return cast("AgentRun | None", self._repo.get(run_id))
        dispatch = run.metadata.get("dispatch")
        dispatch = dict(dispatch) if isinstance(dispatch, dict) else {}
        approved_step_id = str(dispatch.get("approved_step_id") or "")
        dispatch.update({"state": "running", "started_at": utc_now_iso()})
        run.metadata["dispatch"] = dispatch
        run.status = "running"
        run.add_event(
            "task.dispatched",
            "后台工作线程开始执行任务",
            {"recovered": bool(recovered)},
        )
        self._repo.save(run)
        self._execute_with_durable_lease(
            run,
            runtime_context=dict(run.metadata.get("runtime_context") or {}),
            approved_step_id=approved_step_id,
        )
        dispatch = dict(run.metadata.get("dispatch") or {})
        dispatch.update({"state": str(run.status), "finished_at": utc_now_iso()})
        run.metadata["dispatch"] = dispatch
        return cast("AgentRun | None", self._repo.save(run))

    def fail_dispatched_run(self, run_id: str, *, open_effects: bool = True) -> AgentRun | None:
        run = self._repo.get(run_id)
        if run is None or run.status not in {"queued", "running", "retrying"}:
            return cast("AgentRun | None", run)
        previous = copy.deepcopy(run)
        # A persisted tool-start marker always precedes dispatch. Once present,
        # an exception cannot prove whether the operation took effect.
        unsubmitted = (
            bool(run.steps)
            and not (open_effects or run.tool_calls or run.artifacts or run.final_output)
            and not requires_retry_reconciliation(run)
            and all(
                step.status == "pending"
                and not (step.started_at or step.attempt_count or step.output)
                for step in run.steps
            )
        )
        run.status = "failed" if unsubmitted else "blocked"
        run.error = _WORKER_EXECUTION_FAILED
        if isinstance(dispatch := run.metadata.get("dispatch"), dict):
            dispatch.update(state=run.status, finished_at=utc_now_iso())
        if not unsubmitted:
            recovery = run.metadata.get("recovery")
            run.metadata["recovery"] = {
                **(recovery if isinstance(recovery, dict) else {}),
                "state": "manual_reconciliation_required",
                "reason": _WORKER_EXECUTION_FAILED,
            }
            run.metadata["non_retryable"] = True
        run.add_event(
            "task.worker_failed",
            "工作流执行器在工具启动前失败"
            if unsubmitted
            else "执行工作线程已退出，原业务结果待核对，禁止自动重放",
            {
                "error_code": _WORKER_EXECUTION_FAILED,
                "execution_state": "failed" if unsubmitted else "unknown",
            },
        )
        self._repo.save_if_unchanged(run, previous)
        return cast("AgentRun | None", self._repo.get(run_id))

    def _prepare_expired_execution_recovery(self, run: AgentRun) -> bool:
        if requires_retry_reconciliation(run):
            return False
        from app.application.agent_orchestrator.elt_checkpoint_recovery import (
            checkpoint_step,
        )
        from app.application.agent_orchestrator.tool_spec import get_tool_action_spec

        running_steps = [step for step in run.steps if step.status == "running"]
        if not running_steps:
            run.add_event("task.worker_recovered", "任务执行租约已恢复", {})
            return True
        approved_elt = checkpoint_step(run)
        other_steps = [step for step in running_steps if step is not approved_elt]
        for step in other_steps:
            current_spec = get_tool_action_spec(step.tool_id, step.action)
            # Old persisted plans may carry a superseded replay-safety claim.
            # Never upgrade an unsafe historical step based on a newer registry.
            step.idempotent = bool(step.idempotent and current_spec and current_spec.idempotent)
        if any(not step.idempotent for step in other_steps):
            run.status = "blocked"
            run.error = _NON_IDEMPOTENT_RECOVERY_BLOCKED
            run.metadata["non_retryable"] = True
            run.metadata["recovery"] = {
                "state": "manual_reconciliation_required",
                "error_code": _NON_IDEMPOTENT_RECOVERY_BLOCKED,
                "step_ids": [step.step_id for step in running_steps],
            }
            run.add_event(
                "task.recovery_blocked",
                "非幂等步骤结果未知，已阻止自动重放",
                {
                    "error_code": _NON_IDEMPOTENT_RECOVERY_BLOCKED,
                    "step_ids": [step.step_id for step in running_steps],
                },
            )
            return False
        for step in running_steps:
            step.status = "pending"
            step.error = ""
            for call in run.tool_calls:
                if call.step_id != step.step_id or call.status != "running":
                    continue
                call.status = "failed"
                call.error = _WORKER_LEASE_EXPIRED
                call.finished_at = utc_now_iso()
                call.output = {"success": False, "error_code": _WORKER_LEASE_EXPIRED}
        run.status = "queued"
        run.error = ""
        run.add_event(
            "task.worker_recovered",
            (
                "已重新领取原导入任务，核对文件回执"
                if approved_elt
                else "幂等任务从过期执行租约恢复"
            ),
            {
                "error_code": _WORKER_LEASE_EXPIRED,
                "step_ids": [step.step_id for step in running_steps],
            },
        )
        return True


class AgentOrchestratorTaskMixin(
    BackgroundTaskExecutionMixin,
    UnifiedTaskPlanMixin,
    RunLifecycleMixin,
    ArtifactAttachmentMixin,
):
    """Composed task lifecycle kept outside the legacy oversized orchestrator."""


__all__ = ["AgentOrchestratorTaskMixin", "task_execution_context"]

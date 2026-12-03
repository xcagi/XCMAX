"""Durable execution ownership around cooperative AgentRun checkpoints."""

from __future__ import annotations

import copy
import logging
import time
from contextlib import ExitStack
from typing import Any

from app.application.agent_orchestrator.run_models import AgentRun, utc_now_iso
from app.application.agent_orchestrator.task_context import observe_run_phase
from app.application.agent_orchestrator.worker_repository import WorkerLeaseLost
from app.domain.task_lifecycle.adapters import AGENT_TERMINAL_STATES
from app.utils.operational_errors import BOUNDARY_ERRORS

logger = logging.getLogger(__name__)


def owns_ancestor_lease(repository, run: AgentRun, lease_run_id: str) -> bool:
    """Keep ancestor execution ownership inside the original user, tenant and Mod."""
    from app.application.agent_orchestrator.task_models import mod_id_of_run, tenant_id_of_run

    owner = (run.user_id, tenant_id_of_run(run), mod_id_of_run(run))
    for _ in range(64):
        parent_id = (run.metadata.get("runtime_context") or {}).get("parent_run_id")
        if not parent_id:
            break
        parent = repository.get(str(parent_id))
        if (
            parent is None
            or (parent.user_id, tenant_id_of_run(parent), mod_id_of_run(parent)) != owner
        ):
            break
        if parent.run_id == lease_run_id:
            return True
        run = parent
    return False


class DurableExecutionLeaseMixin:
    _repo: Any

    def _execute_ready_steps(
        self,
        run: AgentRun,
        *,
        runtime_context: dict[str, Any],
        approved_step_id: str = "",
    ) -> None: ...

    def _apply_requested_control(self, run: AgentRun) -> bool:
        raise NotImplementedError

    def _execute_with_durable_lease(
        self,
        run: AgentRun,
        *,
        runtime_context: dict[str, Any],
        approved_step_id: str = "",
    ) -> None:
        if run.status not in {"queued", "planning", "running", "retrying"}:
            return
        previous = copy.deepcopy(run)
        if run.status == "queued":
            run.status = "running"
        execution = dict(run.metadata.get("execution") or {})
        execution.update(
            {
                "state": "active",
                "started_at": execution.get("started_at") or utc_now_iso(),
                "updated_at": utc_now_iso(),
            }
        )
        run.metadata["execution"] = execution
        from app.application.agent_runtime.verification_budget import (
            finish_child_time,
            start_child_time,
            time_budget_write,
        )
        from app.application.tool_execution_deadline import (
            check_invocation_deadline,
            invocation_deadline,
        )

        with time_budget_write(run.run_id):
            deadline = start_child_time(self._repo, run)
            saved = self._repo.save_if_unchanged(run, previous)
        if not saved:
            # A competing control owns both the state and its execution marker.
            current = self._repo.get(run.run_id)
            if current is None:
                raise ValueError("原任务已不存在，不能开始执行")
            run.__dict__.update(copy.deepcopy(current.__dict__))
            return

        lost_ownership = False

        def release_browser(error_type: Any, _error: Any, _traceback: Any) -> None:
            # Browser scopes belong to the original run, including its new owner.
            if lost_ownership or isinstance(_error, WorkerLeaseLost):
                return
            try:
                self._release_browser_run_resources(run, runtime_context=runtime_context)
            except BOUNDARY_ERRORS:
                if error_type is None:
                    raise
                logger.exception("browser cleanup failed while settling the original run")

        with ExitStack() as cleanup:
            cleanup.push(release_browser)
            try:
                if deadline is not None:
                    cleanup.enter_context(
                        invocation_deadline(time.monotonic() + max(0.0, deadline - time.time()))
                    )
                    check_invocation_deadline()
                with observe_run_phase(run, "execution"):
                    self._execute_ready_steps(
                        run,
                        runtime_context=runtime_context,
                        approved_step_id=approved_step_id,
                    )
            except WorkerLeaseLost:
                lost_ownership = True
                raise
            finally:
                if not lost_ownership:
                    try:
                        self._apply_requested_control(run)
                    except WorkerLeaseLost:
                        lost_ownership = True
                        raise
                    finally:
                        if not lost_ownership:
                            now = utc_now_iso()
                            execution = dict(run.metadata.get("execution") or {})
                            execution.update(state="idle", updated_at=now, finished_at=now)
                            run.metadata["execution"] = execution
                            with time_budget_write(run.run_id):
                                finish_child_time(run)
                                self._repo.save(run)

    @staticmethod
    def _release_browser_run_resources(
        run: AgentRun, *, runtime_context: dict[str, Any] | None = None
    ) -> None:
        if run.status not in AGENT_TERMINAL_STATES:
            return
        if run.status == "failed":
            from app.application.agent_orchestrator.run_lifecycle import (
                requires_retry_reconciliation,
            )

            if requires_retry_reconciliation(run):
                return
        from app.application.tools.mcp.registry import release_run_browser_sessions

        scope = {
            **(runtime_context or run.metadata.get("runtime_context") or {}),
            "run_id": run.run_id,
        }
        # Match StepExecution: the signed-in actor can differ from the conversation owner.
        if not isinstance(scope.get("_actor_authorization"), dict):
            scope["user_id"] = run.user_id
        release_run_browser_sessions(scope)


__all__ = ["DurableExecutionLeaseMixin"]

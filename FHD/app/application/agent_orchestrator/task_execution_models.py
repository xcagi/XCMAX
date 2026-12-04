"""Shared types for durable Agent task execution repositories."""

from __future__ import annotations

import copy
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, Protocol, cast

from app.application.agent_orchestrator.run_models import AgentRun
from app.application.agent_orchestrator.task_models import tenant_id_of_run
from app.domain.task_lifecycle.machine import TaskState

ExecutionState = TaskState | Literal["claimed", "completed"]


def dispatched_run_state(run: AgentRun) -> tuple[str, str]:
    """Project the persisted run receipt when its worker yields execution."""
    from app.application.agent_orchestrator.result_verification import verified_step_output
    from app.domain.task_lifecycle.adapters import LegacyTransitionError, canonicalize
    from app.domain.task_lifecycle.results import execution_result_pending_state

    recovery = run.metadata.get("recovery")
    pending = execution_result_pending_state(
        {
            "final_output": run.final_output,
            "outputs": [verified_step_output(run, step) for step in run.steps if step.output],
        }
    )
    if (
        isinstance(recovery, dict) and recovery.get("state") == "manual_reconciliation_required"
    ) or pending == "unknown":
        return "unknown", "needs_verification"
    if pending in {"waiting_input", "waiting_auth", "waiting_approval", "paused", "blocked"}:
        return pending, ""
    if pending:
        return "unknown", "worker_incomplete_state"
    if run.status == "waiting_user":
        waiting = next((step for step in run.steps if step.status == "waiting_user"), None)
        if waiting is None or waiting.tool_id == "clarify":
            return "waiting_input", ""
        return "waiting_approval", ""
    try:
        state = canonicalize("agent", run.status)
    except LegacyTransitionError:
        return "unknown", "worker_incomplete_state"
    if state in {"created", "queued", "running"}:
        # A worker returning is not a completion receipt for the work it accepted.
        return "unknown", "worker_incomplete_state"
    return state, "needs_verification" if state == "unknown" else ""


def xiaox_queue_outcome(result: dict[str, Any]) -> tuple[str, str]:
    """Project the original Xiaox receipt onto the existing SQL queue contract.

    A stopped worker is not evidence of failure, approval, or completion.
    Preserve known waits and fence unresolved outcomes against automatic replay.
    """
    state = str(result.get("execution_state") or "").strip()
    if state in {"cancelled", "rejected"}:
        return state, ""
    if result.get("reconciliation_required") is True or state in {"unknown", "partial"}:
        return "unknown", "needs_verification"
    if state == "completed":
        if result.get("ok") is True:
            return "succeeded", ""
        return "unknown", "needs_verification"
    if state in {"paused", "blocked", "waiting_input", "waiting_auth", "waiting_approval"}:
        return state, str(result.get("error_code") or "")
    if state == "waiting_user":
        if result.get("requires_token") is True:
            return "waiting_auth", ""
        if result.get("needs_user_input") is True:
            return "waiting_input", ""
        return "waiting_approval", ""
    if state == "running":
        # Preserve the existing unleased child-continuation queue marker.
        # A dedicated child-wait state requires coordinated lifecycle migration.
        return "waiting_approval", ""
    if state == "failed":
        return "failed", str(result.get("error_code") or "xiaox_request_failed")
    return "unknown", "needs_verification"


def _task_id_of(run: AgentRun) -> str:
    context = run.metadata.get("task_context")
    if isinstance(context, dict):
        return str(context.get("task_id") or run.run_id)
    return run.run_id


def _same_execution_run(run: AgentRun | None, execution: Any) -> bool:
    return run is not None and (
        run.run_id,
        run.user_id,
        tenant_id_of_run(run),
        _task_id_of(run),
    ) == (
        execution.run_id,
        execution.user_id,
        str(execution.tenant_id or ""),
        execution.task_id,
    )


def _approval_timeout_run(
    run: AgentRun | None, execution: Any, *, current: str, requested_at: str
) -> AgentRun | None:
    """Bind the queue's actual timeout to its original run without changing execution."""
    if (
        not _same_execution_run(run, execution)
        or run is None
        or run.status != "waiting_user"
        or run.metadata.get("runtime_type") == "xiaox"
    ):
        return None
    from app.application.agent_orchestrator.run_state_dimensions import run_state_dimensions

    if run_state_dimensions(run)["approval_status"] != "pending":
        return None
    updated = copy.deepcopy(run)
    updated.metadata["approval_timeout"] = {
        "auto_approved": False,
        "at": current,
        "requested_at": requested_at,
        "task_id": execution.task_id,
        "run_id": execution.run_id,
        "execution_count": int(execution.execution_count or 0),
        "step_ids": [step.step_id for step in run.steps if step.status == "waiting_user"],
    }
    updated.add_event(
        "approval.timed_out",
        "审批已超时，原步骤未自动执行",
        dict(updated.metadata["approval_timeout"]),
    )
    return updated


def _deadline(now: str, seconds: float) -> str:
    parsed = datetime.fromisoformat(now.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return (parsed + timedelta(seconds=max(1.0, float(seconds)))).isoformat()


@dataclass
class AgentTaskExecution:
    run_id: str
    task_id: str
    user_id: str
    tenant_id: str = ""
    state: ExecutionState = "queued"
    priority: int = 100
    available_at: str = ""
    lease_owner: str = ""
    lease_expires_at: str = ""
    heartbeat_at: str = ""
    execution_count: int = 0
    recovery_count: int = 0
    requested_by: str = ""
    last_error_code: str = ""
    created_at: str = ""
    updated_at: str = ""
    finished_at: str = ""

    def to_dict(self) -> dict[str, str | int]:
        return {
            "run_id": self.run_id,
            "task_id": self.task_id,
            "user_id": self.user_id,
            "tenant_id": self.tenant_id,
            "state": self.state,
            "priority": self.priority,
            "available_at": self.available_at,
            "lease_owner": self.lease_owner,
            "lease_expires_at": self.lease_expires_at,
            "heartbeat_at": self.heartbeat_at,
            "execution_count": self.execution_count,
            "recovery_count": self.recovery_count,
            "requested_by": self.requested_by,
            "last_error_code": self.last_error_code,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "finished_at": self.finished_at,
        }


class TaskExecutionRepository(Protocol):
    def enqueue(
        self,
        run: AgentRun,
        *,
        requested_by: str = "",
        priority: int = 100,
    ) -> AgentTaskExecution: ...

    def enqueue_waiting_approval(
        self,
        run: AgentRun,
        *,
        requested_by: str = "",
        priority: int = 100,
        approver: str = "",
    ) -> AgentTaskExecution: ...

    def get(self, run_id: str) -> AgentTaskExecution | None: ...

    def list_for_run_ids(self, run_ids: list[str]) -> dict[str, AgentTaskExecution]: ...

    def claim(
        self,
        owner_id: str,
        *,
        lease_seconds: float,
        now: str | None = None,
        run_id: str | None = None,
        tenant_id: str | None = None,
    ) -> AgentTaskExecution | None: ...

    def heartbeat(
        self,
        run_id: str,
        owner_id: str,
        *,
        execution_count: int,
        lease_seconds: float,
        now: str | None = None,
    ) -> bool: ...

    def finish(
        self,
        run_id: str,
        owner_id: str,
        state: str,
        *,
        execution_count: int,
        error_code: str = "",
    ) -> AgentTaskExecution | None: ...

    def mark_open_effect(
        self,
        run_id: str,
        effect_id: str = "dispatch",
        *,
        owner_id: str,
        execution_count: int,
    ) -> bool: ...

    def transition(
        self,
        run_id: str,
        state: str,
        *,
        error_code: str = "",
    ) -> AgentTaskExecution | None: ...

    def lifecycle(self, run_id: str) -> dict[str, object]: ...

    def clear(self) -> None: ...


def record_to_execution(record: Any) -> AgentTaskExecution:
    from app.domain.task_lifecycle.adapters import canonical_execution_state

    return AgentTaskExecution(
        run_id=str(record.run_id),
        task_id=str(record.task_id),
        user_id=str(record.user_id),
        tenant_id=str(record.tenant_id or ""),
        state=cast(ExecutionState, canonical_execution_state(str(record.state))),
        priority=int(record.priority or 100),
        available_at=str(record.available_at or ""),
        lease_owner=str(record.lease_owner or ""),
        lease_expires_at=str(record.lease_expires_at or ""),
        heartbeat_at=str(record.heartbeat_at or ""),
        execution_count=int(record.execution_count or 0),
        recovery_count=int(record.recovery_count or 0),
        requested_by=str(record.requested_by or ""),
        last_error_code=str(record.last_error_code or ""),
        created_at=str(record.created_at or ""),
        updated_at=str(record.updated_at or ""),
        finished_at=str(record.finished_at or ""),
    )


def ensure_execution_schema(repo: Any) -> None:
    if not repo._auto_create:
        return
    with repo._schema_lock:
        with repo._session_scope(read_only=True) as db:
            from sqlalchemy import Engine, Table

            from app.db.bootstrap.orm_tables import _serialized_schema_bind
            from app.db.db_base import Base
            from app.db.models.agent import AgentTaskExecutionRecord
            from app.db.models.task_lifecycle import (
                TaskLifecycleIdempotency,
                TaskLifecycleRecord,
            )

            bind = db.get_bind()
            if repo._schema_ready and repo._schema_bind is bind:
                return
            with _serialized_schema_bind(bind) as schema_bind:
                Base.metadata.create_all(
                    bind=schema_bind,
                    tables=[
                        cast("Table", AgentTaskExecutionRecord.__table__),
                        cast("Table", TaskLifecycleRecord.__table__),
                        cast("Table", TaskLifecycleIdempotency.__table__),
                    ],
                    checkfirst=True,
                )
            repo._schema_bind = bind
        repo._schema_ready = isinstance(bind, Engine)


__all__ = [
    "AgentTaskExecution",
    "ExecutionState",
    "TaskExecutionRepository",
    "dispatched_run_state",
    "ensure_execution_schema",
    "record_to_execution",
    "xiaox_queue_outcome",
]

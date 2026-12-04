"""Durable background queue and renewable execution leases for Agent tasks."""

from __future__ import annotations

import copy
import logging
import random
import threading
from datetime import datetime
from typing import TYPE_CHECKING, cast
from weakref import WeakSet

from app.application.agent_orchestrator.run_models import AgentRun, utc_now_iso
from app.application.agent_orchestrator.task_models import tenant_id_of_run
from app.utils.operational_errors import RECOVERABLE_ERRORS

logger = logging.getLogger(__name__)

from app.application.agent_orchestrator.task_execution_models import (
    AgentTaskExecution,
    ExecutionState,
    TaskExecutionRepository,
    _approval_timeout_run,
    _deadline,
    _same_execution_run,
    _task_id_of,
)
from app.application.agent_orchestrator.task_execution_sql_repository import (
    SQLAlchemyTaskExecutionRepository,
)
from app.domain.task_lifecycle.adapters import APPROVAL_STATES, LEASED_STATES

if TYPE_CHECKING:
    from app.application.agent_orchestrator.run_repository import AgentRunRepository


_LOCAL_EXECUTION_QUEUES: WeakSet[InMemoryTaskExecutionRepository] = WeakSet()
_LOCAL_EXECUTION_QUEUES_LOCK = threading.Lock()


class InMemoryTaskExecutionRepository:
    def __init__(
        self,
        *,
        jitter_ratio: float = 0.2,
        approval_timeout_seconds: float = 86400.0,
        rng: random.Random | None = None,
        run_repository: AgentRunRepository | None = None,
    ) -> None:
        self._rows: dict[str, AgentTaskExecution] = {}
        self._lock = threading.RLock()
        self._jitter_ratio = jitter_ratio
        self._approval_timeout_seconds = approval_timeout_seconds
        self._rng = rng or random.Random()
        self._run_repository = run_repository
        from app.domain.task_lifecycle.control import MemoryBook

        self._book = MemoryBook()
        with _LOCAL_EXECUTION_QUEUES_LOCK:
            _LOCAL_EXECUTION_QUEUES.add(self)

    def enqueue(
        self,
        run: AgentRun,
        *,
        requested_by: str = "",
        priority: int = 100,
        idempotency_key: str = "",
        fingerprint: str = "",
    ) -> AgentTaskExecution:
        now = utc_now_iso()
        with self._lock:
            if idempotency_key:
                prior = self._book.claim_key(
                    "agent",
                    tenant_id_of_run(run),
                    idempotency_key,
                    fingerprint or run.message,
                    run.run_id,
                )
                if prior and prior in self._rows:
                    return copy.deepcopy(self._rows[prior])
            row = self._rows.get(run.run_id)
            previous = row.state if row is not None else "created"
            if row is None:
                row = AgentTaskExecution(
                    run_id=run.run_id,
                    task_id=_task_id_of(run),
                    user_id=run.user_id,
                    tenant_id=tenant_id_of_run(run),
                    created_at=now,
                )
            from app.application.agent_orchestrator.run_lifecycle import safe_continuation_error
            from app.domain.task_lifecycle.adapters import execution_requeue_allowed

            recovery = run.metadata.get("recovery") or {}
            retryable = (
                run.status == "queued"
                and recovery.get("state") == "safe_checkpoint_resume"
                and recovery.get("reason") == "explicit_retry"
                and not safe_continuation_error(run)
                and not self._book.get("agent", row.tenant_id, row.run_id).get("effects")
            )
            if row.state not in LEASED_STATES and not execution_requeue_allowed(
                row.state, retryable=retryable
            ):
                return copy.deepcopy(row)
            if row.state not in LEASED_STATES:
                row.state = "queued"
                row.lease_owner = ""
                row.lease_expires_at = ""
                row.heartbeat_at = ""
                row.finished_at = ""
            row.priority = int(priority)
            row.available_at = now
            row.requested_by = str(requested_by or "")
            row.last_error_code = ""
            row.updated_at = now
            if previous != row.state:
                from app.domain.task_lifecycle.control import remember

                body = self._book.get("agent", row.tenant_id, row.run_id)
                remember(
                    body,
                    at=now,
                    source=previous,
                    target=row.state,
                    code="task_enqueued",
                    actor=str(requested_by or ""),
                )
                self._book.put("agent", row.tenant_id, row.run_id, body)
            self._rows[row.run_id] = copy.deepcopy(row)
            return copy.deepcopy(row)

    def get(self, run_id: str) -> AgentTaskExecution | None:
        with self._lock:
            row = self._rows.get(str(run_id or ""))
            return copy.deepcopy(row) if row is not None else None

    def list_for_run_ids(self, run_ids: list[str]) -> dict[str, AgentTaskExecution]:
        wanted = {str(run_id or "") for run_id in run_ids if str(run_id or "")}
        with self._lock:
            return {
                run_id: copy.deepcopy(row) for run_id, row in self._rows.items() if run_id in wanted
            }

    def enqueue_waiting_approval(
        self,
        run: AgentRun,
        *,
        requested_by: str = "",
        priority: int = 100,
        approver: str = "",
    ) -> AgentTaskExecution:
        """Queue then park before any other worker can observe the queued row."""
        with self._lock:
            self.enqueue(run, requested_by=requested_by, priority=priority)
            parked = self.request_approval(run.run_id, approver or run.user_id)
            if parked is None:
                raise RuntimeError("审批队列行未能持久化")
            return parked

    def claim(
        self,
        owner_id: str,
        *,
        lease_seconds: float,
        now: str | None = None,
        run_id: str | None = None,
        tenant_id: str | None = None,
    ) -> AgentTaskExecution | None:
        current = str(now or utc_now_iso())
        wanted = str(run_id or "")
        with self._lock:
            from app.domain.task_lifecycle.machine import DEFAULT_MAX_ATTEMPTS

            self._expire_approvals_locked(current)
            eligible = [
                row
                for row in self._rows.values()
                if (not wanted or row.run_id == wanted)
                and (tenant_id is None or row.tenant_id == str(tenant_id))
                and row.available_at <= current
                and (
                    row.state == "queued"
                    or (
                        row.state in LEASED_STATES
                        and bool(row.lease_expires_at)
                        and row.lease_expires_at <= current
                    )
                )
            ]
            if not eligible:
                return None
            eligible.sort(
                key=lambda row: (row.priority, row.available_at, row.created_at, row.run_id)
            )
            for row in eligible:
                recovered = row.state in LEASED_STATES
                previous = row.state
                body = self._book.get("agent", row.tenant_id, row.run_id)
                if recovered and body.get("effects"):
                    self._stop_locked(row, current, "unknown", "needs_verification", owner_id)
                    continue
                if recovered and row.execution_count + 1 > DEFAULT_MAX_ATTEMPTS:
                    self._stop_locked(row, current, "failed", "retries_exhausted", owner_id)
                    continue
                row.state = "running"
                row.lease_owner = str(owner_id or "")
                row.lease_expires_at = _deadline(current, lease_seconds)
                row.heartbeat_at = current
                row.execution_count += 1
                row.recovery_count += int(recovered)
                row.updated_at = current
                from app.domain.task_lifecycle.control import remember

                remember(
                    body,
                    at=current,
                    source=previous,
                    target="running",
                    code="worker_reclaimed" if recovered else "worker_claimed",
                    actor=owner_id,
                )
                body["history"][-1]["execution_count"] = row.execution_count
                self._book.put("agent", row.tenant_id, row.run_id, body)
                self._rows[row.run_id] = copy.deepcopy(row)
                return copy.deepcopy(row)
            return None

    def heartbeat(
        self,
        run_id: str,
        owner_id: str,
        *,
        execution_count: int,
        lease_seconds: float,
        now: str | None = None,
    ) -> bool:
        current = str(now or utc_now_iso())
        with self._lock:
            row = self._rows.get(str(run_id or ""))
            if (
                row is None
                or row.state not in LEASED_STATES
                or not owner_id
                or row.lease_owner != owner_id
                or type(execution_count) is not int
                or execution_count < 1
                or row.execution_count != execution_count
                or not row.lease_expires_at
                or row.lease_expires_at <= current
            ):
                return False
            row.heartbeat_at = current
            row.lease_expires_at = _deadline(current, lease_seconds)
            row.updated_at = current
            return True

    def finish(
        self,
        run_id: str,
        owner_id: str,
        state: str,
        *,
        execution_count: int,
        error_code: str = "",
    ) -> AgentTaskExecution | None:
        with self._lock:
            row = self._rows.get(str(run_id or ""))
            if (
                row is None
                or row.state not in LEASED_STATES
                or not owner_id
                or row.lease_owner != owner_id
                or type(execution_count) is not int
                or execution_count < 1
                or row.execution_count != execution_count
                or not row.lease_expires_at
                or row.lease_expires_at <= utc_now_iso()
            ):
                return None
            return self._transition_locked(row, state, error_code=error_code)

    def transition(
        self,
        run_id: str,
        state: str,
        *,
        error_code: str = "",
    ) -> AgentTaskExecution | None:
        with self._lock:
            row = self._rows.get(str(run_id or ""))
            if row is None:
                return None
            return self._transition_locked(row, state, error_code=error_code)

    def _transition_locked(
        self,
        row: AgentTaskExecution,
        state: str,
        *,
        error_code: str,
    ) -> AgentTaskExecution | None:
        from app.domain.task_lifecycle.adapters import (
            canonical_execution_state,
            execution_transition_allowed,
        )
        from app.domain.task_lifecycle.control import jittered_delay, remember, settle_target

        requested = canonical_execution_state(state)
        if not execution_transition_allowed(row.state, requested):
            return None
        if canonical_execution_state(row.state) == requested:
            return copy.deepcopy(row)
        body = self._book.get("agent", row.tenant_id, row.run_id)
        visible, error_code = settle_target(
            state,
            error_code,
            row.execution_count,
            open_effects=bool(body.get("effects")),
        )
        now = utc_now_iso()
        if visible == "queued" and canonical_execution_state(state) == "failed":
            delay = jittered_delay(
                row.execution_count, jitter_ratio=self._jitter_ratio, rng=self._rng
            )
            previous = row.state
            row.state = "queued"
            row.available_at = _deadline(now, delay)
            row.lease_owner = ""
            row.lease_expires_at = ""
            row.heartbeat_at = ""
            row.finished_at = ""
            row.last_error_code = str(error_code or "")[:64]
            row.updated_at = now
            body["effects"] = []
            body["available_at"] = row.available_at
            remember(
                body,
                at=now,
                source=previous,
                target="queued",
                code=str(error_code or ""),
                actor="",
            )
            self._book.put("agent", row.tenant_id, row.run_id, body)
            self._rows[row.run_id] = copy.deepcopy(row)
            return copy.deepcopy(row)
        previous = row.state
        row.state = cast(ExecutionState, visible)
        row.lease_owner = ""
        row.lease_expires_at = ""
        row.heartbeat_at = ""
        row.last_error_code = str(error_code or "")[:64]
        row.updated_at = now
        if visible in {"succeeded", "failed", "timed_out", "cancelled", "rejected"}:
            row.finished_at = now
        if error_code != "needs_verification":
            body["effects"] = []
        if visible in APPROVAL_STATES:
            body["approver"] = body.get("approver") or row.user_id
            body["approval_requested_at"] = now
        remember(
            body,
            at=now,
            source=previous,
            target=visible,
            code=str(error_code or ""),
            actor="",
        )
        self._book.put("agent", row.tenant_id, row.run_id, body)
        self._rows[row.run_id] = copy.deepcopy(row)
        return copy.deepcopy(row)

    def mark_open_effect(
        self, run_id: str, effect_id: str = "dispatch", *, owner_id: str, execution_count: int
    ) -> bool:
        with self._lock:
            row = self._rows.get(str(run_id or ""))
            if row is None or row.state not in LEASED_STATES:
                return False
            if (
                not owner_id
                or row.lease_owner != owner_id
                or type(execution_count) is not int
                or execution_count < 1
                or row.execution_count != execution_count
                or not row.lease_expires_at
                or row.lease_expires_at <= utc_now_iso()
            ):
                return False
            body = self._book.get("agent", row.tenant_id, row.run_id)
            effects = set(body.get("effects") or [])
            effects.add(str(effect_id or "dispatch"))
            body["effects"] = sorted(effects)
            self._book.put("agent", row.tenant_id, row.run_id, body)
            row.updated_at = utc_now_iso()
            return True

    def request_approval(self, run_id: str, approver: str) -> AgentTaskExecution | None:
        from app.domain.task_lifecycle.adapters import execution_transition_allowed

        with self._lock:
            row = self._rows.get(str(run_id or ""))
            if row is None or not execution_transition_allowed(row.state, "waiting_approval"):
                return None
            if row.state in APPROVAL_STATES:
                return copy.deepcopy(row)
            body = self._book.get("agent", row.tenant_id, row.run_id)
            body["approver"] = str(approver or "")
            self._book.put("agent", row.tenant_id, row.run_id, body)
            return self._transition_locked(row, "waiting_approval", error_code="approval_requested")

    def resolve_approval(self, run_id: str, decision: str, actor: str) -> AgentTaskExecution | None:
        from app.domain.task_lifecycle.control import TaskLifecycleError, approval_actor_allowed

        with self._lock:
            row = self._rows.get(str(run_id or ""))
            if row is None or row.state not in APPROVAL_STATES:
                return None
            body = self._book.get("agent", row.tenant_id, row.run_id)
            if not approval_actor_allowed(body, actor):
                raise TaskLifecycleError("无权审批该任务")
            target = "queued" if decision == "approve" else "rejected"
            if decision not in {"approve", "reject"}:
                raise TaskLifecycleError("未知审批决定")
            if target == "queued":
                from app.domain.task_lifecycle.adapters import execution_transition_allowed

                if not execution_transition_allowed(row.state, "queued"):
                    return None
                previous = row.state
                now = utc_now_iso()
                row.state = "queued"
                row.available_at = now
                row.lease_owner = ""
                row.lease_expires_at = ""
                row.finished_at = ""
                row.last_error_code = ""
                row.updated_at = now
                from app.domain.task_lifecycle.control import remember

                remember(
                    body, at=now, source=previous, target="queued", code="approved", actor=actor
                )
                self._book.put("agent", row.tenant_id, row.run_id, body)
                self._rows[row.run_id] = copy.deepcopy(row)
                return copy.deepcopy(row)
            return self._transition_locked(row, target, error_code="approval_rejected")

    def lifecycle(self, run_id: str) -> dict[str, object]:
        with self._lock:
            row = self._rows.get(str(run_id or ""))
            tenant = row.tenant_id if row is not None else ""
            return copy.deepcopy(self._book.get("agent", tenant, str(run_id or "")))

    def _stop_locked(
        self, row: AgentTaskExecution, current: str, state: str, code: str, owner_id: str
    ) -> None:
        from app.domain.task_lifecycle.control import remember

        previous = row.state
        row.state = cast(ExecutionState, state)
        row.lease_owner = ""
        row.lease_expires_at = ""
        row.heartbeat_at = ""
        row.last_error_code = code
        row.finished_at = "" if state == "unknown" else current
        row.updated_at = current
        body = self._book.get("agent", row.tenant_id, row.run_id)
        remember(body, at=current, source=previous, target=state, code=code, actor=owner_id)
        body["history"][-1]["execution_count"] = row.execution_count
        self._book.put("agent", row.tenant_id, row.run_id, body)
        self._rows[row.run_id] = copy.deepcopy(row)

    def _expire_approvals_locked(self, current: str) -> None:
        from app.domain.task_lifecycle.control import remember

        moment = datetime.fromisoformat(current.replace("Z", "+00:00"))
        for row in list(self._rows.values()):
            if row.state not in APPROVAL_STATES:
                continue
            body = self._book.get("agent", row.tenant_id, row.run_id)
            started = str(body.get("approval_requested_at") or row.updated_at or "")
            if not started:
                continue
            age = (moment - datetime.fromisoformat(started.replace("Z", "+00:00"))).total_seconds()
            if age < self._approval_timeout_seconds:
                continue
            run = self._run_repository.get(row.run_id) if self._run_repository is not None else None
            if (
                _same_execution_run(run, row)
                and run is not None
                and run.metadata.get("runtime_type") == "xiaox"
            ):
                continue
            updated = _approval_timeout_run(run, row, current=current, requested_at=started)
            if updated is not None and run is not None and self._run_repository is not None:
                if not self._run_repository.save_if_unchanged(updated, run):
                    continue
            previous = row.state
            row.state = "rejected"
            row.last_error_code = "approval_timeout"
            row.finished_at = current
            row.updated_at = current
            remember(
                body,
                at=current,
                source=previous,
                target="rejected",
                code="approval_timeout",
                actor="",
            )
            self._book.put("agent", row.tenant_id, row.run_id, body)
            self._rows[row.run_id] = copy.deepcopy(row)

    def clear(self) -> None:
        with self._lock:
            self._rows.clear()


_task_execution_repository: TaskExecutionRepository | None = None


def locate_task_execution(
    run_id: str, *, fallback_id: str = ""
) -> tuple[TaskExecutionRepository | None, AgentTaskExecution | None]:
    """Use the worker's bound queue, or the configured queue outside a worker."""
    wanted = str(run_id or "")
    if not wanted:
        return None, None
    candidates = tuple(dict.fromkeys(item for item in (wanted, str(fallback_id or "")) if item))
    from app.application.agent_orchestrator.task_dispatcher import (
        current_worker_execution_repository,
    )

    repository = current_worker_execution_repository()
    if repository is None:
        repository = get_task_execution_repository()
    for candidate in candidates:
        row = repository.get(candidate)
        if row is not None:
            return repository, row
    return None, None


def find_unbound_local_execution(
    run_id: str, task_id: str
) -> tuple[InMemoryTaskExecutionRepository | None, AgentTaskExecution | None]:
    """Identify local lifecycle records that cannot authorize writes outside their queue."""
    from app.application.agent_orchestrator.task_dispatcher import (
        current_worker_execution_repository,
    )

    if current_worker_execution_repository() is not None:
        return None, None
    with _LOCAL_EXECUTION_QUEUES_LOCK:
        queues = tuple(_LOCAL_EXECUTION_QUEUES)
    for candidate in dict.fromkeys((run_id, task_id)):
        for repository in queues:
            if row := repository.get(candidate):
                return repository, row
    return None, None


def get_task_execution_repository() -> TaskExecutionRepository:
    from app.application.agent_orchestrator.run_repository import (
        agent_memory_mode_enabled,
        get_agent_run_repository,
    )

    global _task_execution_repository
    if _task_execution_repository is None:
        if agent_memory_mode_enabled():
            _task_execution_repository = InMemoryTaskExecutionRepository(
                run_repository=get_agent_run_repository()
            )
        else:
            try:
                repository = SQLAlchemyTaskExecutionRepository()
                repository.get("")
            except RECOVERABLE_ERRORS as exc:
                raise RuntimeError("durable task execution queue unavailable") from exc
            _task_execution_repository = repository
    return _task_execution_repository


def set_task_execution_repository_for_tests(
    repository: TaskExecutionRepository | None,
) -> None:
    global _task_execution_repository
    _task_execution_repository = repository


__all__ = [
    "AgentTaskExecution",
    "ExecutionState",
    "InMemoryTaskExecutionRepository",
    "SQLAlchemyTaskExecutionRepository",
    "TaskExecutionRepository",
    "get_task_execution_repository",
    "set_task_execution_repository_for_tests",
]

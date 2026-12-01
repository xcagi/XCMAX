"""SQLAlchemy implementation of the durable Agent task execution queue."""

from __future__ import annotations

import random
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime
from typing import Any, cast

from sqlalchemy import Table, and_, or_
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from app.application.agent_orchestrator.run_models import AgentRun, utc_now_iso
from app.application.agent_orchestrator.task_execution_models import (
    AgentTaskExecution,
    ExecutionState,
    _approval_timeout_run,
    _deadline,
    _same_execution_run,
    _task_id_of,
)
from app.application.agent_orchestrator.task_models import tenant_id_of_run
from app.domain.task_lifecycle.adapters import (
    APPROVAL_STATES,
    LEASED_STATES,
    WAITING_STATES,
    canonical_execution_state,
)
from app.utils.operational_errors import RECOVERABLE_ERRORS


def expire_sql_approvals(db: Session, book: Any, current: str, *, timeout_seconds: float) -> None:
    from sqlalchemy import inspect

    from app.application.agent_orchestrator.run_record_mapping import _record_to_run
    from app.application.agent_orchestrator.run_sql_repository import (
        SQLAlchemyAgentRunRepository,
    )
    from app.db.models.agent import AgentRunRecord, AgentTaskExecutionRecord
    from app.domain.task_lifecycle.control import remember

    moment = datetime.fromisoformat(current.replace("Z", "+00:00"))
    has_runs: bool | None = None
    rows = (
        db.query(AgentTaskExecutionRecord)
        .filter(AgentTaskExecutionRecord.state.in_(tuple(APPROVAL_STATES)))
        .all()
    )
    connection = db.connection()
    if connection.dialect.name == "sqlite" and not getattr(
        connection.connection.driver_connection, "in_transaction", False
    ):
        # Keep the candidate snapshot unlocked so concurrent approval can
        # commit. Own the outer write transaction before SAVEPOINT to avoid
        # releasing the first savepoint committing the expiry early.
        connection.exec_driver_sql("BEGIN IMMEDIATE")
    for record in rows:
        body = book.get("agent", str(record.tenant_id or ""), str(record.run_id))
        started = str(body.get("approval_requested_at") or record.updated_at or "")
        if not started:
            continue
        age = (moment - datetime.fromisoformat(started.replace("Z", "+00:00"))).total_seconds()
        if age < timeout_seconds:
            continue
        # Xiaox parents park on delegated receipts, clarification or a
        # paused turn. Their child approval owns the human deadline. Read
        # the original run so rows persisted before this fix are safe too.
        # A standalone queue can exist before run storage is provisioned.
        if has_runs is None:
            has_runs = inspect(db.connection()).has_table(AgentRunRecord.__tablename__)
        # Approval commits lock run before queue. Keep that order here too;
        # the conditional queue write below fences this unlocked candidate.
        saved = (
            db.query(AgentRunRecord).filter_by(run_id=record.run_id).with_for_update().one_or_none()
            if has_runs
            else None
        )
        parent = _record_to_run(saved) if saved is not None else None
        if (
            _same_execution_run(parent, record)
            and parent is not None
            and parent.metadata.get("runtime_type") == "xiaox"
        ):
            continue
        updated = _approval_timeout_run(parent, record, current=current, requested_at=started)
        previous = str(record.state)
        # SQLite ignores FOR UPDATE. The expired snapshot must win a
        # conditional write before it can reject or replace lifecycle data.
        with db.begin_nested() as expiry:
            if (
                db.query(AgentTaskExecutionRecord)
                .filter(
                    AgentTaskExecutionRecord.run_id == record.run_id,
                    AgentTaskExecutionRecord.task_id == record.task_id,
                    AgentTaskExecutionRecord.user_id == record.user_id,
                    AgentTaskExecutionRecord.tenant_id == record.tenant_id,
                    AgentTaskExecutionRecord.state == previous,
                    AgentTaskExecutionRecord.execution_count == record.execution_count,
                    AgentTaskExecutionRecord.updated_at == record.updated_at,
                    AgentTaskExecutionRecord.lease_owner == record.lease_owner,
                    AgentTaskExecutionRecord.lease_expires_at == record.lease_expires_at,
                )
                .update(
                    {
                        AgentTaskExecutionRecord.state: "rejected",
                        AgentTaskExecutionRecord.last_error_code: "approval_timeout",
                        AgentTaskExecutionRecord.finished_at: current,
                        AgentTaskExecutionRecord.updated_at: current,
                    },
                    synchronize_session=False,
                )
                != 1
            ):
                continue
            if updated is not None and parent is not None:
                runs = SQLAlchemyAgentRunRepository(auto_create=False)
                if not runs.save_if_unchanged_in_session(db, updated, parent):
                    expiry.rollback()
                    continue
            body = book.get("agent", str(record.tenant_id or ""), str(record.run_id))
            remember(
                body,
                at=current,
                source=previous,
                target="rejected",
                code="approval_timeout",
                actor="",
            )
            book.put("agent", str(record.tenant_id or ""), str(record.run_id), body)


class SQLAlchemyTaskExecutionRepository:
    def __init__(
        self,
        *,
        session_factory: Callable[[], Session] | None = None,
        auto_create: bool = True,
        jitter_ratio: float = 0.2,
        approval_timeout_seconds: float = 86400.0,
        rng: random.Random | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._auto_create = auto_create
        self._jitter_ratio = jitter_ratio
        self._approval_timeout_seconds = approval_timeout_seconds
        self._rng = rng or random.Random()
        self._schema_ready = False
        self._schema_bind: object | None = None
        self._schema_lock = threading.RLock()

    def enqueue(
        self,
        run: AgentRun,
        *,
        requested_by: str = "",
        priority: int = 100,
        idempotency_key: str = "",
        fingerprint: str = "",
    ) -> AgentTaskExecution:
        self._ensure_schema()
        prior = ""
        with self._session_scope() as db:
            if idempotency_key:
                from app.domain.task_lifecycle.control import SessionBook

                prior = SessionBook(db).claim_key(
                    "agent",
                    tenant_id_of_run(run),
                    idempotency_key,
                    fingerprint or run.message,
                    run.run_id,
                )
            if not prior:
                self.enqueue_in_session(db, run, requested_by=requested_by, priority=priority)
        return cast(AgentTaskExecution, self.get(prior or run.run_id))

    def enqueue_in_session(
        self,
        db: Session,
        run: AgentRun,
        *,
        requested_by: str = "",
        priority: int = 100,
        retryable: bool = False,
        require_new: bool = False,
    ) -> None:
        """Stage queue state in the caller's transaction; never publish it early."""
        now = utc_now_iso()
        from app.db.models.agent import AgentTaskExecutionRecord

        record = db.get(AgentTaskExecutionRecord, run.run_id)
        if require_new and record is not None:
            from app.domain.task_lifecycle.control import TaskLifecycleError

            raise TaskLifecycleError("原任务已存在执行队列，不能作为首次入队")
        previous = str(record.state) if record is not None else "created"
        if record is None:
            record = AgentTaskExecutionRecord(
                run_id=run.run_id,
                task_id=_task_id_of(run),
                user_id=run.user_id,
                tenant_id=tenant_id_of_run(run),
                state="queued",
                priority=int(priority),
                available_at=now,
                created_at=now,
                updated_at=now,
            )
            db.add(record)
        else:
            from app.domain.task_lifecycle.adapters import execution_requeue_allowed

            if record.state not in LEASED_STATES and not execution_requeue_allowed(
                str(record.state), retryable=retryable
            ):
                return
            if record.state not in LEASED_STATES:
                record.state = "queued"
                record.lease_owner = None
                record.lease_expires_at = None
                record.heartbeat_at = None
                record.finished_at = None
        record.priority = int(priority)
        record.available_at = now
        record.requested_by = str(requested_by or "") or None
        record.last_error_code = None
        record.updated_at = now
        if previous != record.state:
            from app.domain.task_lifecycle.control import SessionBook, remember

            book = SessionBook(db)
            tenant = str(record.tenant_id or "")
            body = book.get("agent", tenant, run.run_id)
            remember(
                body,
                at=now,
                source=previous,
                target=str(record.state),
                code="task_enqueued",
                actor=str(requested_by or ""),
            )
            book.put("agent", tenant, run.run_id, body)
        if require_new:
            # Arbitrate the absent row before the caller locks the parent run.
            # A concurrent insert must fail this transaction, never become a requeue.
            db.flush()

    def get(self, run_id: str) -> AgentTaskExecution | None:
        self._ensure_schema()
        with self._session_scope(read_only=True) as db:
            from app.db.models.agent import AgentTaskExecutionRecord

            record = db.get(AgentTaskExecutionRecord, str(run_id or ""))
            return self._to_model(record) if record is not None else None

    def list_for_run_ids(self, run_ids: list[str]) -> dict[str, AgentTaskExecution]:
        self._ensure_schema()
        wanted = sorted({str(run_id or "") for run_id in run_ids if str(run_id or "")})
        if not wanted:
            return {}
        with self._session_scope(read_only=True) as db:
            from app.db.models.agent import AgentTaskExecutionRecord

            records = (
                db.query(AgentTaskExecutionRecord)
                .filter(AgentTaskExecutionRecord.run_id.in_(wanted))
                .all()
            )
            return {str(record.run_id): self._to_model(record) for record in records}

    def enqueue_waiting_approval(
        self,
        run: AgentRun,
        *,
        requested_by: str = "",
        priority: int = 100,
        approver: str = "",
    ) -> AgentTaskExecution:
        """Insert a queued row and park it for approval in one commit.

        Other workers never observe a claimable ``queued`` row. The lifecycle
        history still records ``queued → waiting_approval``.
        """
        self._ensure_schema()
        with self._session_scope() as db:
            self.enqueue_waiting_approval_in_session(
                db, run, requested_by=requested_by, priority=priority, approver=approver
            )
        stored = self.get(run.run_id)
        if stored is None:
            raise RuntimeError("审批队列行未能持久化")
        return stored

    def enqueue_waiting_approval_in_session(
        self,
        db: Session,
        run: AgentRun,
        *,
        requested_by: str = "",
        priority: int = 100,
        approver: str = "",
    ) -> None:
        """Park the original run in the caller's admission transaction."""
        now = utc_now_iso()
        self.enqueue_in_session(db, run, requested_by=requested_by, priority=priority)
        db.flush()
        from app.db.models.agent import AgentTaskExecutionRecord
        from app.domain.task_lifecycle.adapters import execution_transition_allowed
        from app.domain.task_lifecycle.control import SessionBook, remember

        record = db.get(AgentTaskExecutionRecord, run.run_id)
        if record is not None and str(record.state) == "queued":
            if not execution_transition_allowed("queued", "waiting_approval"):
                raise RuntimeError("队列不能从 queued 进入 waiting_approval")
            book = SessionBook(db)
            tenant = str(record.tenant_id or "")
            body = book.get("agent", tenant, run.run_id)
            body["approver"] = str(approver or record.user_id or "")
            body["approval_requested_at"] = now
            remember(
                body,
                at=now,
                source="queued",
                target="waiting_approval",
                code="approval_required",
                actor=str(approver or ""),
            )
            book.put("agent", tenant, run.run_id, body)
            record.state = "waiting_approval"
            record.lease_owner = None
            record.lease_expires_at = None
            record.heartbeat_at = None
            record.updated_at = now

    def claim(
        self,
        owner_id: str,
        *,
        lease_seconds: float,
        now: str | None = None,
        run_id: str | None = None,
        tenant_id: str | None = None,
    ) -> AgentTaskExecution | None:
        self._ensure_schema()
        current = str(now or utc_now_iso())
        expires = _deadline(current, lease_seconds)
        from app.application.agent_orchestrator.subtask_contract_migration import (
            block_unmigrated_candidate,
            migrate_queued_subtasks,
        )

        migration_denials = migrate_queued_subtasks(
            self, run_id=run_id, tenant_id=tenant_id, now=current
        )
        with self._session_scope() as db:
            from sqlalchemy import inspect

            from app.db.models.agent import AgentRunRecord, AgentTaskExecutionRecord

            has_runs = inspect(db.connection()).has_table(AgentRunRecord.__tablename__)

            eligible = or_(
                AgentTaskExecutionRecord.state == "queued",
                and_(
                    AgentTaskExecutionRecord.state.in_(tuple(LEASED_STATES)),
                    AgentTaskExecutionRecord.lease_expires_at.is_not(None),
                    AgentTaskExecutionRecord.lease_expires_at <= current,
                ),
            )
            candidate_filter = [AgentTaskExecutionRecord.available_at <= current, eligible]
            wanted = str(run_id or "")
            if wanted:
                candidate_filter.append(AgentTaskExecutionRecord.run_id == wanted)
            if tenant_id is not None:
                candidate_filter.append(AgentTaskExecutionRecord.tenant_id == str(tenant_id))
            candidates = (
                db.query(AgentTaskExecutionRecord)
                .filter(*candidate_filter)
                .order_by(
                    AgentTaskExecutionRecord.priority.asc(),
                    AgentTaskExecutionRecord.available_at.asc(),
                    AgentTaskExecutionRecord.created_at.asc(),
                    AgentTaskExecutionRecord.run_id.asc(),
                )
                .limit(8)
                .all()
            )
            from app.domain.task_lifecycle.control import SessionBook, remember

            book = SessionBook(db)
            self._expire_approvals(db, book, current)
            for candidate in candidates:
                if (
                    candidate.state == "queued"
                    and has_runs
                    and block_unmigrated_candidate(
                        db,
                        self,
                        candidate,
                        book,
                        migration_denials,
                        current=current,
                        owner_id=owner_id,
                    )
                ):
                    continue
                recovered = candidate.state in LEASED_STATES
                previous = str(candidate.state)
                from app.domain.task_lifecycle.machine import DEFAULT_MAX_ATTEMPTS

                effects: list[Any] = []
                ownership_mismatch = False
                if recovered:
                    # Fence the expired observation before either settling receipts
                    # or failing the row. Another worker may already own a new lease.
                    fenced = (
                        db.query(AgentTaskExecutionRecord)
                        .filter(
                            AgentTaskExecutionRecord.run_id == candidate.run_id,
                            AgentTaskExecutionRecord.state == candidate.state,
                            AgentTaskExecutionRecord.execution_count == candidate.execution_count,
                            AgentTaskExecutionRecord.lease_owner == candidate.lease_owner,
                            eligible,
                        )
                        .update(
                            {AgentTaskExecutionRecord.updated_at: candidate.updated_at},
                            synchronize_session=False,
                        )
                    )
                    if fenced != 1:
                        continue
                    from app.application.agent_orchestrator.budget import observe_queue_time

                    ownership_mismatch = observe_queue_time(db, candidate, now=current)
                    effects = list(
                        book.get(
                            "agent", str(candidate.tenant_id or ""), str(candidate.run_id)
                        ).get("effects")
                        or []
                    )
                    if effects:
                        import json

                        from app.application.agent_orchestrator.elt_checkpoint_recovery import (
                            checkpoint_step,
                        )
                        from app.application.agent_orchestrator.resume_transaction import (
                            unresolved_effects,
                        )
                        from app.application.agent_orchestrator.run_models import (
                            agent_run_from_dict,
                        )
                        from app.db.models.agent import AgentRunRecord

                        saved = db.get(AgentRunRecord, candidate.run_id)
                        if saved is not None:
                            run = agent_run_from_dict(json.loads(saved.payload_json))
                            effects = unresolved_effects(
                                db,
                                run,
                                clear_confirmed=True,
                            )
                            approved = checkpoint_step(run)
                            if approved is not None and set(effects) <= {approved.step_id}:
                                # Let only the exact native router reconcile. The
                                # stored effect remains open until a final receipt.
                                effects = []
                needs_verification = bool(effects) or ownership_mismatch
                exhausted = int(candidate.execution_count or 0) + 1 > DEFAULT_MAX_ATTEMPTS
                if recovered and (needs_verification or exhausted):
                    target = "unknown" if needs_verification else "failed"
                    code = "needs_verification" if needs_verification else "retries_exhausted"
                    db.query(AgentTaskExecutionRecord).filter(
                        AgentTaskExecutionRecord.run_id == candidate.run_id,
                        AgentTaskExecutionRecord.state.in_(tuple(LEASED_STATES)),
                    ).update(
                        {
                            AgentTaskExecutionRecord.state: target,
                            AgentTaskExecutionRecord.lease_owner: None,
                            AgentTaskExecutionRecord.lease_expires_at: None,
                            AgentTaskExecutionRecord.heartbeat_at: None,
                            AgentTaskExecutionRecord.last_error_code: code,
                            AgentTaskExecutionRecord.finished_at: (
                                None if needs_verification else current
                            ),
                            AgentTaskExecutionRecord.updated_at: current,
                        },
                        synchronize_session=False,
                    )
                    body = book.get("agent", str(candidate.tenant_id or ""), candidate.run_id)
                    remember(
                        body,
                        at=current,
                        source=previous,
                        target=target,
                        code=code,
                        actor=str(owner_id or ""),
                    )
                    body["history"][-1]["execution_count"] = int(candidate.execution_count or 0)
                    book.put("agent", str(candidate.tenant_id or ""), candidate.run_id, body)
                    continue
                updated = (
                    db.query(AgentTaskExecutionRecord)
                    .filter(
                        AgentTaskExecutionRecord.run_id == candidate.run_id,
                        AgentTaskExecutionRecord.available_at <= current,
                        eligible,
                    )
                    .update(
                        {
                            AgentTaskExecutionRecord.state: "running",
                            AgentTaskExecutionRecord.lease_owner: str(owner_id or ""),
                            AgentTaskExecutionRecord.lease_expires_at: expires,
                            AgentTaskExecutionRecord.heartbeat_at: current,
                            AgentTaskExecutionRecord.execution_count: (
                                AgentTaskExecutionRecord.execution_count + 1
                            ),
                            AgentTaskExecutionRecord.recovery_count: (
                                AgentTaskExecutionRecord.recovery_count + int(recovered)
                            ),
                            AgentTaskExecutionRecord.updated_at: current,
                        },
                        synchronize_session=False,
                    )
                )
                if updated != 1:
                    continue
                db.flush()
                record = db.get(AgentTaskExecutionRecord, candidate.run_id)
                if record is not None:
                    db.refresh(record)
                    body = book.get("agent", str(record.tenant_id or ""), record.run_id)
                    remember(
                        body,
                        at=current,
                        source=previous,
                        target="running",
                        code="worker_reclaimed" if recovered else "worker_claimed",
                        actor=str(owner_id or ""),
                    )
                    body["history"][-1]["execution_count"] = int(record.execution_count)
                    book.put("agent", str(record.tenant_id or ""), record.run_id, body)
                    return self._to_model(record)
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
        if not owner_id or type(execution_count) is not int or execution_count < 1:
            return False
        self._ensure_schema()
        current = str(now or utc_now_iso())
        with self._session_scope() as db:
            from app.db.models.agent import AgentTaskExecutionRecord

            updated = (
                db.query(AgentTaskExecutionRecord)
                .filter(
                    AgentTaskExecutionRecord.run_id == str(run_id or ""),
                    AgentTaskExecutionRecord.state.in_(tuple(LEASED_STATES)),
                    AgentTaskExecutionRecord.lease_owner == str(owner_id or ""),
                    AgentTaskExecutionRecord.execution_count == execution_count,
                    AgentTaskExecutionRecord.lease_expires_at > current,
                )
                .update(
                    {
                        AgentTaskExecutionRecord.heartbeat_at: current,
                        AgentTaskExecutionRecord.lease_expires_at: _deadline(
                            current, lease_seconds
                        ),
                        AgentTaskExecutionRecord.updated_at: current,
                    },
                    synchronize_session=False,
                )
            )
            return updated == 1

    def finish(
        self,
        run_id: str,
        owner_id: str,
        state: str,
        *,
        execution_count: int,
        error_code: str = "",
    ) -> AgentTaskExecution | None:
        return self._transition(
            run_id,
            state,
            error_code=error_code,
            owner_id=owner_id,
            execution_count=execution_count,
            require_claim=True,
        )

    def transition(
        self,
        run_id: str,
        state: str,
        *,
        error_code: str = "",
    ) -> AgentTaskExecution | None:
        return self._transition(run_id, state, error_code=error_code)

    def reconcile_xiaox_receipts(self, run_repository: Any, previous: AgentRun) -> AgentRun | None:
        from app.application.agent_orchestrator.resume_transaction import reconcile_xiaox_receipts

        return reconcile_xiaox_receipts(self, run_repository, previous)

    def _transition(
        self,
        run_id: str,
        state: str,
        *,
        error_code: str,
        owner_id: str = "",
        require_claim: bool = False,
        execution_count: int | None = None,
        approver: str | None = None,
        approval_actor: str | None = None,
    ) -> AgentTaskExecution | None:
        if require_claim and (
            not owner_id or type(execution_count) is not int or execution_count < 1
        ):
            return None
        self._ensure_schema()
        now = utc_now_iso()
        with self._session_scope() as db:
            from app.db.models.agent import AgentTaskExecutionRecord
            from app.domain.task_lifecycle.adapters import execution_transition_allowed

            existing = (
                db.query(AgentTaskExecutionRecord)
                .filter(AgentTaskExecutionRecord.run_id == str(run_id or ""))
                .with_for_update()
                .one_or_none()
            )
            from app.domain.task_lifecycle.control import (
                SessionBook,
                TaskLifecycleError,
                approval_actor_allowed,
                jittered_delay,
                remember,
                settle_target,
            )

            if existing is None:
                return None
            if require_claim and (
                existing.state not in LEASED_STATES
                or existing.lease_owner != owner_id
                or existing.execution_count != execution_count
                or not existing.lease_expires_at
                or existing.lease_expires_at <= now
            ):
                return None
            book = SessionBook(db)
            body = book.get("agent", str(existing.tenant_id or ""), str(existing.run_id))
            if approval_actor is not None:
                if existing.state not in APPROVAL_STATES:
                    return None
                if not approval_actor_allowed(body, approval_actor):
                    raise TaskLifecycleError("无权审批该任务")
            requested = canonical_execution_state(state)
            if not execution_transition_allowed(str(existing.state), requested):
                return None
            if canonical_execution_state(str(existing.state)) == requested:
                return self._to_model(existing)
            if require_claim and requested in WAITING_STATES and body.get("effects"):
                from sqlalchemy import inspect

                from app.application.agent_orchestrator.resume_transaction import (
                    unresolved_effects,
                )
                from app.application.agent_orchestrator.run_record_mapping import (
                    _record_to_run,
                )
                from app.application.agent_orchestrator.task_execution_models import (
                    dispatched_run_state,
                )
                from app.db.models.agent import AgentRunRecord

                # Keep the existing queue -> run lock order. Standalone queues
                # may not have run storage, and their effects remain unresolved.
                saved = (
                    db.query(AgentRunRecord)
                    .filter(AgentRunRecord.run_id == existing.run_id)
                    .with_for_update()
                    .one_or_none()
                    if inspect(db.connection()).has_table(AgentRunRecord.__tablename__)
                    else None
                )
                persisted = _record_to_run(saved) if saved is not None else None
                if (
                    saved is not None
                    and persisted is not None
                    and persisted.run_id == existing.run_id
                    and persisted.user_id == saved.user_id == existing.user_id
                    and persisted.status == saved.status
                    and tenant_id_of_run(persisted) == str(existing.tenant_id or "")
                    and persisted.metadata.get("runtime_type") != "xiaox"
                    and dispatched_run_state(persisted)[0] == requested
                ):
                    # Read independently verified original SQL receipts only.
                    # Do not acquire delegated child locks or publish this
                    # reduction before the worker's queue CAS wins below.
                    body["effects"] = unresolved_effects(db, persisted, clear_confirmed=False)
            visible, error_code = settle_target(
                state,
                error_code,
                int(existing.execution_count or 0),
                open_effects=bool(body.get("effects")),
            )
            available_at = None
            if visible == "queued" and str(state) in {"failed", "timed_out"}:
                available_at = _deadline(
                    now,
                    jittered_delay(
                        int(existing.execution_count or 0),
                        jitter_ratio=self._jitter_ratio,
                        rng=self._rng,
                    ),
                )
            previous = str(existing.state)
            remember(
                body,
                at=now,
                source=previous,
                target=visible,
                code=str(error_code or ""),
                actor="",
            )
            if error_code != "needs_verification":
                body["effects"] = []
            if visible in APPROVAL_STATES:
                body["approver"] = (
                    approver
                    if approver is not None
                    else body.get("approver") or str(existing.user_id or "")
                )
                body["approval_requested_at"] = now
            if available_at:
                body["available_at"] = available_at
            query = db.query(AgentTaskExecutionRecord).filter(
                AgentTaskExecutionRecord.run_id == str(run_id or ""),
                AgentTaskExecutionRecord.state == existing.state,
                AgentTaskExecutionRecord.execution_count == existing.execution_count,
                AgentTaskExecutionRecord.updated_at == existing.updated_at,
            )
            if require_claim:
                query = query.filter(
                    AgentTaskExecutionRecord.state.in_(tuple(LEASED_STATES)),
                    AgentTaskExecutionRecord.lease_owner == str(owner_id or ""),
                    AgentTaskExecutionRecord.execution_count == execution_count,
                    AgentTaskExecutionRecord.lease_expires_at > now,
                )
            values: dict[Any, Any] = {
                AgentTaskExecutionRecord.state: visible,
                AgentTaskExecutionRecord.lease_owner: None,
                AgentTaskExecutionRecord.lease_expires_at: None,
                AgentTaskExecutionRecord.heartbeat_at: None,
                AgentTaskExecutionRecord.last_error_code: str(error_code or "")[:64] or None,
                AgentTaskExecutionRecord.updated_at: now,
            }
            if available_at:
                values[AgentTaskExecutionRecord.available_at] = available_at
                values[AgentTaskExecutionRecord.finished_at] = None
            elif visible in {"succeeded", "failed", "timed_out", "cancelled", "rejected"}:
                values[AgentTaskExecutionRecord.finished_at] = now
            # Ownership must be checked by the UPDATE itself. Reading the owner
            # then flushing an ORM object permits an expired worker to overwrite
            # a claim acquired by another process between those two operations.
            if query.update(values, synchronize_session=False) != 1:
                return None
            from app.application.agent_orchestrator.budget import observe_queue_time

            if observe_queue_time(db, existing, now=now, finished=require_claim):
                raise ValueError("queue activity child ownership changed")
            # The lifecycle and open-effect log belong to the winning transition.
            # A rejected/expired worker must not publish lifecycle history or
            # erase the replacement worker's unresolved business effects.
            # A stale owner must not clear receipts even when its row CAS fails.
            book.put("agent", str(existing.tenant_id or ""), str(existing.run_id), body)
        return self.get(run_id)

    def mark_open_effect(
        self, run_id: str, effect_id: str = "dispatch", *, owner_id: str, execution_count: int
    ) -> bool:
        if not owner_id or type(execution_count) is not int or execution_count < 1:
            return False
        self._ensure_schema()
        with self._session_scope() as db:
            from app.db.models.agent import AgentTaskExecutionRecord
            from app.domain.task_lifecycle.control import SessionBook

            now = utc_now_iso()
            query = db.query(AgentTaskExecutionRecord).filter(
                AgentTaskExecutionRecord.run_id == str(run_id or ""),
                AgentTaskExecutionRecord.state.in_(tuple(LEASED_STATES)),
                AgentTaskExecutionRecord.lease_owner == owner_id,
                AgentTaskExecutionRecord.execution_count == execution_count,
                AgentTaskExecutionRecord.lease_expires_at > now,
            )
            if (
                query.update({AgentTaskExecutionRecord.updated_at: now}, synchronize_session=False)
                != 1
            ):
                return False
            record = db.get(AgentTaskExecutionRecord, str(run_id or ""))
            if record is None:
                return False
            book = SessionBook(db)
            body = book.get("agent", str(record.tenant_id or ""), str(record.run_id))
            effects = set(body.get("effects") or [])
            effects.add(str(effect_id or "dispatch"))
            body["effects"] = sorted(effects)
            book.put("agent", str(record.tenant_id or ""), str(record.run_id), body)
            return True

    def request_approval(self, run_id: str, approver: str) -> AgentTaskExecution | None:
        return self._transition(
            run_id,
            "waiting_approval",
            error_code="approval_requested",
            approver=str(approver or ""),
        )

    def resolve_approval(self, run_id: str, decision: str, actor: str) -> AgentTaskExecution | None:
        from app.domain.task_lifecycle.control import TaskLifecycleError

        if decision not in {"approve", "reject"}:
            raise TaskLifecycleError("未知审批决定")
        return self._transition(
            run_id,
            "queued" if decision == "approve" else "rejected",
            error_code="approved" if decision == "approve" else "approval_rejected",
            approval_actor=actor,
        )

    def lifecycle(self, run_id: str) -> dict[str, Any]:
        self._ensure_schema()
        with self._session_scope() as db:
            from app.db.models.agent import AgentTaskExecutionRecord
            from app.domain.task_lifecycle.control import SessionBook

            record = db.get(AgentTaskExecutionRecord, str(run_id or ""))
            tenant = str(record.tenant_id or "") if record is not None else ""
            return SessionBook(db).get("agent", tenant, str(run_id or ""))

    def _expire_approvals(self, db: Session, book: Any, current: str) -> None:
        expire_sql_approvals(db, book, current, timeout_seconds=self._approval_timeout_seconds)

    def clear(self) -> None:
        self._ensure_schema()
        with self._session_scope() as db:
            from app.application.agent_orchestrator.catalog_authority_retention import (
                catalog_retention,
                lock_catalog_cleanup,
            )
            from app.db.models.agent import AgentTaskExecutionRecord

            lock_catalog_cleanup(db)
            retained = catalog_retention(db)
            db.query(AgentTaskExecutionRecord).filter(
                AgentTaskExecutionRecord.run_id.not_in(retained.run_ids)
            ).delete(synchronize_session=False)

    @contextmanager
    def transaction(self, *, read_only: bool = False) -> Iterator[Session]:
        """Own one initialized storage transaction for cross-repository operations.

        The caller may use session-bound writes but must not commit or close the
        session. Successful writes commit once on exit; failures roll back.
        """
        self._ensure_schema()
        with self._session_scope(read_only=read_only) as db:
            yield db

    @contextmanager
    def _session_scope(self, *, read_only: bool = False) -> Iterator[Session]:
        session_factory = self._session_factory
        if session_factory is None:
            from app.db import HostSessionLocal

            # Workers and HTTP requests share one durable control database.
            session_factory = HostSessionLocal
        db = session_factory()
        try:
            yield db
            if not read_only:
                db.commit()
        except RECOVERABLE_ERRORS:
            if not read_only:
                db.rollback()
            raise
        finally:
            db.close()

    def _ensure_schema(self) -> None:
        if not self._auto_create:
            return
        with self._schema_lock:
            with self._session_scope(read_only=True) as db:
                from app.db.bootstrap.orm_tables import _serialized_schema_bind
                from app.db.db_base import Base
                from app.db.models.agent import AgentTaskExecutionRecord
                from app.db.models.task_lifecycle import (
                    TaskLifecycleIdempotency,
                    TaskLifecycleRecord,
                )

                bind = db.get_bind()
                if self._schema_ready and self._schema_bind is bind:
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
                self._schema_bind = bind
            # DDL on a caller-owned Connection can still be rolled back later.
            self._schema_ready = isinstance(bind, Engine)

    @staticmethod
    def _to_model(record) -> AgentTaskExecution:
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


__all__ = ["SQLAlchemyTaskExecutionRepository"]

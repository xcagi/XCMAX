"""Bind coherent state reads and worker writes to the same durable task storage."""

from __future__ import annotations

import copy
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from app.application.agent_orchestrator.run_repository import AgentRunRepository
    from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
    from app.application.agent_orchestrator.task_execution_models import TaskExecutionRepository


class WorkerLeaseLost(RuntimeError):
    pass


class TaskStorageMismatch(ValueError):
    """Run facts and execution claims cannot be read from different stores."""


def assert_shared_task_storage(run_repository: object, execution_repository: object) -> object:
    """Check the current HOST bind; explicit memory adapters remain testable together."""
    from app.application.agent_orchestrator.run_repository import InMemoryAgentRunRepository
    from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
    from app.application.agent_orchestrator.task_execution_repository import (
        InMemoryTaskExecutionRepository,
    )
    from app.application.agent_orchestrator.task_execution_sql_repository import (
        SQLAlchemyTaskExecutionRepository,
    )

    if isinstance(run_repository, ClaimedRunRepository):
        run_repository = run_repository._repository
    if isinstance(run_repository, InMemoryAgentRunRepository) and isinstance(
        execution_repository, InMemoryTaskExecutionRepository
    ):
        return None
    if not isinstance(run_repository, SQLAlchemyAgentRunRepository) or not isinstance(
        execution_repository, SQLAlchemyTaskExecutionRepository
    ):
        raise TaskStorageMismatch("task run and execution queue require matching SQL storage")
    with (
        run_repository.transaction(read_only=True) as runs,
        execution_repository.transaction(read_only=True) as executions,
    ):
        bind = runs.get_bind()
        if bind is not executions.get_bind():
            raise TaskStorageMismatch("task run and execution queue must share the HOST database")
        return bind


@contextmanager
def task_state_snapshot(
    runs: AgentRunRepository,
    queue: TaskExecutionRepository,
    *,
    expected_storage: object | None = None,
) -> Iterator[tuple[AgentRunRepository, TaskExecutionRepository]]:
    """Keep public projections on one committed view, without another state store.

    PostgreSQL READ COMMITTED otherwise changes snapshots between statements;
    sqlite3's legacy transaction mode does not begin a transaction for SELECT.
    The short-lived readers join the owning transaction and never commit it.
    Callers must finish mutations (including receipt reconciliation) beforehand.
    """
    from sqlalchemy.engine import Connection, Engine
    from sqlalchemy.orm import Session, sessionmaker

    from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
    from app.application.agent_orchestrator.task_execution_sql_repository import (
        SQLAlchemyTaskExecutionRepository,
    )

    bind = assert_shared_task_storage(runs, queue)
    if not isinstance(runs, SQLAlchemyAgentRunRepository):
        yield runs, queue
        return
    if not isinstance(queue, SQLAlchemyTaskExecutionRepository):
        raise TaskStorageMismatch("任务和队列必须使用同一数据库")
    if not isinstance(bind, (Engine, Connection)):
        raise TaskStorageMismatch("任务状态需要 SQL 数据库绑定")
    if expected_storage is not None and bind is not expected_storage:
        raise TaskStorageMismatch("任务状态数据库已切换，不能复用旧缓存键")
    # Freeze the validated bind. Later session-factory switches cannot change
    # either this snapshot or the database identity used by its cache entry.
    with bind.connect() if isinstance(bind, Engine) else nullcontext(bind) as connection:
        if connection.in_transaction():
            raise TaskStorageMismatch("任务状态快照必须拥有独立的只读事务")
        dialect = connection.dialect.name
        restore_writes = False
        try:
            with connection.begin() as transaction:
                if dialect == "sqlite":
                    # sqlite3 legacy mode otherwise leaves SELECTs outside the
                    # logical SQLAlchemy transaction, even on the same connection.
                    driver = connection.connection.driver_connection
                    if driver is None:
                        raise TaskStorageMismatch("SQL 状态快照连接已关闭")
                    if not driver.in_transaction:
                        connection.exec_driver_sql("BEGIN")
                    restore_writes = not connection.exec_driver_sql(
                        "PRAGMA query_only"
                    ).scalar_one()
                    connection.exec_driver_sql("PRAGMA query_only = ON")
                elif dialect == "postgresql":
                    connection.exec_driver_sql(
                        "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"
                    )
                else:
                    raise TaskStorageMismatch("任务状态快照需要 SQLite 或 PostgreSQL")
                factory = sessionmaker(bind=connection, join_transaction_mode="rollback_only")

                def reader_session() -> Session:
                    if not transaction.is_active:
                        raise TaskStorageMismatch("SQL 状态快照已失效")
                    return factory()

                yield (
                    SQLAlchemyAgentRunRepository(session_factory=reader_session, auto_create=False),
                    SQLAlchemyTaskExecutionRepository(
                        session_factory=reader_session, auto_create=False
                    ),
                )
                # Some public projections deliberately catch optional child-read
                # errors. They must not publish a mixture after that read rolled
                # back the shared snapshot.
                if not transaction.is_active:
                    raise TaskStorageMismatch("SQL 状态快照已失效")
        finally:
            if restore_writes and not connection.invalidated:
                connection.exec_driver_sql("PRAGMA query_only = OFF")
                connection.rollback()


def lock_execution_claim(db, *, run_id, owner_id, execution_count):
    """Hold the queue row's conditional write lock until the caller commits."""
    from app.application.agent_orchestrator.run_models import utc_now_iso
    from app.db.models.agent import AgentTaskExecutionRecord

    owned = (
        db.query(AgentTaskExecutionRecord)
        .filter(
            AgentTaskExecutionRecord.run_id == run_id,
            AgentTaskExecutionRecord.state.in_(("running", "claimed")),
            AgentTaskExecutionRecord.lease_owner == owner_id,
            AgentTaskExecutionRecord.execution_count == execution_count,
            AgentTaskExecutionRecord.lease_expires_at > utc_now_iso(),
        )
        .update({AgentTaskExecutionRecord.lease_owner: owner_id}, synchronize_session=False)
    )
    if owned != 1:
        raise WorkerLeaseLost("worker lease expired or replaced before business write")


class ClaimedRunRepository:
    def __init__(self, repository: SQLAlchemyAgentRunRepository, execution, owner_id):
        self._repository = repository
        self._execution = copy.deepcopy(execution)
        self._owner_id = owner_id

    @contextmanager
    def _claim_transaction(self, run_id):
        if run_id != self._execution.run_id:
            raise WorkerLeaseLost("worker attempted to save another run")
        with self._repository.transaction() as db:
            lock_execution_claim(
                db,
                run_id=run_id,
                owner_id=self._owner_id,
                execution_count=self._execution.execution_count,
            )
            yield db

    def save(self, run):
        with self._claim_transaction(run.run_id) as db:
            self._repository.save_in_session(db, run)
        return copy.deepcopy(run)

    def save_if_unchanged(self, run, previous) -> bool:
        if previous.run_id != run.run_id:
            return False
        with self._claim_transaction(run.run_id) as db:
            return self._repository.save_if_unchanged_in_session(db, run, previous)

    def __getattr__(self, name):
        return getattr(self._repository, name)

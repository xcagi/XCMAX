"""Read the existing run, task, queue and command rows from one SQL snapshot."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager, nullcontext

from sqlalchemy.engine import Connection, Engine
from sqlalchemy.orm import Session, sessionmaker

from app.application.agent_orchestrator.run_repository import AgentRunRepository
from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
from app.application.agent_orchestrator.task_execution_models import TaskExecutionRepository
from app.application.agent_orchestrator.task_execution_sql_repository import (
    SQLAlchemyTaskExecutionRepository,
)
from app.application.agent_orchestrator.worker_repository import (
    TaskStorageMismatch,
    assert_shared_task_storage,
)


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

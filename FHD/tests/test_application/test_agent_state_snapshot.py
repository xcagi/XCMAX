"""Committed SQL state remains coherent across independent writer transactions."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import sessionmaker

from app.application.agent_orchestrator.run_models import AgentRun
from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
from app.application.agent_orchestrator.state_snapshot import task_state_snapshot
from app.application.agent_orchestrator.task_execution_sql_repository import (
    SQLAlchemyTaskExecutionRepository,
)
from app.application.agent_orchestrator.worker_repository import TaskStorageMismatch
from app.db.models.agent import AgentTaskCommandRecord, AgentTaskExecutionRecord
from tests.test_application.test_agent_task_admission import (
    admission_sessions as admission_sessions,
)


@pytest.fixture
def state_book(admission_sessions):
    factory = admission_sessions
    engine = factory.kw["bind"]
    if engine.dialect.name == "sqlite":
        with engine.connect() as connection:
            connection.exec_driver_sql("PRAGMA journal_mode=WAL")
    runs = SQLAlchemyAgentRunRepository(session_factory=factory)
    queue = SQLAlchemyTaskExecutionRepository(session_factory=factory)
    run = AgentRun(user_id="owner", message="snapshot", status="running")
    run.metadata = {
        "runtime_context": {"tenant_id": "tenant"},
        "task_context": {"task_id": "task"},
    }
    runs.save(run)
    queue.enqueue(run)
    assert queue.claim("worker", lease_seconds=60) is not None
    return runs, queue, run


def _finish(runs, run):
    current = runs.get(run.run_id)
    current.status = "failed"
    current.error = "confirmed failure"
    with runs.transaction() as db:
        runs.save_in_session(db, current)
        execution = db.get(AgentTaskExecutionRecord, run.run_id)
        execution.state = "failed"
        execution.lease_owner = None
        execution.lease_expires_at = None
        db.add(
            AgentTaskCommandRecord(
                command_id="cancel-after-read",
                task_id="task",
                run_id=run.run_id,
                action="cancel",
                status="applied",
                created_at=current.updated_at,
            )
        )


def test_task_run_queue_and_command_share_one_snapshot(state_book):
    runs, queue, run = state_book
    with task_state_snapshot(runs, queue) as (reader, executions):
        task = reader.get_task(user_id="owner", tenant_id="tenant", task_id="task")
        assert task.status == "running"
        with ThreadPoolExecutor(max_workers=1) as pool:
            pool.submit(_finish, runs, run).result(timeout=10)
        # Each repository method opens/closes its own Session; all readers must
        # nevertheless retain the owning transaction's original SQL snapshot.
        assert reader.get(run.run_id).status == "running"
        assert (
            reader.get_task(user_id="owner", tenant_id="tenant", task_id="task").status == "running"
        )
        assert executions.get(run.run_id).state == "running"
        assert reader.latest_task_control(run.run_id) is None
    with task_state_snapshot(runs, queue) as (reader, executions):
        assert reader.get(run.run_id).status == "failed"
        assert (
            reader.get_task(user_id="owner", tenant_id="tenant", task_id="task").status == "failed"
        )
        assert executions.get(run.run_id).state == "failed"
        assert reader.latest_task_control(run.run_id).command_id == "cancel-after-read"


def test_snapshot_cannot_become_another_state_writer(state_book):
    runs, queue, run = state_book
    with pytest.raises(DBAPIError):
        with task_state_snapshot(runs, queue) as (reader, _):
            candidate = reader.get(run.run_id)
            candidate.status = "failed"
            reader.save(candidate)
    assert runs.get(run.run_id).status == "running"
    # A pooled SQLite connection must regain its original write setting.
    _finish(runs, run)
    assert runs.get(run.run_id).status == "failed"


def test_snapshot_rejects_mixed_storage_before_reading(state_book):
    from app.application.agent_orchestrator.task_execution_repository import (
        InMemoryTaskExecutionRepository,
    )

    runs, _, run = state_book
    stale = InMemoryTaskExecutionRepository()
    stale.enqueue(run)
    with pytest.raises(TaskStorageMismatch):
        with task_state_snapshot(runs, stale):
            pytest.fail("mixed SQL/memory view must never be published")


def test_swallowed_read_failure_invalidates_the_entire_snapshot(state_book):
    runs, queue, run = state_book
    with pytest.raises(TaskStorageMismatch, match="快照已失效"):
        with task_state_snapshot(runs, queue) as (reader, _):
            assert reader.get(run.run_id).status == "running"
            _finish(runs, run)
            # Optional child projections may catch storage errors; the outer
            # response still cannot return half old and half newly committed data.
            try:
                with reader.transaction(read_only=True) as db:
                    db.execute(text("SELECT * FROM a03_missing_state_table"))
            except DBAPIError:
                pass
            with pytest.raises(TaskStorageMismatch, match="快照已失效"):
                reader.get(run.run_id)
    assert runs.get(run.run_id).status == "failed"


def test_task_center_does_not_mix_states_while_a_worker_commits(state_book, monkeypatch):
    from app.fastapi_routes.domains.agent import task_routes
    from app.infrastructure.auth.agent_principal import AgentPrincipal

    runs, queue, run = state_book
    monkeypatch.setattr(task_routes, "get_agent_run_repository", lambda: runs)
    monkeypatch.setattr(task_routes, "get_task_execution_repository", lambda: queue)
    original = task_routes._execution_map

    def finish_between_queries(tasks, *, queue=None):
        _finish(runs, run)
        return original(tasks, queue=queue)

    monkeypatch.setattr(task_routes, "_execution_map", finish_between_queries)
    response = task_routes.list_agent_tasks(
        limit=20,
        include_archived=False,
        principal=AgentPrincipal(user_id="owner", tenant_id="tenant"),
    )
    assert response["success"] is True
    task = response["data"][0]
    assert (task["status"], task["active_run"]["status"], task["execution"]["state"]) == (
        "running",
        "running",
        "running",
    )
    assert task["control_command"] is None
    assert runs.get(run.run_id).status == "failed"


def test_snapshot_leaves_a_caller_connection_reusable(state_book):
    runs, _, run = state_book
    with runs.storage_identity().connect() as connection:
        factory = sessionmaker(bind=connection)
        reader = SQLAlchemyAgentRunRepository(session_factory=factory, auto_create=False)
        queue = SQLAlchemyTaskExecutionRepository(session_factory=factory, auto_create=False)
        for _ in range(2):
            with task_state_snapshot(reader, queue) as (view, _):
                assert view.get(run.run_id).status == "running"
            assert not connection.in_transaction()

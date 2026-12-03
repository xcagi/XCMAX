"""Approval state is read from the configured SQL authority, never discovered stores."""

from __future__ import annotations

from dataclasses import replace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import sessionmaker

from app.application.agent_orchestrator import task_execution_repository as queues
from app.application.agent_orchestrator.run_models import AgentRun
from app.application.agent_orchestrator.tool_permission import approval_execution_denial


@pytest.fixture
def sql_authority(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'authority.sqlite'}")
    repository = queues.SQLAlchemyTaskExecutionRepository(session_factory=sessionmaker(bind=engine))
    monkeypatch.setattr(queues, "_task_execution_repository", repository)
    yield repository, engine
    engine.dispose()


@pytest.fixture(params=["memory", "sql"])
def other_queue(request, tmp_path):
    if request.param == "memory":
        yield queues.InMemoryTaskExecutionRepository()
        return
    engine = create_engine(f"sqlite:///{tmp_path / 'unrelated.sqlite'}")
    try:
        yield queues.SQLAlchemyTaskExecutionRepository(session_factory=sessionmaker(bind=engine))
    finally:
        engine.dispose()


def _run():
    run = AgentRun(user_id="11", message="approval authority", status="queued")
    run.metadata["runtime_context"] = {"tenant_id": "11"}
    return run


def _denial(run, *, managed_write=False):
    return approval_execution_denial(
        "customers",
        "create",
        {"run_id": run.run_id, "task_id": run.run_id, "tenant_id": "11"},
        managed_write=managed_write,
    )


def test_unbound_queue_cannot_supply_a_missing_authoritative_task(sql_authority, other_queue):
    repository, _engine = sql_authority
    run = _run()
    other_queue.enqueue_waiting_approval(run, approver="11")
    assert repository.get(run.run_id) is None
    assert queues.locate_task_execution(run.run_id) == (None, None)
    assert queues.locate_task_execution("unknown-run", fallback_id=run.run_id) == (None, None)
    # A normal ERP call without a lifecycle row remains outside this gate.
    assert _denial(run) is None


def test_same_run_in_other_store_cannot_override_sql_approval(sql_authority, other_queue):
    repository, _engine = sql_authority
    run = _run()
    repository.enqueue_waiting_approval(run, approver="11")
    other_queue.enqueue(run)
    found, row = queues.locate_task_execution(run.run_id)
    assert found is repository
    assert row is not None and row.state == "waiting_approval"
    assert _denial(run)["reason"] == "approval_required"
    assert other_queue.get(run.run_id).state == "queued"


def test_unbound_memory_lifecycle_never_authorizes_executor_write(sql_authority):
    repository, _engine = sql_authority
    run = _run()
    local = queues.InMemoryTaskExecutionRepository()
    local.enqueue_waiting_approval(run, approver="11")
    assert _denial(run, managed_write=True)["reason"] == "approval_required"
    assert local.resolve_approval(run.run_id, "approve", "11") is not None
    assert repository.get(run.run_id) is None
    assert _denial(run, managed_write=True)["reason"] == "approval_authority_unavailable"


def test_locator_reopens_sql_authority_even_under_pytest(sql_authority, monkeypatch):
    original, engine = sql_authority
    run = _run()
    original.enqueue_waiting_approval(run, approver="11")
    engine.dispose()
    reopened_engine = create_engine(engine.url)
    reopened = queues.SQLAlchemyTaskExecutionRepository(
        session_factory=sessionmaker(bind=reopened_engine)
    )
    monkeypatch.setenv("FHD_ENV", "production")
    monkeypatch.setenv("XCAGI_AGENT_RUN_REQUIRE_DURABLE", "true")
    monkeypatch.setattr(queues, "_task_execution_repository", None)
    monkeypatch.setattr(queues, "SQLAlchemyTaskExecutionRepository", lambda: reopened)
    try:
        found, row = queues.locate_task_execution(run.run_id)
        assert found is reopened
        assert queues._task_execution_repository is reopened
        assert row is not None and row.state == "waiting_approval"
        assert _denial(run)["reason"] == "approval_required"
    finally:
        reopened_engine.dispose()


def test_sql_failure_never_falls_back_to_an_unbound_memory_row(sql_authority, monkeypatch):
    repository, engine = sql_authority
    run = _run()
    repository.enqueue_waiting_approval(run, approver="11")
    stale = queues.InMemoryTaskExecutionRepository()
    stale.enqueue(run)
    # Remove the actual SQL table after provisioning; the existing authority
    # must expose its read failure instead of accepting the stale queued state.
    with engine.begin() as db:
        db.exec_driver_sql("DROP TABLE agent_task_executions")
    with pytest.raises(OperationalError):
        queues.locate_task_execution(run.run_id)
    with pytest.raises(OperationalError):
        _denial(run)
    assert stale.get(run.run_id).state == "queued"
    assert queues._task_execution_repository is repository


@pytest.mark.parametrize("worker_fails", [False, True])
def test_dispatcher_uses_its_bound_queue_until_worker_scope_exits(
    sql_authority, tmp_path, worker_fails
):
    from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
    from app.application.agent_orchestrator.task_dispatcher import (
        AgentTaskDispatcher,
        current_worker_execution_repository,
    )

    canonical, _ = sql_authority
    engine = create_engine(f"sqlite:///{tmp_path / 'worker.sqlite'}")
    factory = sessionmaker(bind=engine)
    runs = SQLAlchemyAgentRunRepository(session_factory=factory)
    worker_queue = queues.SQLAlchemyTaskExecutionRepository(session_factory=factory)
    run, other = _run(), _run()
    observed = {}

    class Probe:
        def execute_dispatched_run(self, run_id, *, recovered=False):
            observed.update(
                bound=current_worker_execution_repository(),
                claimed=queues.locate_task_execution(run_id),
                missing=queues.locate_task_execution(other.run_id),
                missing_fallback=queues.locate_task_execution("missing", fallback_id=other.run_id),
                own_denial=_denial(run),
                other_denial=_denial(other),
            )
            if worker_fails:
                raise RuntimeError("injected worker failure")
            return replace(run, status="completed")

        def fail_dispatched_run(self, run_id, *, open_effects=False):
            return replace(run, status="failed")

    try:
        runs.save(run)
        worker_queue.enqueue(run)
        for candidate in (run, other):
            canonical.enqueue_waiting_approval(candidate, approver="11")
        execution = worker_queue.claim("worker", lease_seconds=60)
        assert execution is not None
        dispatcher = AgentTaskDispatcher(
            run_repository=runs,
            execution_repository=worker_queue,
            orchestrator_factory=lambda repository: Probe(),
        )
        dispatcher._execute_claim(execution, "worker")
        assert observed["bound"] is worker_queue
        found, row = observed["claimed"]
        assert found is worker_queue and row.state == "running"
        assert observed["missing"] == observed["missing_fallback"] == (None, None)
        assert observed["own_denial"] is observed["other_denial"] is None
        assert worker_queue.get(run.run_id).state == ("failed" if worker_fails else "succeeded")
        assert worker_queue.get(other.run_id) is None
        assert current_worker_execution_repository() is None
        for candidate in (run, other):
            found, row = queues.locate_task_execution(candidate.run_id)
            assert found is canonical and row.state == "waiting_approval"
            assert _denial(candidate)["reason"] == "approval_required"
    finally:
        engine.dispose()

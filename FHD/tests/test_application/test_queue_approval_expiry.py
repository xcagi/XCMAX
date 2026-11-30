"""The real queue timeout and its original run evidence commit together."""

from __future__ import annotations

import copy
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.application.agent_orchestrator.run_models import AgentRun, AgentStep, ToolCall
from app.application.agent_orchestrator.run_repository import InMemoryAgentRunRepository
from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
from app.application.agent_orchestrator.task_execution_repository import (
    InMemoryTaskExecutionRepository,
    SQLAlchemyTaskExecutionRepository,
)


@pytest.fixture(params=["memory", "sql"])
def approval_storage(request, tmp_path):
    engine = None
    if request.param == "sql":
        engine = create_engine(f"sqlite:///{tmp_path / 'approval-expiry.db'}")
        factory = sessionmaker(bind=engine)
        runs = SQLAlchemyAgentRunRepository(session_factory=factory)
        queue = SQLAlchemyTaskExecutionRepository(
            session_factory=factory, approval_timeout_seconds=1
        )
    else:
        runs = InMemoryAgentRunRepository()
        queue = InMemoryTaskExecutionRepository(run_repository=runs, approval_timeout_seconds=1)
    completed = AgentStep("read", "customers", "query", status="completed")
    call = ToolCall(
        completed.step_id,
        completed.node_id,
        completed.tool_id,
        completed.action,
        status="completed",
        output={"success": True, "data": []},
    )
    completed.output = copy.deepcopy(call.output)
    waiting = AgentStep("write", "customers", "create", status="waiting_user", risk="high")
    run = AgentRun(
        "owner",
        "read then approve",
        status="waiting_user",
        steps=[completed, waiting],
        tool_calls=[call],
        metadata={"runtime_context": {"tenant_id": "tenant"}},
    )
    run.add_event("task.approval_required", data={"step_id": waiting.step_id})
    run = runs.save(run)
    yield SimpleNamespace(runs=runs, queue=queue, run=run, engine=engine)
    if engine is not None:
        engine.dispose()


def _expire(state, queued_run=None):
    queued = state.queue.enqueue_waiting_approval(queued_run or state.run, approver="owner")
    future = (datetime.fromisoformat(queued.updated_at) + timedelta(days=2)).isoformat()
    assert state.queue.claim("worker", lease_seconds=30, now=future) is None
    return future


def test_real_queue_expiry_updates_run_task_and_survives_reopen(approval_storage):
    state = approval_storage
    original_call = state.run.tool_calls[0].to_dict()
    at = _expire(state)
    if state.engine is not None:
        state.engine.dispose()
        factory = sessionmaker(bind=state.engine)
        state.runs = SQLAlchemyAgentRunRepository(session_factory=factory, auto_create=False)
        state.queue = SQLAlchemyTaskExecutionRepository(session_factory=factory, auto_create=False)
    run = state.runs.get(state.run.run_id)
    queued = state.queue.get(run.run_id)
    assert (queued.state, queued.last_error_code) == ("rejected", "approval_timeout")
    assert run.status == "waiting_user" and run.steps[1].status == "waiting_user"
    assert run.tool_calls[0].to_dict() == original_call and len(run.tool_calls) == 1
    timeout = run.metadata["approval_timeout"]
    assert timeout["auto_approved"] is False and timeout["at"] == at
    assert (timeout["run_id"], timeout["task_id"], timeout["execution_count"]) == (
        queued.run_id,
        queued.task_id,
        queued.execution_count,
    )
    assert timeout["step_ids"] == [run.steps[1].step_id]
    assert run.to_dict()["approval_status"] == "expired"
    assert run.to_dict()["execution_status"] == "partial"
    task = state.runs.get_task(user_id="owner", tenant_id="tenant", task_id=queued.task_id)
    assert task.to_dict()["approval_status"] == "expired"
    assert task.to_dict()["approval_required"] is False
    assert state.queue.claim("another-worker", lease_seconds=30, now=at) is None
    assert (
        len(
            [
                event
                for event in state.runs.get(run.run_id).events
                if event.event_type == "approval.timed_out"
            ]
        )
        == 1
    )


@pytest.mark.parametrize("mismatch", ["owner", "tenant", "task"])
def test_expiry_cannot_modify_another_run_scope(approval_storage, mismatch):
    state = approval_storage
    foreign = copy.deepcopy(state.run)
    if mismatch == "owner":
        foreign.user_id = "other-owner"
    elif mismatch == "tenant":
        foreign.metadata["runtime_context"]["tenant_id"] = "other-tenant"
    else:
        foreign.metadata.setdefault("task_context", {})["task_id"] = "other-task"
    _expire(state, foreign)
    restored = state.runs.get(state.run.run_id)
    assert "approval_timeout" not in restored.metadata
    assert restored.to_dict() == state.run.to_dict()


def test_lost_run_cas_keeps_expiry_uncommitted(approval_storage, monkeypatch):
    state = approval_storage
    target = SQLAlchemyAgentRunRepository if state.engine is not None else state.runs
    method = "save_if_unchanged_in_session" if state.engine is not None else "save_if_unchanged"
    original = getattr(target, method)
    monkeypatch.setattr(target, method, lambda *args, **kwargs: False)
    future = _expire(state)
    assert state.queue.get(state.run.run_id).state == "waiting_approval"
    assert "approval_timeout" not in state.runs.get(state.run.run_id).metadata
    monkeypatch.setattr(target, method, original)
    assert state.queue.claim("retry-scanner", lease_seconds=30, now=future) is None
    assert state.queue.get(state.run.run_id).state == "rejected"
    assert state.runs.get(state.run.run_id).to_dict()["approval_status"] == "expired"


def test_sql_failure_after_expiry_projection_rolls_back_both_ledgers(approval_storage, monkeypatch):
    state = approval_storage
    if state.engine is None:
        pytest.skip("SQL transaction rollback")
    original = state.queue._expire_approvals

    def interrupt(*args, **kwargs):
        original(*args, **kwargs)
        raise OSError("expiry commit interrupted")

    monkeypatch.setattr(state.queue, "_expire_approvals", interrupt)
    with pytest.raises(OSError, match="expiry commit interrupted"):
        _expire(state)
    assert state.queue.get(state.run.run_id).state == "waiting_approval"
    assert "approval_timeout" not in state.runs.get(state.run.run_id).metadata
    assert state.queue.lifecycle(state.run.run_id)["history"][-1]["to"] == "waiting_approval"


@pytest.mark.parametrize("waiting", ["unspecified", "clarification", "input"])
def test_legacy_queue_mapping_cannot_invent_approval_for_input_wait(approval_storage, waiting):
    state = approval_storage
    step = AgentStep("wait", "customers", "query", status="waiting_user")
    if waiting == "clarification":
        step.tool_id, step.action = "clarify", "ask"
    elif waiting == "input":
        step.risk = "high"
        step.output = {"needs_user_input": True}
    state.run = state.runs.save(
        AgentRun(
            "owner",
            "waiting",
            status="waiting_user",
            steps=[step],
            metadata={"runtime_context": {"tenant_id": "tenant"}},
        )
    )
    _expire(state)
    restored = state.runs.get(state.run.run_id)
    assert "approval_timeout" not in restored.metadata
    assert restored.to_dict()["approval_status"] == "not_required"


def test_delegated_parent_does_not_acquire_a_childs_approval_deadline(approval_storage):
    state = approval_storage
    state.run.metadata["runtime_type"] = "xiaox"
    state.run = state.runs.save(state.run)
    _expire(state)
    assert state.queue.get(state.run.run_id).state == "waiting_approval"
    assert "approval_timeout" not in state.runs.get(state.run.run_id).metadata

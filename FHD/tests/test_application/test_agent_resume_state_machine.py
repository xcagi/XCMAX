"""Real run storage, control CAS and execution checkpoints share one state path."""

from __future__ import annotations

import copy

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.application.agent_orchestrator.run_lifecycle import RunLifecycleMixin
from app.application.agent_orchestrator.run_models import AgentRun, AgentStep
from app.application.agent_orchestrator.run_repository import InMemoryAgentRunRepository
from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository


@pytest.fixture(params=["memory", "sqlite"])
def repository(request, tmp_path):
    if request.param == "memory":
        yield InMemoryAgentRunRepository()
        return
    engine = create_engine(f"sqlite:///{tmp_path / 'resume.db'}")
    try:
        yield SQLAlchemyAgentRunRepository(session_factory=sessionmaker(bind=engine))
    finally:
        engine.dispose()


class Lifecycle(RunLifecycleMixin):
    def __init__(self, repository):
        self._repo = repository
        self.executed = []

    def _execute_ready_steps(self, run, *, runtime_context, approved_step_id=""):
        self.executed.append((run.run_id, run.status, self._repo.get(run.run_id).status))
        run.status = "completed"
        run.add_event("run.completed")

    @staticmethod
    def _release_browser_run_resources(run, *, runtime_context=None):
        pass

    @staticmethod
    def _cancel_queued_execution(run_id):
        pass


def state_history(run):
    return [
        event.data["to_status"] for event in run.events if event.event_type == "run.state_changed"
    ]


def test_resume_commits_queue_and_running_before_execution(repository):
    service = Lifecycle(repository)
    run = repository.save(AgentRun("owner", "resume same run", status="running"))
    assert service.pause_run(run.run_id, requested_by="owner").status == "paused"
    result = service.resume_run(run.run_id, requested_by="owner")
    assert result.status == "completed"
    assert service.executed == [(run.run_id, "running", "running")]
    assert state_history(result) == ["running", "paused", "queued", "running", "completed"]


@pytest.mark.parametrize("waiting", ["waiting_user", "waiting_input", "waiting_auth"])
def test_pause_resume_preserves_the_original_wait(repository, waiting):
    service = Lifecycle(repository)
    run = repository.save(AgentRun("owner", "retain pending input", status=waiting))
    assert service.pause_run(run.run_id, requested_by="owner").status == "paused"
    result = service.resume_run(run.run_id, requested_by="owner")
    assert result.status == waiting
    assert not service.executed
    assert state_history(result) == [waiting, "paused", waiting]


@pytest.mark.parametrize("state", ["rejected", "timed_out", "unknown"])
def test_control_does_not_reopen_terminal_or_unknown_runs(repository, state):
    service = Lifecycle(repository)
    run = repository.save(AgentRun("owner", "stopped", status=state))
    for method in (service.pause_run, service.cancel_run, service.resume_run):
        result = method(run.run_id, requested_by="owner")
        assert result.status == state
        assert result.to_dict() == run.to_dict()
    assert repository.latest_task_control(run.run_id) is None
    assert not service.executed


def test_resume_cas_loses_to_concurrent_cancel_without_executing(repository, monkeypatch):
    service = Lifecycle(repository)
    run = repository.save(AgentRun("owner", "competing control", status="paused"))
    original = repository.save_if_unchanged

    def cancel_before_resume(candidate, previous):
        stopped = copy.deepcopy(previous)
        service._mark_controlled(stopped, "cancel", requested_by="owner")
        repository.save(stopped)
        return original(candidate, previous)

    monkeypatch.setattr(repository, "save_if_unchanged", cancel_before_resume)
    result = service.resume_run(run.run_id, requested_by="owner")
    assert result.status == "cancelled"
    assert not service.executed
    assert "queued" not in state_history(result)
    assert repository.latest_task_control(run.run_id).status == "rejected"


@pytest.mark.parametrize("control,target", [("cancel", "cancelled"), ("pause", "paused")])
def test_control_between_resume_and_lease_cannot_execute(repository, monkeypatch, control, target):
    service = Lifecycle(repository)
    run = repository.save(AgentRun("owner", "cancel before execution", status="paused"))
    original = repository.save_if_unchanged
    intercepted = []

    def control_before_start(candidate, previous):
        if candidate.status == "running" and not intercepted:
            intercepted.append(candidate.run_id)
            stopped = repository.get(candidate.run_id)
            service._mark_controlled(stopped, control, requested_by="owner")
            repository.save(stopped)
        return original(candidate, previous)

    monkeypatch.setattr(repository, "save_if_unchanged", control_before_start)
    result = service.resume_run(run.run_id, requested_by="owner")
    assert result.status == target
    assert intercepted == [run.run_id]
    assert not service.executed
    assert state_history(result) == ["paused", "queued", target]
    assert "execution" not in result.metadata


def test_plan_confirmation_commits_queue_before_executing(repository, monkeypatch):
    from app.application.agent_orchestrator import AgentOrchestrator

    gate = AgentStep("confirm", "clarify", "ask", {"question": "Continue?"}, status="waiting_user")
    run = repository.save(AgentRun("owner", "confirm", status="waiting_user", steps=[gate]))
    service = AgentOrchestrator.__new__(AgentOrchestrator)
    service._repo = repository
    execution = Lifecycle(repository)
    monkeypatch.setattr(service, "_execute_ready_steps", execution._execute_ready_steps)
    monkeypatch.setattr(
        service, "_release_browser_run_resources", execution._release_browser_run_resources
    )
    result = service.continue_plan_confirmation(
        run.run_id, answered_by="owner", clarification_step_id=gate.step_id, confirmed=True
    )
    assert result.status == "completed"
    assert execution.executed == [(run.run_id, "running", "running")]
    assert state_history(result) == ["waiting_user", "queued", "running", "completed"]


def test_approval_rejection_is_a_terminal_decision_without_execution(repository, monkeypatch):
    from app.application.agent_orchestrator import AgentOrchestrator

    gate = AgentStep("write", "customers", "delete", {}, risk="high", status="waiting_user")
    run = repository.save(AgentRun("owner", "reject", status="waiting_user", steps=[gate]))
    service = AgentOrchestrator.__new__(AgentOrchestrator)
    service._repo = repository
    monkeypatch.setattr(service, "_release_browser_run_resources", lambda run: None)
    result = service.reject_waiting_step(run.run_id, rejector="owner", reason="scope denied")
    assert result.status == "rejected"
    assert result.metadata["approval_decision"]["decision"] == "rejected"
    assert not result.tool_calls
    assert state_history(result) == ["waiting_user", "rejected"]

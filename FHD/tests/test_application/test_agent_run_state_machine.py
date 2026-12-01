"""The real run/task writers reject transitions the shared lifecycle forbids."""

from __future__ import annotations

import copy

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.application.agent_orchestrator.run_models import AgentRun
from app.application.agent_orchestrator.run_repository import InMemoryAgentRunRepository
from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
from app.domain.task_lifecycle.adapters import LegacyTransitionError


@pytest.fixture(params=["memory", "sqlite"])
def repository(request, tmp_path):
    if request.param == "memory":
        yield InMemoryAgentRunRepository()
        return
    engine = create_engine(f"sqlite:///{tmp_path / 'state-machine.db'}")
    try:
        yield SQLAlchemyAgentRunRepository(session_factory=sessionmaker(bind=engine))
    finally:
        engine.dispose()


def _run(status="queued"):
    return AgentRun(
        user_id="owner",
        message="query the original record",
        status=status,
        metadata={
            "runtime_context": {"tenant_id": "tenant"},
            "task_context": {"task_id": "task"},
        },
        final_output={"original_receipt": {"id": "original"}},
    )


def _task(repository):
    return repository.get_task(user_id="owner", task_id="task", tenant_id="tenant").to_dict()


@pytest.mark.parametrize("status", ["made_up", "", "RUNNING", " running "])
def test_unregistered_or_nonstandard_status_cannot_enter_the_ledgers(repository, status):
    invalid = _run(status)
    with pytest.raises(LegacyTransitionError):
        repository.save(invalid)
    assert repository.get(invalid.run_id) is None
    assert repository.get_task(user_id="owner", task_id="task", tenant_id="tenant") is None

    previous = repository.save(_run())
    prior_task = _task(repository)
    candidate = copy.deepcopy(previous)
    candidate.status = status
    candidate.metadata["late"] = True
    with pytest.raises(LegacyTransitionError):
        repository.save(candidate)
    assert repository.get(previous.run_id).to_dict() == previous.to_dict()
    assert _task(repository) == prior_task


@pytest.mark.parametrize(
    "status", ["queued", "waiting_user", "waiting_input", "waiting_auth", "paused", "blocked"]
)
def test_queued_or_waiting_work_cannot_skip_to_success(repository, status):
    previous = repository.save(_run(status))
    prior_task = _task(repository)
    candidate = copy.deepcopy(previous)
    candidate.status = "completed"
    candidate.add_event("run.completed", "late worker claimed success")
    with pytest.raises(LegacyTransitionError):
        repository.save(candidate)
    assert repository.get(previous.run_id).to_dict() == previous.to_dict()
    assert _task(repository) == prior_task
    assert not repository.save_if_unchanged(candidate, previous)
    assert repository.get(previous.run_id).to_dict() == previous.to_dict()


@pytest.mark.parametrize("target", ["queued", "running", "completed", "failed", "cancelled"])
def test_unknown_is_frozen_even_without_optional_recovery_metadata(repository, target):
    previous = repository.save(_run("unknown"))
    candidate = copy.deepcopy(previous)
    candidate.status = target
    candidate.final_output = {"original_receipt": {"id": "replacement"}}
    stored = repository.save(candidate)
    assert stored.status == "unknown"
    assert stored.final_output["original_receipt"] == previous.final_output["original_receipt"]
    assert _task(repository)["status"] == "unknown"
    assert [
        event.data["to_status"]
        for event in stored.events
        if event.event_type == "run.state_changed"
    ] == ["unknown"]


@pytest.mark.parametrize(
    "status,target",
    [
        ("unknown", "running"),
        ("completed", "running"),
        ("completed", "failed"),
        ("failed", "completed"),
        ("cancelled", "completed"),
        ("rejected", "running"),
        ("timed_out", "queued"),
        ("succeeded", "failed"),
    ],
)
def test_cas_reports_rejected_state_and_writes_no_candidate_data(repository, status, target):
    previous = repository.save(_run(status))
    prior_task = _task(repository)
    candidate = copy.deepcopy(previous)
    candidate.status = target
    candidate.metadata["late"] = True
    candidate.final_output["late_receipt"] = {"unaccepted": True}
    candidate.add_event("run.completed", "late completion")
    assert not repository.save_if_unchanged(candidate, previous)
    assert repository.get(previous.run_id).to_dict() == previous.to_dict()
    assert _task(repository) == prior_task


def test_cas_cannot_lock_one_run_and_publish_another(repository):
    previous = repository.save(_run())
    candidate = copy.deepcopy(previous)
    candidate.run_id += "_replacement"
    candidate.status = "running"
    assert not repository.save_if_unchanged(candidate, previous)
    assert repository.get(candidate.run_id) is None
    assert repository.get(previous.run_id).to_dict() == previous.to_dict()


def test_registered_execution_phases_share_the_active_state(repository):
    run = repository.save(_run())
    statuses = ["planning", "retrying", "running", "waiting_user", "queued", "running", "completed"]
    for status in statuses:
        previous = copy.deepcopy(run)
        run.status = status
        run.add_event(f"run.{status}")
        assert repository.save_if_unchanged(run, previous)
        run = repository.get(run.run_id)
        assert run.status == _task(repository)["status"] == status
    assert [
        event.data["to_status"] for event in run.events if event.event_type == "run.state_changed"
    ] == ["queued", *statuses]


def test_active_worker_cannot_requeue_itself_with_an_ordinary_save(repository):
    previous = repository.save(_run("running"))
    candidate = copy.deepcopy(previous)
    candidate.status = "queued"
    candidate.metadata["recovery"] = {
        "state": "safe_checkpoint_resume",
        "reason": "process_restart",
    }
    with pytest.raises(LegacyTransitionError):
        repository.save(candidate)
    assert not repository.save_if_unchanged(candidate, previous)
    assert repository.get(previous.run_id).to_dict() == previous.to_dict()


@pytest.mark.parametrize("cas", [False, True])
def test_business_result_projection_cannot_rewrite_a_terminal_run(repository, cas):
    previous = repository.save(_run("completed"))
    prior_task = _task(repository)
    candidate = copy.deepcopy(previous)
    candidate.message = "创建销售订单"
    candidate.final_output.pop("business_result")
    candidate.add_event("run.observed", "late unexecuted write claim")
    if cas:
        assert not repository.save_if_unchanged(candidate, previous)
    else:
        with pytest.raises(LegacyTransitionError):
            repository.save(candidate)
    assert repository.get(previous.run_id).to_dict() == previous.to_dict()
    assert _task(repository) == prior_task


@pytest.mark.parametrize("persisted", [False, True])
def test_business_result_projection_still_rejects_an_unexecuted_write(repository, persisted):
    from app.application.agent_orchestrator.business_harness import UNEXECUTED_ORDER_ERROR

    run = _run("running")
    run.message = "创建销售订单"
    if persisted:
        run = repository.save(run)
    run.status = "completed"
    result = repository.save(run)
    assert result.status == _task(repository)["status"] == "failed"
    assert result.error == UNEXECUTED_ORDER_ERROR
    assert result.final_output["business_result"]["success"] is False


@pytest.mark.parametrize("replacement", ["replacement-task", None])
@pytest.mark.parametrize("cas", [False, True])
def test_existing_task_identity_cannot_be_replaced_or_removed(repository, replacement, cas):
    previous = repository.save(_run())
    prior_task = _task(repository)
    candidate = copy.deepcopy(previous)
    if replacement:
        candidate.metadata["task_context"]["task_id"] = replacement
    else:
        candidate.metadata.pop("task_context")
    candidate.status = "running"
    candidate.add_event("task.dispatched", "foreign task identity")
    if cas:
        assert not repository.save_if_unchanged(candidate, previous)
    else:
        with pytest.raises(LegacyTransitionError, match="task identity"):
            repository.save(candidate)
    assert repository.get(previous.run_id).to_dict() == previous.to_dict()
    assert _task(repository) == prior_task
    assert (
        repository.get_task(
            user_id="owner", task_id=replacement or previous.run_id, tenant_id="tenant"
        )
        is None
    )


def test_unbound_run_can_receive_its_first_explicit_task_identity(repository):
    run = _run()
    run.metadata.pop("task_context")
    previous = repository.save(run)
    candidate = copy.deepcopy(previous)
    candidate.metadata["task_context"] = {"task_id": "task"}
    assert repository.save_if_unchanged(candidate, previous)
    bound = repository.get(run.run_id)
    assert bound.metadata["task_context"]["task_id"] == "task"
    assert _task(repository)["active_run_id"] == run.run_id
    assert [event.to_dict() for event in bound.events] == [
        event.to_dict() for event in previous.events
    ]
    candidate = copy.deepcopy(bound)
    candidate.metadata["task_context"]["task_id"] = "replacement-task"
    assert not repository.save_if_unchanged(candidate, bound)
    assert repository.get(run.run_id).to_dict() == bound.to_dict()


def test_explicit_run_id_task_binding_is_retained(repository):
    run = _run()
    run.metadata["task_context"]["task_id"] = run.run_id
    previous = repository.save(run)
    candidate = copy.deepcopy(previous)
    candidate.metadata["task_context"]["title"] = "updated title"
    assert repository.save_if_unchanged(candidate, previous)
    bound = repository.get(run.run_id)
    assert bound.metadata["task_context"]["task_id"] == run.run_id
    candidate = copy.deepcopy(bound)
    candidate.metadata["task_context"]["task_id"] = "replacement-task"
    assert not repository.save_if_unchanged(candidate, bound)
    assert repository.get(run.run_id).to_dict() == bound.to_dict()

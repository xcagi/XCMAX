"""Exercise child handoff at real SQL checkpoints, before and after independent QC."""

from __future__ import annotations

import copy
import json

import pytest

from app.application.agent_orchestrator import stale_run_reconciler, step_execution
from app.db.models.agent import AgentRunRecord, AgentTaskExecutionRecord
from app.infrastructure.xiaox.receipt_projection import (
    refresh_xiaox_receipts,
    resume_ready_xiaox_runs,
)
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.fixtures.xiaox_http_runtime import receipt_task as receipt_task
from tests.fixtures.xiaox_http_runtime import runtime_entry as runtime_entry


@pytest.mark.parametrize("outcome", ["completed", "unknown"])
def test_receipt_during_child_qc_does_not_invent_an_unknown_effect(
    receipt_task, monkeypatch, outcome
):
    state = receipt_task
    state.outcome = outcome
    verify = step_execution.verify_step_result
    observations = []

    def observe_before_qc(**kwargs):
        child = state.repository.get(state.child_id)
        assert child.status == "running"
        assert child.tool_calls[0].metadata["verification"]["accepted"] is False
        # The production executor has committed the raw receipt. A concurrent
        # reader opens new SQL sessions while that same worker enters QC.
        for _ in range(2):
            rows = state.store.receipt_snapshot(state.parent_id)
            observations.append(copy.deepcopy(rows[0]["receipt"]))
        return verify(**kwargs)

    monkeypatch.setattr(step_execution, "verify_step_result", observe_before_qc)
    state.complete_child()
    expected = "running" if outcome == "completed" else "unknown"
    assert [row["status"] for row in observations] == [expected, expected]
    assert all(row["verified"] is False for row in observations)
    parent = state.repository.get(state.parent_id)
    assert bool(parent.metadata.get("non_retryable")) is (outcome == "unknown")
    settled = state.store.receipt_snapshot(state.parent_id)[0]
    assert settled["state"] == outcome
    assert settled["receipt"]["verified"] is (outcome == "completed")
    assert state.effect_count() == 1
    assert len(state.repository.get(state.child_id).tool_calls) == 1


@pytest.mark.parametrize("late_state", ["running", "unknown"])
def test_old_child_receipt_cannot_replace_new_verified_completion(
    receipt_task, monkeypatch, late_state
):
    state = receipt_task
    verify = step_execution.verify_step_result
    pending = []

    def delay_snapshot(**kwargs):
        pending.extend(copy.deepcopy(state.store.receipt_snapshot(state.parent_id)))
        return verify(**kwargs)

    monkeypatch.setattr(step_execution, "verify_step_result", delay_snapshot)
    state.complete_child()
    completed = state.store.receipt_snapshot(state.parent_id)[0]
    parent = state.repository.get(state.parent_id)
    stale = pending[0]
    assert stale["receipt"]["child_updated_at"] < completed["receipt"]["child_updated_at"]
    # An older worker/reader can still deliver its pre-fix QC observation.
    stale["receipt"]["status"] = late_state
    if late_state == "unknown":
        stale["receipt"].update(outcome="unknown", reconciliation_required=True)
    state.store.record_call(
        state.parent_id,
        stale["call_id"],
        child_run_id=stale["child_run_id"],
        receipt=stale["receipt"],
    )
    stored = state.store.get(state.parent_id)
    assert stored.metadata["calls"][stale["call_id"]]["receipt"] == completed["receipt"]
    assert not stored.run.metadata.get("non_retryable")
    for key in ("reserved_cost_units", "ai_cost_units_total"):
        assert stored.run.metadata.get(key) == parent.metadata.get(key)
    assert state.effect_count() == 1


def test_unversioned_unknown_receipt_still_requires_reconciliation(receipt_task):
    from app.infrastructure.xiaox.receipts import _unknown

    state = receipt_task
    state.complete_child()
    completed = state.store.receipt_snapshot(state.parent_id)[0]
    missing = _unknown(completed)
    assert "child_updated_at" not in missing
    state.store.record_call(
        state.parent_id, completed["call_id"], child_run_id=state.child_id, receipt=missing
    )
    stored = state.store.get(state.parent_id)
    assert stored.metadata["calls"][completed["call_id"]]["state"] == "unknown"
    assert stored.run.metadata["non_retryable"] is True
    assert stored.run.metadata["recovery"]["state"] == "manual_reconciliation_required"
    assert state.effect_count() == 1 and state.resume_count == 0


@pytest.mark.parametrize("action", ["cancel", "pause"])
def test_late_child_receipt_does_not_resume_a_controlled_parent(receipt_task, action):
    state = receipt_task
    state.complete_child()
    response = state.client.post(f"/api/agent/runs/{state.parent_id}/{action}", json={})
    assert response.status_code == 200, response.text
    expected = "cancelled" if action == "cancel" else "paused"
    assert state.repository.get(state.parent_id).status == expected
    rows = state.store.receipt_snapshot(state.parent_id)
    assert rows[0]["state"] == "completed"
    assert resume_ready_xiaox_runs(repository=state.repository) == 0
    assert state.repository.get(state.parent_id).status == expected
    assert state.queue.get(state.parent_id).state == expected
    assert state.effect_count() == 1 and state.resume_count == 0


def test_failed_wakeup_commit_is_recovered_once_after_repository_reopen(receipt_task, monkeypatch):
    from app.application.agent_orchestrator.run_repository import set_agent_run_repository_for_tests
    from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository

    state = receipt_task
    state.complete_child()
    enqueue = state.queue.enqueue_in_session

    def interrupt_commit(db, run, **kwargs):
        enqueue(db, run, **kwargs)
        raise OSError("injected failure after queue write and before commit")

    monkeypatch.setattr(state.queue, "enqueue_in_session", interrupt_commit)
    assert resume_ready_xiaox_runs(repository=state.repository) == 0
    state.repository = SQLAlchemyAgentRunRepository(session_factory=state.actor.factory)
    set_agent_run_repository_for_tests(state.repository)
    parent = state.repository.get(state.parent_id)
    assert parent.final_output["xiaox_result"]["exit_status"] == "continuation_pending"
    assert not parent.metadata["runtime_requests"]
    assert not parent.metadata.get("_xiaox_queued_request")
    assert state.queue.get(state.parent_id).state == "waiting_approval"
    assert state.effect_count() == 1 and state.resume_count == 0

    monkeypatch.setattr(state.queue, "enqueue_in_session", enqueue)
    assert resume_ready_xiaox_runs(repository=state.repository) == 1
    assert resume_ready_xiaox_runs(repository=state.repository) == 0
    parent = state.drain(state.parent_id)
    assert parent.status == "completed", parent.final_output
    assert state.effect_count() == state.resume_count == 1


def test_two_scanners_enqueue_one_continuation_from_the_same_sql_parent(receipt_task, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from contextvars import copy_context
    from threading import Barrier

    from app.infrastructure.xiaox import queued_runtime

    state = receipt_task
    state.complete_child()
    ready = Barrier(2)
    enqueue = queued_runtime.enqueue_resume

    def race_admission(store, parent, mutation, *, receipt_continuation=False):
        assert parent.run_id == state.parent_id
        assert receipt_continuation is True
        ready.wait(timeout=10)
        return enqueue(store, parent, mutation, receipt_continuation=receipt_continuation)

    monkeypatch.setattr(queued_runtime, "enqueue_resume", race_admission)
    with ThreadPoolExecutor(max_workers=2) as workers:
        futures = [
            workers.submit(copy_context().run, resume_ready_xiaox_runs, repository=state.repository)
            for _ in range(2)
        ]
        assert sorted(future.result(timeout=20) for future in futures) == [0, 1]
    parent = state.repository.get(state.parent_id)
    assert len(parent.metadata["runtime_requests"]) == 1
    assert state.queue.get(parent.run_id).state == "queued"
    assert state.effect_count() == 1 and state.resume_count == 0
    parent = state.drain(state.parent_id)
    assert parent.status == "completed", parent.final_output
    assert state.effect_count() == state.resume_count == 1


def test_restart_preserves_pending_readback_and_wakes_the_original_parent(
    receipt_task, monkeypatch
):
    from app.application.agent_orchestrator import verification_readback

    state = receipt_task
    monkeypatch.setenv("XCAGI_DESKTOP_MODE", "1")
    state.outcome, state.acknowledged_success = "pending", True
    readback = verification_readback.verify_independent_result
    source_ready = False

    def delayed_readback(**kwargs):
        if not source_ready:
            return {"status": "inconclusive", "code": "source_pending", "checks": []}
        return readback(**kwargs)

    monkeypatch.setattr(verification_readback, "verify_independent_result", delayed_readback)
    state.complete_child()
    child = state.repository.get(state.child_id)
    assert child.status == "blocked" and child.metadata["recovery"]["state"] == "result_pending"
    parent = refresh_xiaox_receipts(
        state.repository.get(state.parent_id), repository=state.repository
    )
    assert parent.status == "running" and state.queue.get(parent.run_id).state == "waiting_approval"
    before = parent.to_dict()

    assert stale_run_reconciler.reconcile_stale_running_runs() == 0
    assert state.repository.get(parent.run_id).to_dict() == before
    assert resume_ready_xiaox_runs(repository=state.repository) == 0
    assert state.effect_count() == 1
    source_ready = True
    response = state.client.post(f"/api/agent/runs/{state.child_id}/verify")
    assert response.status_code == 200, response.text
    assert response.json()["verification"]["accepted"] is True
    child = state.drain(state.child_id)
    assert child.status == "completed"

    # The dispatcher scan resumes without another user message or result GET.
    assert resume_ready_xiaox_runs(repository=state.repository) == 1
    assert resume_ready_xiaox_runs(repository=state.repository) == 0
    parent = state.drain(state.parent_id)
    assert parent.status == "completed", parent.final_output
    assert state.resume_count == state.effect_count() == 1
    assert len(state.repository.get(state.child_id).tool_calls) == 1


@pytest.mark.parametrize("tamper", ["lease", "owner", "tenant", "task", "goal", "coordinator"])
def test_parked_queue_label_alone_cannot_exempt_an_interrupted_parent(
    receipt_task, monkeypatch, tamper
):
    state = receipt_task
    monkeypatch.setenv("XCAGI_DESKTOP_MODE", "1")
    state.complete_child()
    parent = refresh_xiaox_receipts(
        state.repository.get(state.parent_id), repository=state.repository
    )
    assert parent.status == "running"
    if tamper == "goal":

        def change(run, _binding):
            run.metadata["runtime_goal_contract"]["request"]["text"] = "different request"

        with pytest.raises(ValueError, match="original goal contract cannot change"):
            state.store.update(parent.run_id, change)
        # Inject source corruption beneath the CAS immutability guard so the
        # restart reconciler still exercises the original damaged-goal case.
        with state.actor.factory.begin() as db:
            record = db.get(AgentRunRecord, parent.run_id)
            payload = json.loads(record.payload_json)
            payload["metadata"]["runtime_goal_contract"]["request"]["text"] = "different request"
            record.payload_json = json.dumps(payload, ensure_ascii=False)
    elif tamper == "coordinator":
        state.store.update(
            parent.run_id, lambda _run, binding: binding.update(coordinator_active=True)
        )
    else:
        with state.actor.factory.begin() as db:
            execution = db.get(AgentTaskExecutionRecord, parent.run_id)
            if tamper == "lease":
                execution.lease_owner = "unsettled-worker"
            elif tamper == "owner":
                execution.user_id = "foreign-owner"
            elif tamper == "tenant":
                execution.tenant_id = "foreign-tenant"
            else:
                execution.task_id = "different-task"

    assert stale_run_reconciler.reconcile_stale_running_runs() == 1
    parent = state.repository.get(state.parent_id)
    assert parent.status in {"unknown", "failed"}
    assert parent.metadata["interrupted"]["error_code"] == "interrupted_by_restart"
    assert state.effect_count() == 1 and state.resume_count == 0


def _synchronous_parent_with_settled_child(state):
    state.complete_child()
    parent = refresh_xiaox_receipts(
        state.repository.get(state.parent_id), repository=state.repository
    )
    assert parent.status == "running"
    assert parent.final_output["xiaox_result"]["exit_status"] == "continuation_pending"
    assert state.queue.get(state.parent_id) is None
    assert not parent.metadata["xiaox_runtime"]["coordinator_active"]
    assert parent.metadata["xiaox_runtime"]["revoked"] is True
    assert state.effect_count() == 1 and state.resume_count == 0
    return parent


def _new_state_transitions(current, previous):
    previous_ids = {event.event_id for event in previous.events}
    return [
        (event.data["from_status"], event.data["to_status"])
        for event in current.events
        if event.event_type == "run.state_changed" and event.event_id not in previous_ids
    ]


@pytest.mark.parametrize("receipt_task", [{"queued_parent": False}], indirect=True)
def test_synchronous_parent_first_queue_resumes_original_thread_once(receipt_task):
    state = receipt_task
    original = _synchronous_parent_with_settled_child(state)
    assert resume_ready_xiaox_runs(repository=state.repository) == 1
    assert resume_ready_xiaox_runs(repository=state.repository) == 0
    queued = state.repository.get(state.parent_id)
    assert queued.status == state.queue.get(state.parent_id).state == "queued"
    assert state.queue.get(state.parent_id).execution_count == 0
    assert len(queued.metadata["runtime_requests"]) == 1
    assert queued.metadata["runtime_goal_contract"] == original.metadata["runtime_goal_contract"]
    assert queued.metadata["runtime_goal_digest"] == original.metadata["runtime_goal_digest"]
    assert queued.metadata["xiaox_runtime"]["calls"] == original.metadata["xiaox_runtime"]["calls"]
    assert _new_state_transitions(queued, original) == [
        ("running", "blocked"),
        ("blocked", "queued"),
    ]
    completed = state.drain(state.parent_id)
    assert completed.status == "completed", completed.final_output
    assert completed.final_output["xiaox_result"]["business_completed"] is True
    assert state.queue.get(state.parent_id).state == "succeeded"
    assert state.queue.get(state.parent_id).execution_count == 1
    assert completed.metadata["xiaox_runtime"]["thread_id"] == "original-thread"
    assert _new_state_transitions(completed, original) == [
        ("running", "blocked"),
        ("blocked", "queued"),
        ("queued", "running"),
        ("running", "completed"),
    ]
    assert state.resume_count == state.effect_count() == 1


def _continuation_snapshot(state, *, keep_timestamp=False):
    from app.domain.task_lifecycle.control import SessionBook

    parent = state.repository.get(state.parent_id).to_dict()
    if not keep_timestamp:
        # A genuine receipt refresh may touch its cache timestamp. All state,
        # original evidence, budget, events and request fields must still match.
        parent.pop("updated_at")
    execution = state.queue.get(state.parent_id)
    command = state.repository.latest_task_control(state.parent_id)
    with state.actor.factory() as db:
        control = SessionBook(db).get("agent", str(state.actor.tenant_id), state.parent_id)
    return (
        parent,
        execution.to_dict() if execution else None,
        command.to_dict() if command else None,
        control,
    )


def test_deleted_original_queue_is_not_a_first_synchronous_admission(receipt_task):
    state = receipt_task
    state.complete_child()
    parent = refresh_xiaox_receipts(
        state.repository.get(state.parent_id), repository=state.repository
    )
    assert parent.status == "running"
    assert parent.final_output["xiaox_result"]["exit_status"] == "continuation_pending"
    assert state.queue.get(parent.run_id).state == "waiting_approval"
    with state.actor.factory.begin() as db:
        db.delete(db.get(AgentTaskExecutionRecord, parent.run_id))
    before = _continuation_snapshot(state)
    assert before[1] is None and before[3]["history"]
    assert resume_ready_xiaox_runs(repository=state.repository) == 0
    assert _continuation_snapshot(state) == before
    assert state.resume_count == 0 and state.effect_count() == 1


@pytest.mark.parametrize("receipt_task", [{"queued_parent": False}], indirect=True)
@pytest.mark.parametrize(
    "pending", ["effect", "cancel", "pause", "model_reserved", "model_unknown", "coordinator"]
)
def test_first_synchronous_queue_preserves_independent_gates(receipt_task, pending):
    from app.domain.task_lifecycle.control import SessionBook

    state = receipt_task
    _synchronous_parent_with_settled_child(state)
    if pending == "effect":
        with state.actor.factory.begin() as db:
            book = SessionBook(db)
            body = book.get("agent", str(state.actor.tenant_id), state.parent_id)
            body["effects"] = ["unsettled-parent-effect"]
            book.put("agent", str(state.actor.tenant_id), state.parent_id, body)
    elif pending in {"cancel", "pause"}:
        state.repository.request_task_control(
            state.parent_id, pending, requested_by=str(state.actor.user_id)
        )
    else:

        def block(_run, metadata):
            if pending == "coordinator":
                metadata["coordinator_active"] = True
            else:
                metadata["model_requests"] = {
                    "unsettled": {"state": pending.removeprefix("model_")}
                }

        state.store.update(state.parent_id, block)
    before = _continuation_snapshot(state)
    assert before[0]["status"] == "running" and before[1] is None
    assert resume_ready_xiaox_runs(repository=state.repository) == 0
    assert _continuation_snapshot(state) == before
    assert state.resume_count == 0 and state.effect_count() == 1


@pytest.mark.parametrize("receipt_task", [{"queued_parent": False}], indirect=True)
def test_first_synchronous_queue_insert_rolls_back_before_a_single_retry(receipt_task, monkeypatch):
    from app.db.models.agent import AgentRunRecord
    from app.domain.task_lifecycle.control import SessionBook

    state = receipt_task
    _synchronous_parent_with_settled_child(state)
    enqueue = state.queue.enqueue_in_session
    observed = []

    def interrupt_first_insert(db, run, **kwargs):
        assert kwargs.get("require_new") is True
        before = _continuation_snapshot(state, keep_timestamp=True)
        enqueue(db, run, **kwargs)
        assert db.get(AgentTaskExecutionRecord, state.parent_id).state == "queued"
        assert db.get(AgentRunRecord, state.parent_id).status == "running"
        book = SessionBook(db).get("agent", str(state.actor.tenant_id), state.parent_id)
        assert len(book["history"]) == len(before[3]["history"]) + 1
        observed.append(before)
        raise OSError("injected after first queue insert was flushed")

    monkeypatch.setattr(state.queue, "enqueue_in_session", interrupt_first_insert)
    assert resume_ready_xiaox_runs(repository=state.repository) == 0
    assert len(observed) == 1
    assert _continuation_snapshot(state, keep_timestamp=True) == observed[0]
    assert state.queue.get(state.parent_id) is None
    assert state.resume_count == 0 and state.effect_count() == 1
    monkeypatch.setattr(state.queue, "enqueue_in_session", enqueue)
    assert resume_ready_xiaox_runs(repository=state.repository) == 1
    assert resume_ready_xiaox_runs(repository=state.repository) == 0
    completed = state.drain(state.parent_id)
    assert completed.status == "completed", completed.final_output
    assert completed.final_output["xiaox_result"]["business_completed"] is True
    assert state.resume_count == state.effect_count() == 1


@pytest.mark.parametrize("receipt_task", [{"queued_parent": False}], indirect=True)
@pytest.mark.parametrize("leased", [False, True])
def test_first_synchronous_queue_cannot_replace_a_concurrent_admission(
    receipt_task, monkeypatch, leased
):
    state = receipt_task
    original = _synchronous_parent_with_settled_child(state)
    enqueue = state.queue.enqueue_in_session
    replacement = []

    def race_first_insert(db, run, **kwargs):
        if kwargs.get("require_new"):
            assert not replacement
            # The first-row admission has observed absence but has not acquired
            # a write lock. Commit a real competing queue from another session.
            state.queue.enqueue(original, requested_by="racing-admission", priority=17)
            if leased:
                assert state.queue.claim("racing-worker", run_id=state.parent_id, lease_seconds=120)
            with state.actor.factory.begin() as other:
                row = other.get(AgentTaskExecutionRecord, state.parent_id)
                row.last_error_code = "replacement-marker"
            replacement.append(_continuation_snapshot(state, keep_timestamp=True))
        return enqueue(db, run, **kwargs)

    monkeypatch.setattr(state.queue, "enqueue_in_session", race_first_insert)
    assert resume_ready_xiaox_runs(repository=state.repository) == 0
    assert len(replacement) == 1
    assert _continuation_snapshot(state, keep_timestamp=True) == replacement[0]
    execution = state.queue.get(state.parent_id)
    assert execution.priority == 17 and execution.last_error_code == "replacement-marker"
    assert execution.execution_count == int(leased)
    assert bool(execution.lease_owner) is leased
    assert not state.repository.get(state.parent_id).metadata["runtime_requests"]
    assert state.resume_count == 0 and state.effect_count() == 1


@pytest.mark.parametrize("receipt_task", [{"queued_parent": False}], indirect=True)
@pytest.mark.parametrize("action", ["cancel", "pause"])
def test_first_synchronous_queue_rechecks_control_after_admission_read(
    receipt_task, monkeypatch, action
):
    state = receipt_task
    _synchronous_parent_with_settled_child(state)
    enqueue = state.queue.enqueue_in_session
    observed = []

    def publish_control_before_insert(db, run, **kwargs):
        assert kwargs.get("require_new") is True
        # This command is newer than the scanner's candidate and initial
        # control check. Its transaction changes no field in the parent payload.
        state.repository.request_task_control(
            state.parent_id, action, requested_by=str(state.actor.user_id)
        )
        before = _continuation_snapshot(state, keep_timestamp=True)
        result = enqueue(db, run, **kwargs)
        assert db.get(AgentTaskExecutionRecord, state.parent_id).state == "queued"
        observed.append(before)
        return result

    monkeypatch.setattr(state.queue, "enqueue_in_session", publish_control_before_insert)
    assert resume_ready_xiaox_runs(repository=state.repository) == 0
    assert len(observed) == 1
    assert _continuation_snapshot(state, keep_timestamp=True) == observed[0]
    command = state.repository.latest_task_control(state.parent_id)
    assert (command.action, command.status) == (action, "requested")
    assert state.resume_count == 0 and state.effect_count() == 1


@pytest.mark.parametrize("receipt_task", [{"queued_parent": False}], indirect=True)
@pytest.mark.parametrize("pending", ["lease", "effect", "needs_verification"])
def test_first_synchronous_queue_rechecks_child_execution_after_projection(
    receipt_task, monkeypatch, pending
):
    from app.application.agent_orchestrator.run_models import utc_now_iso
    from app.application.agent_orchestrator.task_execution_models import _deadline
    from app.domain.task_lifecycle.control import SessionBook

    state = receipt_task
    _synchronous_parent_with_settled_child(state)
    with state.actor.factory.begin() as db:
        child_queue = db.get(AgentTaskExecutionRecord, state.child_id)
        assert child_queue.state == "succeeded"
        book = SessionBook(db)
        control = book.get("agent", str(state.actor.tenant_id), state.child_id)
        if pending == "lease":
            child_queue.lease_owner = "unsettled-child-worker"
            child_queue.lease_expires_at = _deadline(utc_now_iso(), 120)
        elif pending == "effect":
            control["effects"] = ["unsettled-child-effect"]
            book.put("agent", str(state.actor.tenant_id), state.child_id, control)
        else:
            child_queue.last_error_code = "needs_verification"
    child_before = state.queue.get(state.child_id).to_dict()
    enqueue = state.queue.enqueue_in_session
    observed = []

    def observe_first_insert(db, run, **kwargs):
        assert kwargs.get("require_new") is True
        before = _continuation_snapshot(state, keep_timestamp=True)
        result = enqueue(db, run, **kwargs)
        assert db.get(AgentTaskExecutionRecord, state.parent_id).state == "queued"
        observed.append(before)
        return result

    monkeypatch.setattr(state.queue, "enqueue_in_session", observe_first_insert)
    assert resume_ready_xiaox_runs(repository=state.repository) == 0
    assert len(observed) == 1
    assert _continuation_snapshot(state, keep_timestamp=True) == observed[0]
    assert state.queue.get(state.child_id).to_dict() == child_before
    with state.actor.factory() as db:
        assert SessionBook(db).get("agent", str(state.actor.tenant_id), state.child_id) == control
    assert state.resume_count == 0 and state.effect_count() == 1


def test_completed_child_artifacts_surface_on_the_parent_run(trusted_actor):
    from app.application.agent_orchestrator.run_models import AgentArtifact, AgentRun
    from tests.test_application.test_xiaox_binding import make_binding

    store, run, grant = make_binding(trusted_actor())
    generation = grant.binding.metadata["generation"]
    call, _ = store.claim_call(
        run.run_id,
        "report",
        tool_id="shipment_orders",
        action="generate",
        params={},
        read_only=True,
        generation=generation,
    )
    child_id = "run-child-report"
    digest = "a" * 64
    artifact = AgentArtifact(
        artifact_id="art-1",
        artifact_type="file",
        name="发货单.xlsx",
        uri=f"/api/agent/runs/{child_id}/artifacts/art-1",
        metadata={"run_id": child_id, "sha256": digest},
    )
    child = AgentRun(user_id=run.user_id, message="生成发货单", status="completed", run_id=child_id)
    child.metadata["runtime_context"] = {"tenant_id": run.metadata["runtime_context"]["tenant_id"]}
    child.artifacts.append(artifact)
    store.repository.save(child)
    store.record_call(
        run.run_id,
        "report",
        child_run_id=child_id,
        receipt={
            "task_id": call["child_task_id"],
            "run_id": child_id,
            "status": "completed",
            "success": True,
            "verified": True,
            "artifacts": [artifact.to_dict()],
            "verification": {
                "accepted": True,
                "status": "not_required",
                "steps": [
                    {
                        "accepted": True,
                        "status": "not_required",
                        "code": "read_only_output_contract_checked",
                        "checks": [
                            {
                                "check_id": "output_schema",
                                "status": "passed",
                                "source": "host_tool_contract",
                                "evidence": {"schema_sha256": "0" * 64},
                            }
                        ],
                    },
                    {
                        "accepted": True,
                        "status": "verified",
                        "checks": [
                            {
                                "source": "run_artifact",
                                "status": "passed",
                                "evidence": {
                                    "run_id": child_id,
                                    "artifact_id": "art-1",
                                    "sha256": digest,
                                },
                            }
                        ],
                    },
                ],
            },
        },
    )
    persisted = store.repository.get(run.run_id)
    assert [artifact.name for artifact in persisted.artifacts] == ["发货单.xlsx"]
    assert persisted.metadata["artifact_count"] == 1

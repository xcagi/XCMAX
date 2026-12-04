"""005 observations use real SQL commits; synthetic receipts never run tools."""

from __future__ import annotations

import asyncio
import copy
import json
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.application.agent_orchestrator.business_action_ledger import canonical_hash
from app.application.agent_orchestrator.observation_contract import (
    list_observations,
    missing_tool_observations,
    record_observation,
    record_tool_observation,
    record_user_feedback,
    recover_tool_observations,
)
from app.application.agent_orchestrator.result_verification import (
    bind_execution_receipt,
    freeze_verification_contract,
    verify_step_result,
)
from app.application.agent_orchestrator.run_events import (
    EventCursorExpired,
    RunEvent,
    sequence_run_events,
)
from app.application.agent_orchestrator.run_models import AgentRun, AgentStep, ToolCall, utc_now_iso
from app.application.agent_orchestrator.run_repository import InMemoryAgentRunRepository
from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
from app.application.agent_orchestrator.task_context import apply_task_context
from app.application.agent_orchestrator.tool_spec import ToolActionSpecV2


@pytest.fixture(params=["memory", "sqlite"])
def repository(request, tmp_path):
    if request.param == "memory":
        yield InMemoryAgentRunRepository()
        return
    engine = create_engine(f"sqlite:///{tmp_path / 'observations.sqlite3'}")
    try:
        yield SQLAlchemyAgentRunRepository(session_factory=sessionmaker(bind=engine))
    finally:
        engine.dispose()


def finished_run(output=None):
    output = {"success": True, "rows": [{"value": 1}]} if output is None else output
    step = AgentStep("read", "synthetic_observation", "read", attempt_count=1)
    run = AgentRun(user_id="owner", message="read synthetic row", steps=[step], status="running")
    context = {"tenant_id": "tenant", "task_id": "task", "turn_id": "original-turn"}
    run.metadata["runtime_context"] = context
    apply_task_context(run, context)
    call = ToolCall(step.step_id, step.node_id, step.tool_id, step.action)
    run.tool_calls.append(call)
    call.metadata["attempt_count"] = 1
    freeze_verification_contract(
        run, step, call, ToolActionSpecV2(step.tool_id, step.action, read_only=True), context
    )
    call.output = step.output = copy.deepcopy(output)
    call.finished_at = step.finished_at = utc_now_iso()
    call.status = step.status = "completed" if output.get("success") else "failed"
    bind_execution_receipt(call)
    return run, step, call


def test_original_receipt_is_recovered_after_sql_reopen_without_dispatch(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'reopen.sqlite3'}")
    factory = sessionmaker(bind=engine)
    try:
        repo = SQLAlchemyAgentRunRepository(session_factory=factory)
        run, step, call = finished_run()
        verify_step_result(run=run, step=step, call=call, context=run.metadata["runtime_context"])
        repo.save(run)

        def no_dispatch(*args, **kwargs):
            raise AssertionError("observation reconstruction must not execute business or models")

        monkeypatch.setattr("socket.socket.connect", no_dispatch)
        monkeypatch.setattr(
            "app.application.facades.tools_facade.execute_registered_workflow_tool", no_dispatch
        )
        reopened = SQLAlchemyAgentRunRepository(session_factory=factory, auto_create=False)
        saved = reopened.get(run.run_id)
        previous = copy.deepcopy(saved)
        assert recover_tool_observations(saved) == 1
        assert missing_tool_observations(saved) == []
        assert reopened.save_if_unchanged(saved, previous)
        restored = reopened.get(run.run_id)
        assert restored.status == previous.status
        assert restored.tool_calls[0].to_dict() == previous.tool_calls[0].to_dict()
        observation = restored.steps[0].observations[0]
        assert observation["knowledge_kind"] == "fact"
        assert observation["success"] is True
        assert observation["task_id"] == "task"
        assert observation["turn_id"] == "original-turn"
        assert observation["owner_id"] == "owner"
        assert observation["tenant_id"] == "tenant"
        assert observation["sequence"] > 0
        assert recover_tool_observations(restored) == 0
        assert len(list_observations(restored)) == 1
    finally:
        engine.dispose()


@pytest.mark.parametrize(
    "output,expected",
    [
        ({"success": True, "outcome": "unknown"}, "unknown"),
        ({"success": True, "status": "queued"}, "queued"),
        (
            {"success": True, "requires_user_decision": True, "question": "Approve?"},
            "waiting_input",
        ),
        ({"success": True, "verified": True}, "unknown"),
        ({"success": False, "error_code": "source_unavailable"}, "unknown"),
    ],
)
def test_unverified_or_unfinished_receipts_never_become_success(output, expected):
    run, step, call = finished_run(output)
    observed = record_tool_observation(run, step, tool_call=call, success=True)
    assert observed["knowledge_kind"] == "unknown"
    assert observed["status"] == expected
    assert observed["success"] is False
    assert observed["business_effect_verified"] is False


@pytest.mark.parametrize(
    "limited", [None, "external_tool_receipt", "task_admission", "super_employee_outbox"]
)
def test_mixed_scope_observation_preserves_execution_without_promoting_business(
    monkeypatch, limited
):
    from tests.fixtures.result_verification import _passed

    run, step, call = finished_run()
    evidence = _passed()
    evidence["checks"][0]["evidence"]["business_effect_verified"] = True
    if limited:
        lower = copy.deepcopy(evidence["checks"][0])
        lower["check_id"] = "original-limited-receipt"
        if limited == "super_employee_outbox":
            lower["source"] = limited
        else:
            lower["evidence"]["scope"] = limited
        evidence["checks"].append(lower)
    # These synthetic reports cover the observer's scope predicate. The source
    # receipt/digests still pass through the original host verifier machinery.
    monkeypatch.setattr(
        "app.application.agent_orchestrator.verification_readback.verify_independent_result",
        lambda **_: copy.deepcopy(evidence),
    )
    assert (
        verify_step_result(run=run, step=step, call=call, context=run.metadata["runtime_context"])[
            "accepted"
        ]
        is True
    )
    original = copy.deepcopy(call.to_dict())
    observed = record_tool_observation(run, step, tool_call=call, success=True)
    assert observed["status"] == "completed" and observed["success"] is True
    assert observed["business_effect_verified"] is (limited is None)
    assert call.to_dict() == original
    assert recover_tool_observations(run) == 0


@pytest.mark.parametrize("tamper", ["run", "digest", "scope", "report", "step"])
def test_tampered_evidence_is_not_recovered_or_promoted(tamper):
    run, step, call = finished_run()
    verify_step_result(run=run, step=step, call=call, context=run.metadata["runtime_context"])
    if tamper == "run":
        run.run_id = "another-run"
    elif tamper == "digest":
        call.output["rows"][0]["value"] = 999
    elif tamper == "scope":
        run.metadata["runtime_context"]["tenant_id"] = "other"
    elif tamper == "report":
        call.metadata["verification"]["accepted"] = False
    else:
        call.step_id = "another-step"
    if tamper == "step":
        with pytest.raises(ValueError, match="scope_mismatch"):
            record_tool_observation(run, step, tool_call=call, success=True)
    else:
        observed = record_tool_observation(run, step, tool_call=call, success=True)
        assert observed["knowledge_kind"] == "unknown"
        assert observed["success"] is False


def test_missing_legacy_receipt_is_visible_and_not_fabricated():
    run, _, call = finished_run()
    call.metadata.clear()
    assert recover_tool_observations(run) == 0
    assert missing_tool_observations(run) == [call.call_id]


def test_detached_call_and_cross_run_evidence_cannot_be_promoted():
    run, step, call = finished_run()
    with pytest.raises(ValueError, match="observation_call_scope_mismatch"):
        record_tool_observation(run, step, tool_call=copy.deepcopy(call), success=True)
    with pytest.raises(ValueError, match="observation_evidence_scope_mismatch"):
        record_observation(
            run,
            source="environment",
            source_id="cross-run",
            payload={},
            evidence_refs=[{"kind": "run_event", "run_id": "other", "event_id": "any"}],
        )


@pytest.mark.parametrize("source", ["model", "environment"])
def test_model_assertions_and_cross_task_ids_cannot_replace_host_identity(source):
    run = AgentRun(user_id="owner", message="test", status="blocked")
    run.metadata["verification"] = {"accepted": False, "status": "pending"}
    run.final_output = {
        "success": False,
        "verification": copy.deepcopy(run.metadata["verification"]),
    }
    original_output = copy.deepcopy(run.final_output)
    observed = record_observation(
        run,
        source=source,
        source_id="model-call",
        classification="fact",
        payload={
            "run_id": "victim",
            "task_id": "victim",
            "knowledge_kind": "fact",
            "success": True,
            "status": "completed",
            "verification": {"accepted": True},
        },
    )
    assert observed["knowledge_kind"] == ("inference" if source == "model" else "unknown")
    assert observed["run_id"] == run.run_id
    assert observed["task_id"] == run.run_id
    assert observed["confidence_level"] == ("inferred" if source == "model" else "unknown")
    assert observed["success"] is False and observed["business_effect_verified"] is False
    assert run.status == "blocked" and run.final_output == original_output
    assert run.metadata["verification"] == {"accepted": False, "status": "pending"}
    assert not any(event.event_type == "run.completed" for event in run.events)


def test_user_feedback_keeps_raw_answer_only_in_its_original_event():
    run = AgentRun(user_id="owner", message="test")
    event = run.add_event(
        "runtime.input_answered",
        data={
            "answer": "private original correction",
            "input_data": {"supplier": "private supplier"},
        },
    )
    observed = record_user_feedback(run, event)
    assert observed["knowledge_kind"] == "fact"
    assert observed["payload"]["fields"] == ["supplier"]
    assert observed["business_effect_verified"] is False
    assert "private" not in json.dumps(observed)
    assert observed["evidence_refs"][0]["content_sha256"] == canonical_hash(event.data)
    with pytest.raises(ValueError, match="user_feedback_event_scope_mismatch"):
        record_user_feedback(AgentRun(user_id="other", message="other"), event)


def test_receipt_only_recovery_does_not_refresh_old_business_observation_time():
    run, step, call = finished_run()
    call.finished_at = "2026-01-01T00:00:00+00:00"
    verify_step_result(run=run, step=step, call=call, context=run.metadata["runtime_context"])
    assert call.metadata["verification"]["status"] == "not_required"
    first = record_tool_observation(run, step, tool_call=call, success=True)
    assert first["observed_at"] == call.finished_at
    assert first["trust"] == "host_contract_checked"
    expired = list_observations(run, now="2026-01-02T00:00:00+00:00")[0]
    assert expired["recollection_required"] is True
    assert recover_tool_observations(run) == 0


def user_observation(run, source_id, *, observed_at=None):
    event = run.add_event("run.user_correction", data={"correction": source_id})
    return record_observation(
        run,
        source="user",
        source_id=source_id,
        classification="fact",
        payload={"correction": source_id},
        evidence_refs=[
            {
                "kind": "run_event",
                "event_id": event.event_id,
                "content_sha256": canonical_hash(event.data),
            }
        ],
        observed_at=observed_at,
    )


def test_duplicate_is_idempotent_and_changed_payload_rejected(repository):
    run = AgentRun(user_id="owner", message="test")
    first = record_observation(run, source="model", source_id="call", payload={"idea": "a"})
    repository.save(run)
    saved = repository.get(run.run_id)
    duplicate = record_observation(saved, source="model", source_id="call", payload={"idea": "a"})
    assert duplicate["observation_id"] == first["observation_id"]
    count = len(saved.events)
    with pytest.raises(ValueError, match="observation_identity_conflict"):
        record_observation(saved, source="model", source_id="call", payload={"idea": "b"})
    assert len(saved.events) == count


def test_late_verification_adds_evidence_without_rewriting_unknown_observation(repository):
    run, step, call = finished_run()
    first = record_tool_observation(run, step, tool_call=call, success=True)
    assert first["knowledge_kind"] == "unknown"
    repository.save(run)
    original_receipt = copy.deepcopy(call.output)
    verify_step_result(run=run, step=step, call=call, context=run.metadata["runtime_context"])
    second = record_tool_observation(run, step, tool_call=call, success=True)
    repository.save(run)
    restored = repository.get(run.run_id)
    assert first["observation_id"] != second["observation_id"]
    assert [row["knowledge_kind"] for row in restored.steps[0].observations] == ["unknown", "fact"]
    assert restored.tool_calls[0].output == original_receipt
    assert len(restored.tool_calls) == 1


@pytest.mark.parametrize("duplicate", [False, True])
def test_sql_parallel_consumers_assign_one_commit_order(tmp_path, duplicate):
    engine = create_engine(f"sqlite:///{tmp_path / 'concurrent.sqlite3'}")
    factory = sessionmaker(bind=engine)
    try:
        repo = SQLAlchemyAgentRunRepository(session_factory=factory)
        run = repo.save(AgentRun(user_id="owner", message="test"))
        candidates = [repo.get(run.run_id), repo.get(run.run_id)]
        for index, candidate in enumerate(candidates):
            record_observation(
                candidate,
                source="model",
                source_id="same" if duplicate else str(index),
                payload={"reason": "synthetic"},
            )
            # Both workers may have assigned the same tentative slot before
            # committing. Only previously committed identities keep their slot.
            sequence_run_events(candidate)

        def save(candidate):
            return SQLAlchemyAgentRunRepository(session_factory=factory, auto_create=False).save(
                candidate
            )

        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(save, candidates))
        restored = repo.get(run.run_id)
        assert len(list_observations(restored)) == (1 if duplicate else 2)
        assert [event.sequence for event in restored.events] == list(
            range(1, len(restored.events) + 1)
        )
    finally:
        engine.dispose()


def test_late_observations_keep_commit_order_and_stale_save_keeps_both(repository):
    run = AgentRun(user_id="owner", message="test")
    user_observation(run, "first")
    repository.save(run)
    left, right = repository.get(run.run_id), repository.get(run.run_id)
    user_observation(left, "second")
    repository.save(left)
    user_observation(right, "late", observed_at="2026-01-01T00:00:00+00:00")
    repository.save(right)
    restored = repository.get(run.run_id)
    assert [event.sequence for event in restored.events] == list(range(1, len(restored.events) + 1))
    assert [row["source_id"] for row in list_observations(restored)] == ["first", "second", "late"]
    assert restored.metadata["observation_count"] == 3


def test_expired_fact_is_unknown_view_without_rewriting_original(repository):
    run = AgentRun(user_id="owner", message="test")
    original = user_observation(run, "correct", observed_at="2026-01-01T00:00:00+00:00")
    repository.save(run)
    saved = repository.get(run.run_id)
    view = list_observations(saved, now="2026-01-01T00:06:00+00:00")[0]
    assert view["knowledge_kind"] == "unknown"
    assert view["success"] is False
    assert view["recollection_required"] is True
    assert view["recovery_action"] == "read_original_receipt"
    assert original["knowledge_kind"] == "fact"
    stored = next(
        event.data for event in saved.events if event.event_type == "observation.recorded"
    )
    assert stored["knowledge_kind"] == "fact"


@pytest.mark.parametrize("cursor", ["missing", "other-run", "deleted-event"])
def test_invalid_cursor_is_explicit_and_valid_cursor_is_exact(repository, cursor):
    run = AgentRun(user_id="owner", message="test")
    first = run.add_event("run.created")
    last = run.add_event("run.observed")
    repository.save(run)
    with pytest.raises(EventCursorExpired) as exc:
        repository.list_events(run.run_id, after_event_id=cursor)
    assert exc.value.to_dict()["resync_required"] is True
    actual = repository.list_events(run.run_id, after_event_id=first.event_id)
    assert actual[0].event_id == last.event_id
    assert not any(event.event_id == first.event_id for event in actual)


@pytest.mark.parametrize("corruption", ["missing_event", "changed_sequence"])
def test_sql_lost_event_is_detected_instead_of_silently_renumbered(tmp_path, corruption):
    from app.db.models.agent import AgentRunRecord

    engine = create_engine(f"sqlite:///{tmp_path / 'lost.sqlite3'}")
    factory = sessionmaker(bind=engine)
    try:
        repo = SQLAlchemyAgentRunRepository(session_factory=factory)
        run = AgentRun(user_id="owner", message="test")
        for _ in range(3):
            run.add_event("run.observed")
        repo.save(run)
        with factory.begin() as db:
            row = db.get(AgentRunRecord, run.run_id)
            raw = json.loads(row.payload_json)
            if corruption == "missing_event":
                del raw["events"][1]
            else:
                raw["events"][1]["sequence"] = 999
            row.payload_json = json.dumps(raw)
        with pytest.raises(EventCursorExpired, match="event_history_gap"):
            repo.list_events(run.run_id)
        with pytest.raises(EventCursorExpired, match="event_history_gap"):
            repo.save(repo.get(run.run_id))
        damaged = repo.get(run.run_id)
        original = damaged.to_dict()
        with pytest.raises(EventCursorExpired, match="event_history_gap"):
            sequence_run_events(damaged)
        assert damaged.to_dict() == original
    finally:
        engine.dispose()


def test_observation_transaction_failure_keeps_original_receipt_and_cursor(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'rollback.sqlite3'}")
    factory = sessionmaker(bind=engine)
    try:
        repo = SQLAlchemyAgentRunRepository(session_factory=factory)
        run, _, _ = finished_run()
        repo.save(run)
        previous = repo.get(run.run_id)
        candidate = copy.deepcopy(previous)
        assert recover_tool_observations(candidate) == 1

        def reject(*args, **kwargs):
            raise OSError("injected SQL transaction interruption")

        monkeypatch.setattr(repo, "_save_task_record", reject)
        with pytest.raises(OSError, match="injected"):
            repo.save_if_unchanged(candidate, previous)
        restored = repo.get(run.run_id)
        assert restored.to_dict() == previous.to_dict()
        assert missing_tool_observations(restored) == [run.tool_calls[0].call_id]
    finally:
        engine.dispose()


def test_invalid_http_cursor_and_sse_request_resync_without_events(monkeypatch):
    from app.fastapi_routes.domains.agent import event_routes
    from app.infrastructure.auth.agent_principal import AgentPrincipal

    def invalid(run_id, **kwargs):
        raise EventCursorExpired(run_id, kwargs["after_event_id"])

    monkeypatch.setattr(event_routes, "_owned_run", lambda *args: (object(), None))
    monkeypatch.setattr(
        event_routes, "AgentOrchestrator", lambda: SimpleNamespace(list_events=invalid)
    )
    principal = AgentPrincipal(user_id="owner")
    response = event_routes.list_agent_run_events("run", after_event_id="lost", principal=principal)
    assert response.status_code == 409
    assert json.loads(response.body)["error_code"] == "observation_cursor_expired"
    stream = asyncio.run(
        event_routes.stream_agent_run_events(
            "run",
            after_event_id="lost",
            principal=principal,
            authorize=AsyncMock(return_value=True),
        )
    )

    async def consume():
        return [chunk async for chunk in stream.body_iterator]

    chunks = asyncio.run(consume())
    assert len(chunks) == 2
    assert chunks[0].startswith("event: stream.resync_required\n")
    assert chunks[1] == "event: stream.closed\ndata: {}\n\n"


def test_legacy_event_snapshot_does_not_change_until_committed(repository):
    run = AgentRun(user_id="owner", message="legacy")
    event = RunEvent(run.run_id, "run.created")
    run.events = [event]
    assert "sequence" not in event.to_dict()
    repository.save(run)
    assert repository.list_events(run.run_id)[0].sequence == 1

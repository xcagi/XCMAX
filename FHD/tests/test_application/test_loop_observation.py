"""SQL audit completeness and controlled SDK observation, not real-model acceptance."""

from __future__ import annotations

import asyncio
import copy
import json

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.application.agent_orchestrator.run_events import RunEvent
from app.application.agent_orchestrator.run_models import AgentRun, agent_run_from_dict
from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
from app.application.agent_orchestrator.trace_observation import (
    inspect_observation,
    record_runtime_exit,
    record_runtime_progress,
    record_sdk_event,
)
from tests.fixtures.xiaox_goal_review import receipt
from tests.fixtures.xiaox_runtime import Store, Transport, completed, event
from tests.fixtures.xiaox_runtime import setup_runtime as setup_runtime


def _run():
    run = AgentRun(user_id="owner", message="Inspect the original authorized result")
    run.add_event("run.created")
    run.metadata["xiaox_runtime"] = {}
    return run


def _observe(run, method, payload=None, **kwargs):
    return record_sdk_event(
        run, run.metadata["xiaox_runtime"], event(method, payload, **kwargs), round_number=1
    )


def _complete(run):
    _observe(run, "turn/started", {"turn": {"status": "inProgress"}})
    _observe(run, "item/started", {"item": {"id": "call", "type": "mcpToolCall"}})
    _observe(run, "item/completed", {"item": {"id": "call", "type": "mcpToolCall"}})
    _observe(run, "turn/completed", {"turn": {"status": "completed"}})
    run.add_event("runtime.xiaox.finished", data={"runtime_status": "completed"})
    record_runtime_exit(
        run,
        {"exit_status": "completed", "thread_id": "thread-one", "turn_id": "turn-one"},
        [],
    )
    return run


def test_sql_reopen_and_late_writer_keep_all_unsampled_events_ordered(tmp_path, monkeypatch):
    monkeypatch.setenv("XCAGI_GENAI_TRACE_ENABLED", "0")
    monkeypatch.setenv("XCAGI_GENAI_TRACE_SAMPLE_RATE", "0")
    engine = create_engine(f"sqlite:///{tmp_path / 'observation.db'}")
    factory = sessionmaker(bind=engine)
    repository = SQLAlchemyAgentRunRepository(session_factory=factory)
    try:
        initial = repository.save(_run())
        first, second = repository.get(initial.run_id), repository.get(initial.run_id)
        first.add_event("tool.started", data={"call_id": "approved-original"})
        committed = repository.save(first)
        original = [row.to_dict() for row in committed.events]
        second.add_event("runtime.progress", data={"receipt_id": "independent"})
        repository.save(second)
        reopened = SQLAlchemyAgentRunRepository(session_factory=factory, auto_create=False)
        actual = reopened.get(initial.run_id)
        assert [row.to_dict() for row in actual.events[: len(original)]] == original
        assert actual.events[-1].event_type == "runtime.progress"
        assert inspect_observation(actual)["status"] == "PASS"
        assert [row.data["observation"]["sequence"] for row in actual.events] == list(
            range(1, len(actual.events) + 1)
        )
    finally:
        engine.dispose()


def test_native_replay_keeps_original_id_and_detects_conflicting_payload():
    original = _run()
    data = _observe(original, "turn/started", {"turn": {"status": "inProgress"}})
    replayed = agent_run_from_dict(json.loads(json.dumps(original.to_dict())))
    assert _observe(replayed, "turn/started", {"turn": {"status": "inProgress"}}) is None
    assert len(replayed.events) == len(original.events)
    assert replayed.events[-1].to_dict() == original.events[-1].to_dict()
    assert replayed.metadata["loop_observation"]["duplicate_deliveries"] == 1
    assert _observe(replayed, "turn/started", {"turn": {"status": "failed"}}) is None
    assert "native_identity_conflict" in {
        item["code"] for item in inspect_observation(replayed)["findings"]
    }
    assert data["status"] == "inProgress"


@pytest.mark.parametrize(
    ("mutate", "expected"),
    [
        (lambda run: run.events.pop(1), "event_missing"),
        (lambda run: run.events.reverse(), "event_out_of_order"),
        (lambda run: run.events.append(copy.deepcopy(run.events[1])), "event_duplicate"),
        (lambda run: run.events[1].data.update(trace_id="f" * 32), "event_correlation_broken"),
        (lambda run: run.events[1].data.update(run_id="other"), "event_correlation_broken"),
        (lambda run: run.events[1].data.update(task_id="other"), "event_correlation_broken"),
        (lambda run: run.events.pop(), "checkpoint_evidence_missing"),
        (
            lambda run: run.events[1].data.update(observation="corrupt"),
            "observation_envelope_invalid",
        ),
        (
            lambda run: run.events[1].data["observation"].update(sequence="2"),
            "event_sequence_discontinuous",
        ),
    ],
)
def test_lost_duplicate_out_of_order_and_foreign_evidence_never_passes(mutate, expected):
    run = _complete(_run())
    assert inspect_observation(run)["status"] == "PASS"
    mutate(run)
    report = inspect_observation(run)
    assert report["status"] == "FAIL"
    assert expected in {item["code"] for item in report["findings"]}


def test_terminal_sdk_success_requires_closed_original_round():
    run = _run()
    _observe(run, "turn/started", {"turn": {"status": "inProgress"}})
    assert inspect_observation(run)["status"] == "BLOCKED"
    run.add_event("runtime.xiaox.finished", data={"runtime_status": "completed"})
    record_runtime_exit(run, {"thread_id": "thread-one", "turn_id": "turn-one"}, [])
    assert "turn_completion_missing" in {
        item["code"] for item in inspect_observation(run)["findings"]
    }


def test_loss_of_every_native_callback_cannot_certify_successful_execution():
    from app.application.agent_orchestrator.run_trace_quality import grade_trace

    run = _run()
    run.add_event("runtime.xiaox.started", data={"thread_id": "thread-one"})
    run.add_event("runtime.xiaox.finished", data={"runtime_status": "completed"})
    record_runtime_exit(run, {"thread_id": "thread-one", "exit_status": "completed"}, [])
    assert "native_round_evidence_missing" in {
        item["code"] for item in inspect_observation(run)["findings"]
    }
    assert grade_trace(run)["checks"]["observation_complete"] == "FAIL"


def test_legacy_prefix_is_not_silently_certified_complete():
    run = AgentRun(user_id="owner", message="legacy")
    run.events.append(RunEvent(run_id=run.run_id, event_type="run.created"))
    run.add_event("runtime.observed")
    report = inspect_observation(run)
    assert report["status"] == "BLOCKED" and report["legacy_event_count"] == 1


def test_structured_plan_keeps_versions_and_constraints_without_private_text():
    run = _run()
    run.metadata.update(
        runtime_goal_digest="original-goal",
        runtime_goal_contract={"scope": {"constraints": {"customer": "PRIVATE_CONSTRAINT"}}},
    )
    _observe(run, "turn/started")
    for status in ("pending", "completed"):
        _observe(
            run,
            "turn/plan/updated",
            {
                "explanation": "PRIVATE_REASONING",
                "plan": [{"step": "PRIVATE_STEP", "status": status}],
            },
        )
    plans = [row for row in run.events if row.event_type.endswith("plan.updated")]
    assert [row.data["plan_version"] for row in plans] == [1, 2]
    assert plans[0].data["constraints_digest"] == plans[1].data["constraints_digest"]
    assert plans[0].data["plan_digest"] != plans[1].data["plan_digest"]
    assert plans[1].data["step_status_counts"] == {"completed": 1}
    assert "PRIVATE_" not in json.dumps([row.to_dict() for row in run.events])
    assert _observe(run, "item/reasoning/textDelta", {"delta": "PRIVATE_CHAIN"}) is None


def test_progress_requires_new_verified_original_receipt():
    run = _run()
    actual = receipt()
    record_runtime_progress(run, [actual], turn_id="first")
    assert run.events[-1].data["progress_kind"] == "verified_receipt_change"
    record_runtime_progress(run, [copy.deepcopy(actual)], turn_id="second")
    assert run.events[-1].data["progress_kind"] == "no_verified_progress"
    unknown = copy.deepcopy(actual)
    unknown["state"] = "unknown"
    record_runtime_progress(run, [unknown], turn_id="third")
    assert run.events[-1].data["unsettled_receipt_count"] == 1
    assert not run.events[-1].data["verified_receipt_digests"]
    assert not run.events[-1].data["changed_receipt_ids"]


def test_actual_runtime_automatically_records_round_and_independent_exit(setup_runtime):
    invoke, _ = setup_runtime
    store = Store()
    events = completed("private final reply")
    events.insert(1, event("item/started", {"item": {"id": "message-one", "type": "agentMessage"}}))
    events.insert(
        2, event("turn/plan/updated", {"plan": [{"step": "PRIVATE_PLAN", "status": "completed"}]})
    )
    result = asyncio.run(invoke(store, Transport(store, events), completion_mode="reply"))
    assert result["ok"] and result["observation_integrity"]["status"] == "PASS"
    assert result["observation_integrity"]["round_count"] == 1
    assert store.run.metadata["trace_quality_contract"]["rules"]
    terminal = store.run.events[-1]
    assert terminal.event_type == "runtime.xiaox.finished"
    assert terminal.data["verification_status"] == "verified"
    assert terminal.data["verification_digest"]
    assert terminal.data["verified_receipt_count"] == 0
    assert terminal.data["business_completed"] is False
    assert "PRIVATE_PLAN" not in repr(result["trajectory"])
    assert "private final reply" not in repr(result["trajectory"])


@pytest.mark.parametrize("terminal", ["timed_out", "succeeded"])
def test_late_sdk_finish_preserves_canonical_terminal_winner(setup_runtime, terminal):
    invoke, _ = setup_runtime
    store = Store(rows=[receipt()])
    original_receipts = copy.deepcopy(store.rows)

    class TerminalWinnerTransport(Transport):
        async def __aexit__(self, *exc):
            # A separate control/receipt owner wins after the SDK turn but
            # before this coordinator's late final projection reads the run.
            store.run.status = terminal
            store.run.add_event(f"run.{terminal}", data={"source": "independent_test_owner"})
            await super().__aexit__(*exc)

    transport = TerminalWinnerTransport(store)
    result = asyncio.run(invoke(store, transport))
    assert store.run.status == terminal
    assert result["execution_state"] == terminal
    assert result["ok"] is False
    assert store.rows == original_receipts
    assert len(transport.inputs) == len(transport.started) == 1
    assert store.run.metadata["xiaox_runtime"]["coordinator_active"] is False

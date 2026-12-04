"""SQL audit completeness and controlled SDK observation, not real-model acceptance."""

from __future__ import annotations

import asyncio
import copy
import json
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.application.agent_orchestrator.run_events import RunEvent
from app.application.agent_orchestrator.run_models import AgentRun, agent_run_from_dict
from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
from app.application.agent_orchestrator.trace_observation import (
    ENVELOPE_KEY,
    inspect_observation,
    record_runtime_exit,
    record_runtime_progress,
    record_sdk_event,
)
from app.infrastructure.xiaox.binding import XiaoxBindingError
from tests.fixtures.xiaox_goal_review import receipt
from tests.fixtures.xiaox_runtime import Store, Transport, completed, event
from tests.fixtures.xiaox_runtime import setup_runtime as setup_runtime
from tests.test_application.test_enterprise_outcomes import runtime as runtime


def _run():
    run = AgentRun(user_id="owner", message="Inspect the original authorized result")
    run.add_event("run.created")
    run.metadata["xiaox_runtime"] = {"thread_id": "thread-one", "generation": 1}
    return run


def _observe(run, method, payload=None, **kwargs):
    if payload is None and method == "turn/started":
        payload = {"turn": {"status": "inProgress"}}
    return record_sdk_event(
        run, run.metadata["xiaox_runtime"], event(method, payload, **kwargs), round_number=1
    )


def _complete(run):
    _observe(run, "turn/started", {"turn": {"status": "inProgress"}})
    for method, status in (("item/started", "inProgress"), ("item/completed", "completed")):
        _observe(run, method, {"item": {"id": "call", "type": "mcpToolCall", "status": status}})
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
        assert [row.data[ENVELOPE_KEY]["sequence"] for row in actual.events] == list(
            range(1, len(actual.events) + 1)
        )
    finally:
        engine.dispose()


def test_native_replay_keeps_original_id_and_detects_conflicting_payload():
    original = _run()
    data = _observe(original, "turn/started", {"turn": {"status": "inProgress"}})
    replayed = agent_run_from_dict(json.loads(json.dumps(original.to_dict())))
    before = copy.deepcopy(replayed.to_dict())
    assert _observe(replayed, "turn/started", {"turn": {"status": "inProgress"}}) is None
    assert len(replayed.events) == len(original.events)
    assert replayed.events[-1].to_dict() == original.events[-1].to_dict()
    assert replayed.to_dict() == before
    with pytest.raises(XiaoxBindingError) as raised:
        _observe(replayed, "turn/started", {"turn": {"status": "inProgress", "changed": True}})
    assert raised.value.code == "runtime_event_conflict"
    assert replayed.to_dict() == before
    assert data["status"] == "inProgress"
    assert data["protocol"] == "xiaox.lifecycle.v1"
    assert (data["generation"], data["host_attempt"]) == (1, 1)


def test_native_lifecycle_and_feedback_share_sql_order_after_stale_save_and_restart(tmp_path):
    from app.application.agent_orchestrator.observation_contract import record_observation

    path = f"sqlite:///{tmp_path / 'combined-observation.db'}"
    engine = create_engine(path)
    try:
        repository = SQLAlchemyAgentRunRepository(session_factory=sessionmaker(bind=engine))
        saved = repository.save(_run())
        current, stale = repository.get(saved.run_id), repository.get(saved.run_id)
        previous = copy.deepcopy(current)
        _complete(current)
        assert repository.save_if_unchanged(current, previous)
        committed = repository.get(saved.run_id)
        original = [row.to_dict() for row in committed.events]
        record_observation(
            stale, source="model", source_id="original-feedback", payload={"idea": "a"}
        )
        repository.save(stale)
    finally:
        engine.dispose()
    engine = create_engine(path)
    try:
        reopened = SQLAlchemyAgentRunRepository(
            session_factory=sessionmaker(bind=engine), auto_create=False
        )
        actual = reopened.get(saved.run_id)
        assert [row.to_dict() for row in actual.events[: len(original)]] == original
        assert (
            actual.metadata["xiaox_runtime"]["lifecycle"]
            == committed.metadata["xiaox_runtime"]["lifecycle"]
        )
        assert inspect_observation(actual)["status"] == "PASS"
        assert inspect_observation(actual)["round_count"] == 1
        assert (
            [row.sequence for row in actual.events]
            == [row.data[ENVELOPE_KEY]["sequence"] for row in actual.events]
            == list(range(1, len(actual.events) + 1))
        )
        before = copy.deepcopy(actual.to_dict())
        record_observation(
            actual, source="model", source_id="original-feedback", payload={"idea": "a"}
        )
        assert _observe(actual, "turn/completed", {"turn": {"status": "completed"}}) is None
        assert actual.to_dict() == before
        assert len([row for row in actual.events if row.event_type == "observation.recorded"]) == 1
        assert not actual.tool_calls
    finally:
        engine.dispose()


def test_loop_stamp_preserves_frozen_business_payload_across_restart_and_lost_ack(runtime):
    from tests.test_application.test_enterprise_outcome_recovery import KEY, recover
    from tests.test_application.test_enterprise_outcomes import snapshot

    runtime.repo.save(runtime.run)
    propose, lost_ack = runtime.memory.propose_memory_candidate, []

    def commit_without_ack(*args, **kwargs):
        result = propose(*args, **kwargs)
        if not lost_ack:
            lost_ack.append(result["candidate"]["memory_id"])
            raise OSError("original memory committed; acknowledgement lost")
        return result

    runtime.service.memory_service = SimpleNamespace(
        propose_memory_candidate=commit_without_ack,
        _store=runtime.memory._store,
        list_memories=runtime.memory.list_memories,
    )
    assert recover(runtime) == 1
    first = runtime.repo.get(runtime.run.run_id)
    business = next(row for row in first.events if row.event_type == "enterprise.outcome_observed")
    assert (
        business.data["observation"].get("observation_id") == first.metadata[KEY]["observation_id"]
    )
    assert business.data["observation"]["after"]["value"] == "2"
    assert business.data["_loop_observation"]["protocol"] == "agent-loop-observation.v1"
    assert business.data["_loop_observation"]["sequence"] == business.sequence
    frozen = copy.deepcopy(business.to_dict())
    old_engine = runtime.sessions.kw["bind"]
    url = str(old_engine.url)
    old_engine.dispose()
    engine = create_engine(url)
    try:
        reopened = SQLAlchemyAgentRunRepository(
            session_factory=sessionmaker(bind=engine), auto_create=False
        )
        runtime.state["after"] = snapshot(0, seconds=-1)
        assert recover(runtime, repository=reopened, now=1011) == 1
        final = reopened.get(first.run_id)
        persisted = next(row for row in final.events if row.event_id == business.event_id)
        assert persisted.to_dict() == frozen
        assert final.metadata[KEY]["status"] == "recorded"
        assert final.metadata[KEY]["observation_id"] == first.metadata[KEY]["observation_id"]
        assert final.steps == first.steps and final.tool_calls == first.tool_calls
        memories = runtime.memory.list_memories(runtime.owner)
        assert len(memories) == 1 and memories[0]["memory_id"] == lost_ack[0]
        assert memories[0]["value"]["after"]["value"] == "2"
        assert inspect_observation(final)["status"] == "PASS"
    finally:
        engine.dispose()


@pytest.mark.parametrize("changed", ["revoked", "generation", "attempt", "terminal", "thread"])
def test_plan_observation_cannot_bypass_native_authority_or_revive_closed_turn(changed):
    run = _run()
    _observe(run, "turn/started")
    metadata = run.metadata["xiaox_runtime"]
    if changed == "revoked":
        metadata["revoked"] = True
    elif changed == "generation":
        metadata["generation"] += 1
    elif changed == "attempt":
        metadata["lifecycle"]["turns"]["turn-one"]["host_attempt"] += 1
    elif changed == "terminal":
        _observe(run, "turn/completed", {"turn": {"status": "completed"}})
    else:
        metadata["thread_id"] = "other-thread"
    before = copy.deepcopy(run.to_dict())
    with pytest.raises(XiaoxBindingError) as raised:
        _observe(run, "turn/plan/updated", {"plan": [{"step": "private", "status": "completed"}]})
    assert raised.value.code == "runtime_event_conflict"
    assert run.to_dict() == before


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
            lambda run: run.events[1].data.update({ENVELOPE_KEY: "corrupt"}),
            "observation_envelope_invalid",
        ),
        (
            lambda run: run.events[1].data[ENVELOPE_KEY].update(sequence="2"),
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
    from app.application.agent_orchestrator.trace_observation import grade_trace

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


def test_committed_legacy_loop_envelope_is_read_without_rewriting_business_fields(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'legacy-loop-envelope.db'}")
    try:
        repository = SQLAlchemyAgentRunRepository(session_factory=sessionmaker(bind=engine))
        legacy = _run()
        first = legacy.events[0]
        first.data["observation"] = first.data.pop(ENVELOPE_KEY)
        repository.save(legacy)
        saved = repository.get(legacy.run_id)
        prefix = [row.to_dict() for row in saved.events]
        assert ENVELOPE_KEY not in prefix[0]["data"]
        assert inspect_observation(saved)["status"] == "PASS"
        saved.add_event(
            "runtime.observed", data={"observation": {"protocol": "business.v1", "amount": 17}}
        )
        repository.save(saved)
        reopened = SQLAlchemyAgentRunRepository(
            session_factory=sessionmaker(bind=engine), auto_create=False
        ).get(legacy.run_id)
        assert [row.to_dict() for row in reopened.events[: len(prefix)]] == prefix
        assert reopened.events[-1].data["observation"] == {"protocol": "business.v1", "amount": 17}
        assert inspect_observation(reopened)["status"] == "PASS"
    finally:
        engine.dispose()


@pytest.mark.parametrize(
    "business", ["original evidence", {"protocol": "business.v1", "sequence": 1}]
)
def test_business_observation_is_not_mistaken_for_a_legacy_loop_envelope(business):
    run = _run()
    run.events[0].data.pop(ENVELOPE_KEY)
    run.events[0].data["observation"] = business
    before = copy.deepcopy(run.to_dict())
    report = inspect_observation(run)
    assert report["status"] == "BLOCKED" and report["legacy_event_count"] == 1
    assert run.to_dict() == before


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


def test_original_sdk_plans_survive_sql_restart_and_late_save_without_exporting_text(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'decomposition-history.db'}")
    factory = sessionmaker(bind=engine)
    repository = SQLAlchemyAgentRunRepository(session_factory=factory)
    try:
        run = _run()
        _observe(run, "turn/started")
        first = {"plan": [{"step": "PRIVATE first plan", "status": "pending"}]}
        _observe(run, "turn/plan/updated", first)
        saved = repository.save(run)
        stale, current = repository.get(saved.run_id), repository.get(saved.run_id)
        previous = copy.deepcopy(current)
        revised = {"plan": [{"step": "PRIVATE revised plan", "status": "completed"}]}
        _observe(current, "turn/plan/updated", revised)
        assert repository.save_if_unchanged(current, previous)
        stale.add_event("run.observed", data={"late_diagnostic": True})
        repository.save(stale)
        reopened = SQLAlchemyAgentRunRepository(session_factory=factory, auto_create=False)
        actual = reopened.get(saved.run_id)
        history = actual.metadata["decomposition_sdk_plan_history"]
        assert [item["plan"] for item in history] == [first["plan"], revised["plan"]]
        assert [item["plan_version"] for item in history] == [1, 2]
        assert _observe(actual, "turn/plan/updated", revised) is None
        assert len(actual.metadata["decomposition_sdk_plan_history"]) == 2
        assert "PRIVATE" not in json.dumps([row.to_dict() for row in actual.events])
        assert not actual.tool_calls and actual.status != "completed"
        corrupted = copy.deepcopy(actual)
        corrupted.metadata["decomposition_sdk_plan_history"][0]["plan"][0]["status"] = "completed"
        with pytest.raises(ValueError, match="decomposition evidence"):
            repository.save(corrupted)
        assert reopened.get(saved.run_id).metadata["decomposition_sdk_plan_history"] == history
    finally:
        engine.dispose()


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
    store = Store(goal_kind="reply")
    events = completed("private final reply")
    events.insert(1, event("item/started", {"item": {"id": "message-one", "type": "agentMessage"}}))
    events.insert(
        2, event("turn/plan/updated", {"plan": [{"step": "PRIVATE_PLAN", "status": "completed"}]})
    )
    result = asyncio.run(invoke(store, Transport(store, events), completion_mode="reply"))
    integrity = result["observation_integrity"]
    assert result["ok"] and integrity["status"] == "PASS", (
        integrity,
        [row.event_type for row in store.run.events if ENVELOPE_KEY not in row.data],
    )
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
    native = [row for row in store.run.events if row.data.get("protocol") == "xiaox.lifecycle.v1"]
    assert len(native) == 4
    assert store.run.metadata["xiaox_runtime"]["lifecycle"]["sequence"] == len(native)
    assert not any(row.data.get("native_key") for row in native)


def test_actual_runtime_replayed_plan_does_not_duplicate_native_events_or_trajectory(setup_runtime):
    invoke, _ = setup_runtime
    store = Store(goal_kind="reply")
    events = completed("private reply")
    plan = event("turn/plan/updated", {"plan": [{"step": "private", "status": "completed"}]})
    events[1:1] = [
        copy.deepcopy(events[0]),
        event("item/started", {"item": {"id": "message-one", "type": "agentMessage"}}),
        plan,
        copy.deepcopy(plan),
    ]
    result = asyncio.run(invoke(store, Transport(store, events), completion_mode="reply"))
    integrity = result["observation_integrity"]
    assert result["ok"] and integrity["status"] == "PASS", (
        integrity,
        [row.event_type for row in store.run.events if ENVELOPE_KEY not in row.data],
    )
    assert len([row for row in result["trajectory"] if row["event"] == "turn/started"]) == 1
    assert len([row for row in result["trajectory"] if row["event"] == "turn/plan/updated"]) == 1
    assert len([row for row in store.run.events if row.event_type.endswith("plan.updated")]) == 1
    assert store.run.metadata["xiaox_runtime"]["lifecycle"]["sequence"] == 4
    assert not store.run.tool_calls


def test_progress_projection_rechecks_revocation_after_original_receipt_read(setup_runtime):
    invoke, _ = setup_runtime

    class RevokedReceiptStore(Store):
        def receipt_snapshot(self, run_id):
            rows = super().receipt_snapshot(run_id)
            turns = self.run.metadata.get("xiaox_runtime", {}).get("lifecycle", {}).get("turns", {})
            if any(turn["state"] == "completed" for turn in turns.values()):
                self.auth_error = "owner_changed"
            return rows

    store = RevokedReceiptStore(rows=[receipt()])
    original = copy.deepcopy(store.rows)
    transport = Transport(store)
    result = asyncio.run(invoke(store, transport))
    assert result["ok"] is False
    assert not any(row.event_type == "runtime.observation.progress" for row in store.run.events)
    assert store.rows == original
    assert len(transport.inputs) == 1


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

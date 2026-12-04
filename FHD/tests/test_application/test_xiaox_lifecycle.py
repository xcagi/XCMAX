"""Native lifecycle contracts on independent SQL sessions and actual rollback."""

from __future__ import annotations

import copy
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
from app.infrastructure.xiaox.binding import XiaoxBindingError, XiaoxBindingStore
from app.infrastructure.xiaox.lifecycle import PROTOCOL
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.fixtures.xiaox_runtime import event
from tests.test_application.test_agent_task_admission import (
    admission_sessions as admission_sessions,
)
from tests.test_application.test_xiaox_binding import make_binding


@pytest.fixture
def lifecycle(trusted_actor, admission_sessions):
    actor = trusted_actor()
    store, run, grant = make_binding(
        SimpleNamespace(user_id=actor.user_id, context=actor.context, factory=admission_sessions)
    )
    generation = grant.binding.metadata["generation"]
    store.record_thread(run.run_id, "thread-one", generation=generation)
    return SimpleNamespace(store=store, run=run, generation=generation, factory=admission_sessions)


def _record(state, notice, *, store=None, generation=None, attempt=1):
    return (store or state.store).record_runtime_event(
        state.run.run_id,
        notice,
        generation=state.generation if generation is None else generation,
        host_attempt=attempt,
    )


def _notice(method, status=None, **item):
    native = (
        {"id": "item-one", "type": "agentMessage", **item}
        if method.startswith("item/")
        else {"id": "turn-one"}
    )
    if status is not None:
        native["status"] = status
    return event(method, {"item" if method.startswith("item/") else "turn": native})


def _reopen(state):
    return XiaoxBindingStore(SQLAlchemyAgentRunRepository(session_factory=state.factory))


def _events(run):
    return [e for e in run.events if e.data.get("protocol") == PROTOCOL]


def test_duplicate_and_late_start_survive_reopen_without_writes(lifecycle):
    state = lifecycle
    notices = [
        _notice("turn/started", "inProgress"),
        _notice("item/completed", text="private answer"),
        _notice("turn/completed", "completed"),
    ]
    for notice in notices:
        assert _record(state, notice)
    before = state.store.get(state.run.run_id).run.to_dict()
    reopened = _reopen(state)
    for notice in notices:
        assert not _record(state, notice, store=reopened)
    assert not _record(state, _notice("item/started"), store=reopened)
    assert reopened.get(state.run.run_id).run.to_dict() == before
    run = reopened.get(state.run.run_id).run
    native = run.metadata["xiaox_runtime"]["lifecycle"]
    assert native["sequence"] == 3
    assert native["turns"]["turn-one"]["state"] == "completed"
    assert native["turns"]["turn-one"]["items"]["item-one"]["native_status"] == "completed"
    assert [e.data["sequence"] for e in _events(run)] == [1, 2, 3]
    assert all(e.data["run_id"] == run.run_id for e in _events(run))
    assert "private answer" not in repr([e.to_dict() for e in _events(run)])


@pytest.mark.parametrize(
    "first,second",
    [
        (_notice("turn/completed", "completed"), _notice("turn/completed", "failed")),
        (_notice("item/completed", text="one"), _notice("item/completed", text="two")),
        (
            _notice("item/completed", "completed", type="mcpToolCall", arguments={"key": "one"}),
            _notice("item/completed", "completed", type="mcpToolCall", arguments={"key": "two"}),
        ),
    ],
)
def test_same_native_identity_with_different_terminal_body_rejects(lifecycle, first, second):
    assert _record(lifecycle, first)
    before = lifecycle.store.get(lifecycle.run.run_id).run.to_dict()
    with pytest.raises(XiaoxBindingError) as failure:
        _record(lifecycle, second)
    assert failure.value.code == "runtime_event_conflict"
    assert _reopen(lifecycle).get(lifecycle.run.run_id).run.to_dict() == before


@pytest.mark.parametrize("field", ["threadId", "turnId", "itemId", "id"])
def test_nested_native_identity_mismatch_never_reaches_ledger(lifecycle, field):
    notice = _notice("item/completed", text="message")
    if field == "id":
        notice["item_id"] = "outer-item"
    else:
        notice["payload"][field] = "foreign"
    before = lifecycle.store.get(lifecycle.run.run_id).run.to_dict()
    with pytest.raises(XiaoxBindingError):
        _record(lifecycle, notice)
    assert lifecycle.store.get(lifecycle.run.run_id).run.to_dict() == before


@pytest.mark.parametrize("method", ["item/started", "item/completed"])
@pytest.mark.parametrize(
    "kind",
    [
        "mcpToolCall",
        "commandExecution",
        "fileChange",
        "dynamicToolCall",
        "collabAgentToolCall",
        "imageGeneration",
        "futureUnknownTool",
    ],
)
def test_native_tool_requires_its_original_status(lifecycle, method, kind):
    notice = _notice(method, type=kind)
    before = lifecycle.store.get(lifecycle.run.run_id).run.to_dict()
    with pytest.raises(XiaoxBindingError) as failure:
        _record(lifecycle, notice)
    assert failure.value.code == "runtime_event_conflict"
    assert _reopen(lifecycle).get(lifecycle.run.run_id).run.to_dict() == before


@pytest.mark.parametrize("status", [None, "", False])
def test_explicit_invalid_status_cannot_be_replaced_by_method(lifecycle, status):
    notice = _notice("item/completed", text="message")
    notice["payload"]["item"]["status"] = status
    before = lifecycle.store.get(lifecycle.run.run_id).run.to_dict()
    with pytest.raises(XiaoxBindingError):
        _record(lifecycle, notice)
    assert _reopen(lifecycle).get(lifecycle.run.run_id).run.to_dict() == before


def test_terminal_before_start_and_late_item_preserve_monotone_turn(lifecycle):
    assert _record(lifecycle, _notice("turn/completed", "completed"))
    assert not _record(lifecycle, _notice("turn/started", "inProgress"))
    assert _record(lifecycle, _notice("item/completed", text="recovered final"))
    assert not _record(lifecycle, _notice("item/started"))
    binding = _reopen(lifecycle).get(lifecycle.run.run_id)
    assert binding.metadata["lifecycle"]["turns"]["turn-one"]["state"] == "completed"
    assert [e.data["next_status"] for e in _events(binding.run)] == ["completed", "completed"]


def test_two_independent_writers_commit_one_native_observation(lifecycle):
    notice = _notice("turn/started", "inProgress")
    with ThreadPoolExecutor(max_workers=2) as pool:
        calls = [
            pool.submit(_record, lifecycle, notice, store=_reopen(lifecycle)) for _ in range(2)
        ]
        assert sum(call.result(timeout=15) for call in calls) == 1
    persisted = _reopen(lifecycle).get(lifecycle.run.run_id)
    assert len(_events(persisted.run)) == persisted.metadata["lifecycle"]["sequence"] == 1


def test_cas_retry_keeps_other_committed_facts_and_no_phantom_event(lifecycle, monkeypatch):
    repository = lifecycle.store.repository
    original = repository.save_if_unchanged
    calls = 0

    def concurrent_update(candidate, previous, **options):
        nonlocal calls
        calls += 1
        if calls == 1:
            other = _reopen(lifecycle).repository
            observed = other.get(previous.run_id)
            updated = copy.deepcopy(observed)
            updated.metadata["independent_observation"] = "committed"
            assert other.save_if_unchanged(updated, observed)
        return original(candidate, previous, **options)

    monkeypatch.setattr(repository, "save_if_unchanged", concurrent_update)
    assert _record(lifecycle, _notice("turn/started", "inProgress"))
    run = _reopen(lifecycle).get(lifecycle.run.run_id).run
    assert calls == 2
    assert run.metadata["independent_observation"] == "committed"
    assert len(_events(run)) == 1


def test_real_transaction_failure_rolls_back_state_and_history(lifecycle, monkeypatch):
    repository = lifecycle.store.repository
    original = repository.save_in_session
    before = repository.get(lifecycle.run.run_id).to_dict()

    def fail_after_flush(db, run, **options):
        original(db, run, **options)
        db.flush()
        raise RuntimeError("injected lifecycle commit failure")

    monkeypatch.setattr(repository, "save_in_session", fail_after_flush)
    with pytest.raises(RuntimeError, match="injected lifecycle"):
        _record(lifecycle, _notice("turn/started", "inProgress"))
    assert _reopen(lifecycle).get(lifecycle.run.run_id).run.to_dict() == before
    monkeypatch.setattr(repository, "save_in_session", original)
    assert _record(lifecycle, _notice("turn/started", "inProgress"))
    assert len(_events(_reopen(lifecycle).get(lifecycle.run.run_id).run)) == 1


def test_replaced_authorization_generation_rejects_late_events(lifecycle):
    state = lifecycle
    assert _record(state, _notice("turn/started", "inProgress"))
    state.store.close(state.run.run_id, "waiting_user", generation=state.generation)
    state.store.create(state.run.run_id)
    before = state.store.get(state.run.run_id).run.to_dict()
    with pytest.raises(XiaoxBindingError) as failure:
        _record(state, _notice("turn/completed", "completed"))
    assert failure.value.code == "token_invalid"
    assert _reopen(state).get(state.run.run_id).run.to_dict() == before


@pytest.mark.parametrize("match", [True, False])
@pytest.mark.parametrize("server", ["xcmax", "foreign"])
def test_native_tool_correlates_only_original_claim_and_fingerprint(lifecycle, match, server):
    state = lifecycle
    assert _record(state, _notice("turn/started", "inProgress"))
    call, created = state.store.claim_call(
        state.run.run_id,
        "business-call",
        tool_id="customers",
        action="list",
        params={"scope": "original"},
        read_only=True,
        generation=state.generation,
    )
    assert created and (call["thread_id"], call["turn_id"]) == ("thread-one", "turn-one")
    before = copy.deepcopy(state.store.get(state.run.run_id).metadata["calls"])
    notice = _notice(
        "item/completed",
        "completed",
        type="mcpToolCall",
        tool="execute_action",
        server=server,
        arguments={
            "call_id": "business-call",
            "tool_id": "customers",
            "action": "list",
            "params": {"scope": "original" if match else "forged"},
        },
    )
    assert _record(state, notice)
    after = _reopen(state).get(state.run.run_id)
    assert after.metadata["calls"] == before
    assert (_events(after.run)[-1].data.get("call_id") == "business-call") is (
        match and server == "xcmax"
    )


@pytest.mark.parametrize("concurrent", [False, True])
def test_tool_callback_before_native_start_keeps_original_host_intent(lifecycle, concurrent):
    state = lifecycle
    assert _record(state, _notice("turn/completed", "completed"))
    state.store.begin_runtime_attempt(state.run.run_id, generation=state.generation, host_attempt=2)
    next_turn = event(
        "turn/started", {"turn": {"id": "turn-two", "status": "inProgress"}}, turn_id="turn-two"
    )

    def claim():
        return _reopen(state).claim_call(
            state.run.run_id,
            "early-callback",
            tool_id="customers",
            action="list",
            params={"scope": "original"},
            read_only=True,
            generation=state.generation,
        )

    if concurrent:
        with ThreadPoolExecutor(max_workers=2) as pool:
            pending = pool.submit(claim)
            observed = pool.submit(_record, state, next_turn, store=_reopen(state), attempt=2)
            assert pending.result(timeout=15)[1]
            assert observed.result(timeout=15)
    else:
        call, created = claim()
        assert created and call["turn_id"] == "" and call["host_attempt"] == 2
        assert _record(state, next_turn, attempt=2)
    persisted = _reopen(state).get(state.run.run_id)
    call = persisted.metadata["calls"]["early-callback"]
    assert call["turn_id"] == "turn-two" and call["host_attempt"] == 2
    assert call["state"] == "claimed" and call["receipt"] == {}
    assert persisted.metadata["lifecycle"]["turns"]["turn-one"]["state"] == "completed"


def test_reopen_cannot_resend_unobserved_native_attempt(lifecycle):
    state = lifecycle
    state.store.begin_runtime_attempt(state.run.run_id, generation=state.generation, host_attempt=1)
    before = state.store.get(state.run.run_id).run.to_dict()
    for attempt in (1, 2):
        with pytest.raises(XiaoxBindingError):
            _reopen(state).begin_runtime_attempt(
                state.run.run_id, generation=state.generation, host_attempt=attempt
            )
    assert _reopen(state).get(state.run.run_id).run.to_dict() == before


@pytest.mark.parametrize("observed_start", [False, True])
@pytest.mark.parametrize(
    "change", ["delete", "generation", "attempt", "foreign_turn", "forged_admission"]
)
def test_cas_cannot_discard_or_replace_unconfirmed_dispatch_intent(
    lifecycle, observed_start, change
):
    state = lifecycle
    state.store.begin_runtime_attempt(state.run.run_id, generation=state.generation, host_attempt=1)
    if observed_start:
        assert _record(state, _notice("turn/started", "inProgress"))
    repo = state.store.repository
    previous = repo.get(state.run.run_id)
    candidate = copy.deepcopy(previous)
    metadata = candidate.metadata["xiaox_runtime"]
    if change == "delete":
        metadata.pop("runtime_attempt")
    elif change == "generation":
        metadata["generation"] += 1
        metadata["runtime_attempt"]["generation"] += 1
    elif change == "attempt":
        metadata["runtime_attempt"]["host_attempt"] += 1
    elif change == "foreign_turn":
        metadata["runtime_attempt"]["turn_id"] = "foreign-turn"
    else:
        metadata["runtime_attempt"] = {
            "generation": state.generation,
            "host_attempt": 2,
            "turn_id": "",
        }
        candidate.add_event(
            "runtime.xiaox.attempt.admitted",
            data={"generation": state.generation, "host_attempt": 2},
        )
    with pytest.raises(XiaoxBindingError):
        repo.save_if_unchanged(candidate, previous)
    assert _reopen(state).get(state.run.run_id).run.to_dict() == previous.to_dict()
    with pytest.raises(XiaoxBindingError) as failure:
        _reopen(state).begin_runtime_attempt(
            state.run.run_id, generation=state.generation, host_attempt=2
        )
    assert failure.value.code == "runtime_event_reconciliation_required"
    assert _reopen(state).get(state.run.run_id).run.to_dict() == previous.to_dict()


def test_same_generation_advances_only_after_original_native_terminal(lifecycle):
    state = lifecycle
    state.store.begin_runtime_attempt(state.run.run_id, generation=state.generation, host_attempt=1)
    assert _record(state, _notice("turn/completed", "completed"))
    _reopen(state).begin_runtime_attempt(
        state.run.run_id, generation=state.generation, host_attempt=2
    )
    next_turn = event(
        "turn/started", {"turn": {"id": "turn-two", "status": "inProgress"}}, turn_id="turn-two"
    )
    assert _record(state, next_turn, attempt=2)
    persisted = _reopen(state).get(state.run.run_id)
    assert persisted.metadata["runtime_attempt"] == {
        "generation": state.generation,
        "host_attempt": 2,
        "turn_id": "turn-two",
    }
    assert persisted.metadata["lifecycle"]["turns"]["turn-one"]["state"] == "completed"
    assert persisted.metadata["lifecycle"]["turns"]["turn-two"]["state"] == "running"


@pytest.mark.parametrize("observed_terminal", [False, True])
def test_new_generation_cannot_replace_unconfirmed_native_dispatch(lifecycle, observed_terminal):
    state = lifecycle
    state.store.begin_runtime_attempt(state.run.run_id, generation=state.generation, host_attempt=1)
    if observed_terminal:
        assert _record(state, _notice("turn/completed", "completed"))
    state.store.close(state.run.run_id, "waiting_user", generation=state.generation)
    grant = state.store.create(state.run.run_id)
    generation = grant.binding.metadata["generation"]
    before = state.store.get(state.run.run_id).run.to_dict()
    if not observed_terminal:
        with pytest.raises(XiaoxBindingError) as failure:
            _reopen(state).begin_runtime_attempt(
                state.run.run_id, generation=generation, host_attempt=1
            )
        assert failure.value.code == "runtime_event_reconciliation_required"
        assert _reopen(state).get(state.run.run_id).run.to_dict() == before
    else:
        _reopen(state).begin_runtime_attempt(
            state.run.run_id, generation=generation, host_attempt=1
        )
        assert (
            state.store.get(state.run.run_id).metadata["runtime_attempt"]["generation"]
            == generation
        )
        assert (
            state.store.get(state.run.run_id).metadata["lifecycle"]["turns"]["turn-one"][
                "generation"
            ]
            == state.generation
        )


@pytest.mark.parametrize("failure_point", ["admission", "commit"])
def test_progress_budget_and_dispatch_intent_share_one_transaction(
    lifecycle, monkeypatch, failure_point
):
    from app.domain.task_lifecycle.react_progress import CONTROL_KEY, admit_turn, ensure_control

    state = lifecycle
    state.store.update(state.run.run_id, lambda _run, metadata: ensure_control(metadata, 24))
    before = state.store.get(state.run.run_id).run.to_dict()
    repository = state.store.repository
    original = repository.save_in_session

    def admit(_run, metadata):
        admit_turn(metadata)
        if failure_point == "admission":
            raise RuntimeError("injected admission failure")

    def fail_commit(db, run, **options):
        original(db, run, **options)
        db.flush()
        raise RuntimeError("injected commit failure")

    if failure_point == "commit":
        monkeypatch.setattr(repository, "save_in_session", fail_commit)
    with pytest.raises(RuntimeError, match="injected"):
        state.store.begin_runtime_attempt(
            state.run.run_id, generation=state.generation, host_attempt=1, admit=admit
        )
    assert _reopen(state).get(state.run.run_id).run.to_dict() == before
    monkeypatch.setattr(repository, "save_in_session", original)
    state.store.begin_runtime_attempt(
        state.run.run_id,
        generation=state.generation,
        host_attempt=1,
        admit=lambda _run, metadata: admit_turn(metadata),
    )
    persisted = _reopen(state).get(state.run.run_id)
    assert persisted.metadata[CONTROL_KEY]["execution_turns"] == 1
    assert persisted.metadata["runtime_attempt"] == {
        "generation": state.generation,
        "host_attempt": 1,
        "turn_id": "",
    }


def test_stale_ordinary_writer_does_not_replenish_progress_or_intent(lifecycle):
    from app.domain.task_lifecycle.react_progress import CONTROL_KEY, admit_turn, ensure_control

    state = lifecycle
    state.store.update(state.run.run_id, lambda _run, metadata: ensure_control(metadata, 24))
    stale = state.store.repository.get(state.run.run_id)
    state.store.begin_runtime_attempt(
        state.run.run_id,
        generation=state.generation,
        host_attempt=1,
        admit=lambda _run, metadata: admit_turn(metadata),
    )
    state.store.repository.save(stale)
    persisted = _reopen(state).get(state.run.run_id)
    assert persisted.metadata[CONTROL_KEY]["execution_turns"] == 1
    assert persisted.metadata["runtime_attempt"]["host_attempt"] == 1


def test_ordinary_stale_save_cannot_erase_or_invent_lifecycle(lifecycle):
    state = lifecycle
    stale = state.store.repository.get(state.run.run_id)
    assert _record(state, _notice("turn/started", "inProgress"))
    saved = state.store.repository.get(state.run.run_id)
    forged = stale.add_event(
        "runtime.xiaox.turn.completed", data={"protocol": PROTOCOL, "sequence": 2}
    )
    state.store.repository.save(stale)
    current = _reopen(state).get(state.run.run_id).run
    assert (
        current.metadata["xiaox_runtime"]["lifecycle"]
        == saved.metadata["xiaox_runtime"]["lifecycle"]
    )
    assert [e.to_dict() for e in _events(current)] == [e.to_dict() for e in _events(saved)]
    assert forged.event_id not in {e.event_id for e in current.events}


@pytest.mark.parametrize("change", ["state", "digest", "sequence", "history"])
def test_cas_cannot_rewrite_native_terminal_or_detach_event_version(lifecycle, change):
    assert _record(lifecycle, _notice("turn/completed", "completed"))
    repo = lifecycle.store.repository
    previous = repo.get(lifecycle.run.run_id)
    candidate = copy.deepcopy(previous)
    ledger = candidate.metadata["xiaox_runtime"]["lifecycle"]
    if change == "state":
        ledger["turns"]["turn-one"]["state"] = "running"
    elif change == "digest":
        ledger["turns"]["turn-one"]["seen"]["completed"] = "changed"
    elif change == "sequence":
        ledger["sequence"] += 1
    else:
        _events(candidate)[0].data["next_status"] = "failed"
    with pytest.raises(XiaoxBindingError):
        repo.save_if_unchanged(candidate, previous)
    assert _reopen(lifecycle).get(lifecycle.run.run_id).run.to_dict() == previous.to_dict()


@pytest.mark.parametrize("fabricated", ["empty", "mismatched_projection"])
def test_cas_rejects_state_change_paired_with_unrelated_or_inconsistent_event(
    lifecycle, fabricated
):
    from app.infrastructure.xiaox.lifecycle import reduce_runtime_event

    assert _record(lifecycle, _notice("turn/started", "inProgress"))
    repo = lifecycle.store.repository
    previous = repo.get(lifecycle.run.run_id)
    candidate = copy.deepcopy(previous)
    metadata = candidate.metadata["xiaox_runtime"]
    if fabricated == "empty":
        metadata["lifecycle"]["sequence"] += 1
        candidate.add_event("runtime.xiaox.turn.completed", data={"protocol": PROTOCOL})
    else:
        reduce_runtime_event(
            candidate,
            metadata,
            _notice("turn/completed", "completed"),
            generation=lifecycle.generation,
            host_attempt=1,
        )
    metadata["lifecycle"]["turns"]["turn-one"]["state"] = "failed"
    with pytest.raises(XiaoxBindingError):
        repo.save_if_unchanged(candidate, previous)
    assert _reopen(lifecycle).get(lifecycle.run.run_id).run.to_dict() == previous.to_dict()

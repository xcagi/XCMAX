"""Model receipts survive independent writers without repeating metered requests."""

import copy
import json
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.application.agent_orchestrator.run_models import AgentRun, LLMCall, ToolCall
from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository


@pytest.fixture
def storage(tmp_path, monkeypatch):
    def forbid_network(*args, **kwargs):
        raise AssertionError("receipt storage tests must not dispatch a model or tool")

    monkeypatch.setattr("socket.socket.connect", forbid_network)
    path = tmp_path / "call-receipts.sqlite"
    engines = []

    def repository():
        engine = create_engine(f"sqlite:///{path}")
        engines.append(engine)
        return SQLAlchemyAgentRunRepository(session_factory=sessionmaker(bind=engine))

    def read(run_id):
        with sqlite3.connect(path) as db:
            payload = db.execute(
                "SELECT payload_json FROM agent_runs WHERE run_id=?", (run_id,)
            ).fetchone()[0]
        return json.loads(payload)

    try:
        yield repository, read
    finally:
        for engine in engines:
            engine.dispose()


def _run(repository):
    run = AgentRun(user_id="owner", message="retain original call receipts", status="running")
    run.metadata["runtime_context"] = {"tenant_id": "tenant", "mod_id": "mod"}
    return repository.save(run)


def _call(request_id, *, status="completed"):
    return LLMCall(
        call_id=request_id,
        provider_id="original-provider",
        model="original-model",
        status=status,
        prompt_tokens=2,
        completion_tokens=3,
        total_tokens=5,
        cost_units=1,
        metadata={"request_id": request_id, "request_group": "logical-call", "attempt": 1},
    )


def test_old_snapshot_retains_model_and_tool_receipts_after_restart(storage):
    repository, read = storage
    owner = repository()
    run = _run(owner)
    stale = owner.get(run.run_id)
    worker = repository()
    returned = worker.get(run.run_id)
    model = _call("original-request")
    tool = ToolCall(
        call_id="original-tool",
        step_id="step",
        node_id="node",
        tool_id="synthetic",
        action="read",
        status="completed",
        output={"success": True, "receipt_id": "already-returned"},
        cost_units=2,
    )
    returned.llm_calls.append(model)
    returned.tool_calls.append(tool)
    returned.metadata.update(llm_call_count=1, llm_token_total=5, cost_units_total=2)
    worker.save(returned)
    stale.metadata["runtime_context"]["context_summary"] = {"text": "late context checkpoint"}
    owner.save(stale)

    stored = read(run.run_id)
    assert stored["llm_calls"] == [model.to_dict()]
    assert stored["tool_calls"] == [tool.to_dict()]
    assert stored["metadata"]["llm_call_count"] == 1
    assert stored["metadata"]["llm_token_total"] == 5
    assert stored["metadata"]["ai_cost_units_total"] == 3
    assert "call_receipts" not in stored  # The public view must not become another ledger.
    assert repository().get(run.run_id).to_dict() == stored


def test_concurrent_identical_usage_keeps_distinct_request_ids(storage):
    repository, read = storage
    owner = repository()
    run = _run(owner)
    writers = [repository(), repository()]
    snapshots = [writer.get(run.run_id) for writer in writers]
    expected = {}
    for index, snapshot in enumerate(snapshots):
        call = _call(f"request-{index}")
        expected[call.call_id] = call.to_dict()
        snapshot.llm_calls.append(call)
        snapshot.metadata.update(llm_call_count=1, llm_token_total=5, llm_cost_units_total=1)
    barrier = threading.Barrier(2)

    def save(index):
        barrier.wait(timeout=10)
        writers[index].save(snapshots[index])

    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(save, range(2)))
    stored = read(run.run_id)
    assert {call["call_id"]: call for call in stored["llm_calls"]} == expected
    assert stored["metadata"]["llm_call_count"] == 2
    assert stored["metadata"]["llm_token_total"] == 10
    assert stored["metadata"]["llm_cost_units_total"] == 2
    assert repository().get(run.run_id).to_dict() == stored


@pytest.mark.parametrize("late_status", ["pending", "running", "unknown"])
def test_late_unsettled_receipt_cannot_rewind_settled_request(storage, late_status):
    repository, read = storage
    owner = repository()
    run = _run(owner)
    original = _call("settled-request")
    original.billing_status = "debited"
    original.metadata["usage_ledger"] = {"usage_id": "original-usage", "status": "recorded"}
    run.llm_calls.append(original)
    owner.save(run)
    late = copy.deepcopy(run)
    late.llm_calls[0].status = late_status
    late.llm_calls[0].billing_status = ""
    late.llm_calls[0].metadata.pop("usage_ledger")
    owner.save(late)
    assert read(run.run_id)["llm_calls"] == [original.to_dict()]


def test_reconciled_original_request_survives_unknown_snapshot_and_cas(storage):
    repository, read = storage
    owner = repository()
    run = _run(owner)
    uncertain = _call("same-original-request", status="unknown")
    uncertain.error = "response lost"
    run.llm_calls.append(uncertain)
    owner.save(run)
    stale = owner.get(run.run_id)
    before = repository().get(run.run_id)
    settled = copy.deepcopy(before)
    settled.llm_calls[0].status = "completed"
    settled.llm_calls[0].error = ""
    settled.llm_calls[0].billing_status = "debited"
    assert owner.save_if_unchanged(settled, before) is True
    assert owner.save_if_unchanged(stale, before) is False
    owner.save(stale)
    stored = read(run.run_id)
    assert stored["llm_calls"] == [settled.llm_calls[0].to_dict()]
    assert stored["metadata"]["llm_call_count"] == 1
    assert stored["llm_calls"][0]["metadata"]["request_id"] == "same-original-request"


@pytest.mark.parametrize(
    "field,value",
    [("model", "different-model"), ("total_tokens", 500), ("status", "failed")],
)
def test_conflicting_terminal_receipt_cannot_replace_original(storage, field, value):
    repository, read = storage
    owner = repository()
    run = _run(owner)
    original = _call("immutable-request")
    run.llm_calls.append(original)
    owner.save(run)
    conflicting = owner.get(run.run_id)
    setattr(conflicting.llm_calls[0], field, value)
    with pytest.raises(ValueError, match="model.*receipt|model.*identity"):
        owner.save(conflicting)
    assert read(run.run_id)["llm_calls"] == [original.to_dict()]


def test_duplicate_terminal_receipt_does_not_count_twice(storage):
    repository, read = storage
    owner = repository()
    run = _run(owner)
    original = _call("duplicate-request")
    original.billing_status = "debited"
    original.metadata["usage_ledger"] = {"usage_id": "single-debit", "status": "recorded"}
    run.llm_calls.append(original)
    owner.save(run)
    duplicate = _call(original.call_id)
    run.llm_calls.append(duplicate)
    owner.save(run)
    assert read(run.run_id)["llm_calls"] == [original.to_dict()]
    assert read(run.run_id)["metadata"]["llm_cost_units_total"] == 1


def test_original_unknown_request_keeps_late_settlement_and_first_completed_observation(
    storage, tmp_path, monkeypatch
):
    from app.application.agent_orchestrator.trace_model_usage import (
        ModelUsageRecorder,
        _record_llm_usage_entry,
    )
    from app.infrastructure.billing import model_usage

    monkeypatch.setenv("MODEL_USAGE_LEDGER_PATH", str(tmp_path / "original-usage.json"))
    monkeypatch.setenv("MODEL_USAGE_WALLET_BACKEND", "local")
    model_usage.set_model_wallet_balance("owner", 100)
    repository, read = storage
    owner = repository()
    run = _run(owner)
    run.llm_calls.append(_call("original-request", status="unknown"))
    owner.save(run)
    uncertain, late = owner.get(run.run_id), owner.get(run.run_id)
    recorder = ModelUsageRecorder(_record_llm_usage_entry, lambda run: None)
    completed = _call("original-request")
    completed.metadata["raw_trace"] = {"observation": "first completed response"}

    def unavailable(**kwargs):
        raise ConnectionError("ledger unavailable after model completion")

    with monkeypatch.context() as failed_ledger:
        failed_ledger.setattr(model_usage, "record_model_usage", unavailable)
        recorder.append(run, [completed])
    recorder.finalize(run)
    unrecorded = owner.save(run)
    assert "usage_ledger" not in unrecorded.llm_calls[0].metadata

    redelivered = copy.deepcopy(completed)
    redelivered.metadata["raw_trace"] = {"observation": "later delivery of the same response"}
    recorder.append(late, [redelivered])
    owner.save(late)
    # A caller which already holds the completed observation can absorb the
    # independent settlement without emitting another execution or debit.
    events = copy.deepcopy(unrecorded.events)
    with monkeypatch.context() as no_second_settlement:
        no_second_settlement.setattr(model_usage, "record_model_usage", unavailable)
        recorder.append(unrecorded, [late.llm_calls[0]])
    assert unrecorded.events == events
    owner.save(unrecorded)
    owner.save(uncertain)
    saved = read(run.run_id)
    assert len(saved["llm_calls"]) == 1
    call = saved["llm_calls"][0]
    assert call["status"] == "completed"
    assert call["created_at"] == uncertain.llm_calls[0].created_at
    assert call["metadata"]["raw_trace"] == completed.metadata["raw_trace"]
    assert call["metadata"]["usage_ledger"]["cost_units"] == 1
    assert saved["metadata"]["model_usage_entry_count"] == 1
    assert saved["metadata"]["model_usage_cost_units_total"] == 1
    assert saved["final_output"]["llm_calls"] == saved["llm_calls"]
    assert model_usage.get_model_wallet("owner")["balance_units"] == 99


@pytest.mark.parametrize("known_key", ["usage_id", "usage_key"])
def test_partial_historical_settlement_cannot_rebind_its_known_identity(storage, known_key):
    repository, read = storage
    owner = repository()
    run = _run(owner)
    call = _call("original-request")
    call.metadata["usage_ledger"] = {"status": "recorded", known_key: "original-identity"}
    run.llm_calls.append(call)
    owner.save(run)
    conflicting = owner.get(run.run_id)
    conflicting.llm_calls[0].metadata["usage_ledger"] = {
        "status": "recorded",
        "usage_id": "different-id",
        "usage_key": "different-key",
    }
    with pytest.raises(ValueError, match="model usage receipt cannot change"):
        owner.save(conflicting)
    assert read(run.run_id)["llm_calls"] == [call.to_dict()]


def _unsettled_request(state="unknown"):
    return {
        "state": state,
        "reserved_units": 5,
        "model": "original-model",
        "provider_id": "original-provider",
        "request_group": "original-request",
        "attempt": 1,
        "started_at": 100.0,
        "route_identity": "original-route",
    }


@pytest.mark.parametrize("state", ["reserved", "unknown"])
@pytest.mark.parametrize("missing", ["runtime", "requests", "entries"])
def test_stale_save_cannot_erase_unsettled_gateway_request(storage, state, missing):
    repository, read = storage
    owner = repository()
    run = _run(owner)
    stale = owner.get(run.run_id)
    original = _unsettled_request(state)
    run.metadata["xiaox_runtime"] = {
        "version": 1,
        "model_requests": {"original-request": original},
        "model_reconciliation_required": state == "unknown",
    }
    run.metadata["reserved_cost_units"] = 5
    owner.save(run)
    if missing != "runtime":
        stale.metadata["xiaox_runtime"] = {"version": 1}
        if missing == "entries":
            stale.metadata["xiaox_runtime"]["model_requests"] = {}
    owner.save(stale)
    stored = read(run.run_id)["metadata"]
    assert stored["xiaox_runtime"]["model_requests"] == {"original-request": original}
    assert stored["xiaox_runtime"]["model_reconciliation_required"] == (state == "unknown")
    assert stored["reserved_cost_units"] == 5


def test_only_original_snapshot_can_settle_model_hold_and_late_save_cannot_restore_it(storage):
    repository, read = storage
    owner = repository()
    run = _run(owner)
    run.metadata["xiaox_runtime"] = {
        "version": 1,
        "model_requests": {"original-request": _unsettled_request()},
        "model_reconciliation_required": True,
    }
    run.metadata["reserved_cost_units"] = 7  # Five model units and two child units.
    owner.save(run)
    before = owner.get(run.run_id)
    returned = copy.deepcopy(before)
    receipt = returned.metadata["xiaox_runtime"]["model_requests"]["original-request"]
    receipt.update(
        state="completed",
        usage={"prompt_tokens": 2, "completion_tokens": 3, "total_tokens": 5},
        cost_units=1,
        usage_key="original-usage",
        finished_at=102.0,
    )
    returned.metadata["xiaox_runtime"]["model_reconciliation_required"] = False
    returned.metadata["reserved_cost_units"] = 2
    owner.save(copy.deepcopy(returned))
    assert (
        read(run.run_id)["metadata"]["xiaox_runtime"]["model_requests"]["original-request"]["state"]
        == "unknown"
    )
    current = owner.get(run.run_id)
    assert owner.save_if_unchanged(returned, current) is True
    final_receipt = read(run.run_id)["metadata"]["xiaox_runtime"]["model_requests"]
    assert final_receipt["original-request"]["state"] == "completed"
    owner.save(before)
    stored = read(run.run_id)["metadata"]
    assert stored["xiaox_runtime"]["model_requests"] == final_receipt
    assert stored["xiaox_runtime"]["model_reconciliation_required"] is False
    assert stored["reserved_cost_units"] == 2


def test_gateway_terminal_usage_is_immutable_but_diagnostics_can_be_added(storage):
    repository, read = storage
    owner = repository()
    run = _run(owner)
    receipt = {**_unsettled_request(), "state": "failed", "usage": {"total_tokens": 5}}
    run.metadata["xiaox_runtime"] = {"model_requests": {"original-request": receipt}}
    owner.save(run)
    before = owner.get(run.run_id)
    diagnostics = copy.deepcopy(before)
    diagnostics.metadata["xiaox_runtime"]["model_requests"]["original-request"]["diagnostic"] = {
        "failure_kind": "original-failure",
    }
    assert owner.save_if_unchanged(diagnostics, before) is True
    before = owner.get(run.run_id)
    changed = copy.deepcopy(before)
    changed.metadata["xiaox_runtime"]["model_requests"]["original-request"]["usage"] = {
        "total_tokens": 500,
    }
    with pytest.raises(ValueError, match="model.*receipt"):
        owner.save_if_unchanged(changed, before)
    assert read(run.run_id)["metadata"]["xiaox_runtime"]["model_requests"]["original-request"] == {
        **receipt,
        "diagnostic": {"failure_kind": "original-failure"},
    }


@pytest.mark.parametrize("state", ["unknown", "completed"])
def test_exact_snapshot_cannot_move_original_request_back_to_reserved(storage, state):
    repository, read = storage
    owner = repository()
    run = _run(owner)
    original = _unsettled_request(state)
    run.metadata["xiaox_runtime"] = {
        "model_requests": {"original-request": original},
        "model_reconciliation_required": state == "unknown",
    }
    run.metadata["reserved_cost_units"] = 5 if state == "unknown" else 0
    owner.save(run)
    before = owner.get(run.run_id)
    late = copy.deepcopy(before)
    late.metadata["xiaox_runtime"]["model_requests"]["original-request"]["state"] = "reserved"
    late.metadata["xiaox_runtime"]["model_reconciliation_required"] = False
    late.metadata["reserved_cost_units"] = 5
    assert owner.save_if_unchanged(late, before) is True
    stored = read(run.run_id)["metadata"]
    assert stored["xiaox_runtime"]["model_requests"]["original-request"] == original
    assert stored["xiaox_runtime"]["model_reconciliation_required"] == (state == "unknown")
    assert stored["reserved_cost_units"] == (5 if state == "unknown" else 0)


@pytest.mark.parametrize(
    "field,original_value,replacement",
    [
        ("observed_model", "actual-model", "other-model"),
        ("observed_model", "actual-model", None),
        ("provider_response_id", "provider-response", "other-response"),
        ("model_identity_verified", True, False),
        ("model_identity_verified", False, True),
        ("gateway_attempts_verified", True, False),
        ("gateway_attempts_verified", False, True),
        ("verification_response", {"answer": "original"}, {"answer": "changed"}),
    ],
)
def test_terminal_gateway_identity_and_verification_body_are_immutable(
    storage, field, original_value, replacement
):
    from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest

    repository, read = storage
    owner = repository()
    run = _run(owner)
    receipt = {
        **_unsettled_request("completed"),
        "observed_model": "actual-model",
        "provider_response_id": "provider-response",
        "model_identity_verified": True,
        "gateway_attempts_verified": True,
        "verification_response": {"answer": "original"},
        field: original_value,
    }
    receipt["verification_response_digest"] = canonical_digest(receipt["verification_response"])
    run.metadata["xiaox_runtime"] = {"model_requests": {"original-request": receipt}}
    owner.save(run)
    before = owner.get(run.run_id)
    changed = copy.deepcopy(before)
    changed.metadata["xiaox_runtime"]["model_requests"]["original-request"][field] = replacement
    with pytest.raises(ValueError, match="model.*receipt"):
        owner.save_if_unchanged(changed, before)
    assert (
        read(run.run_id)["metadata"]["xiaox_runtime"]["model_requests"]["original-request"]
        == receipt
    )


@pytest.mark.parametrize("saved_digest", [False, True])
def test_late_verification_body_must_match_its_original_digest(storage, saved_digest):
    from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest

    repository, read = storage
    owner = repository()
    run = _run(owner)
    original_response = {"answer": "original"}
    receipt = _unsettled_request("completed")
    if saved_digest:
        receipt["verification_response_digest"] = canonical_digest(original_response)
    run.metadata["xiaox_runtime"] = {"model_requests": {"original-request": receipt}}
    owner.save(run)
    before = owner.get(run.run_id)
    mismatched = copy.deepcopy(before)
    mismatched.metadata["xiaox_runtime"]["model_requests"]["original-request"].update(
        verification_response={"answer": "changed"},
        verification_response_digest=canonical_digest(original_response),
    )
    with pytest.raises(ValueError, match="model.*receipt"):
        owner.save_if_unchanged(mismatched, before)
    assert (
        read(run.run_id)["metadata"]["xiaox_runtime"]["model_requests"]["original-request"]
        == receipt
    )
    valid = copy.deepcopy(before)
    valid.metadata["xiaox_runtime"]["model_requests"]["original-request"].update(
        verification_response=original_response,
        verification_response_digest=canonical_digest(original_response),
    )
    assert owner.save_if_unchanged(valid, before) is True
    assert (
        read(run.run_id)["metadata"]["xiaox_runtime"]["model_requests"]["original-request"][
            "verification_response"
        ]
        == original_response
    )


@pytest.mark.parametrize(
    "field,value",
    [
        ("receipt_scope", {"provider_id": "original", "model": "qualified"}),
        ("receipt_endpoint", "https://original.example/tenant/api/llm/chat/requests/"),
    ],
)
def test_original_request_location_is_immutable_even_under_current_sql_cas(storage, field, value):
    repository, read = storage
    owner = repository()
    run = _run(owner)
    receipt = {**_unsettled_request(), field: value}
    run.metadata["xiaox_runtime"] = {"model_requests": {"original-request": receipt}}
    owner.save(run)
    prior = owner.get(run.run_id)
    changed = copy.deepcopy(prior)
    changed.metadata["xiaox_runtime"]["model_requests"]["original-request"][field] = "replacement"
    with pytest.raises(ValueError, match="identity cannot change"):
        owner.save_if_unchanged(changed, prior)
    assert (
        read(run.run_id)["metadata"]["xiaox_runtime"]["model_requests"]["original-request"][field]
        == value
    )


@pytest.mark.parametrize("field", ["reconciled_response", "reconciled_rejection"])
def test_original_reconciled_terminal_cannot_be_replaced(storage, field):
    repository, read = storage
    owner = repository()
    run = _run(owner)
    receipt = {**_unsettled_request(), "state": "failed", field: {"original": "evidence"}}
    run.metadata["xiaox_runtime"] = {"model_requests": {"original-request": receipt}}
    owner.save(run)
    prior = owner.get(run.run_id)
    changed = copy.deepcopy(prior)
    changed.metadata["xiaox_runtime"]["model_requests"]["original-request"][field] = {
        "forged": True
    }
    with pytest.raises(ValueError, match="response cannot change"):
        owner.save_if_unchanged(changed, prior)
    assert read(run.run_id)["metadata"]["xiaox_runtime"]["model_requests"]["original-request"][
        field
    ] == {"original": "evidence"}

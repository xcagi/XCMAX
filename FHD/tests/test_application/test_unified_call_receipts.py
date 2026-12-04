"""Public receipts preserve original identities, uncertainty and verification boundaries."""

import copy
import json

import pytest

from app.application.agent_orchestrator.run_models import (
    AgentRun,
    AgentStep,
    LLMCall,
    ToolCall,
    llm_call_from_dict,
    tool_call_from_dict,
)
from app.application.agent_orchestrator.trace_payloads import project_call_receipts


def _run():
    return AgentRun(
        user_id="owner",
        message="read original receipts",
        run_id="run-original",
        metadata={
            "task_context": {"task_id": "task-original"},
            "runtime_context": {"tenant_id": "7", "_mod_authorization": {"mod_id": "mod-a"}},
        },
    )


@pytest.mark.parametrize(
    "status",
    [
        "pending",
        "running",
        "unknown",
        "cancelled",
        "waiting_user",
        "blocked",
        "future-status",
        None,
        "",
        False,
    ],
)
def test_persisted_nonterminal_states_never_become_success(status):
    expected = "unknown" if status in ("future-status", None, "", False) else status
    for decode in (llm_call_from_dict, tool_call_from_dict):
        assert decode({"call_id": "original", "status": status}).status == expected


def test_unsettled_model_requests_are_visible_without_completed_llm_calls():
    run = _run()
    run.metadata["xiaox_runtime"] = {
        "model_requests": {
            "request-1": {
                "state": "reserved",
                "attempt": 1,
                "request_group": "logical-model",
                "model": "m",
            },
            "request-2": {
                "state": "unknown",
                "attempt": 2,
                "request_group": "logical-model",
                "model": "m",
                "diagnostic": {
                    "failure_kind": "upstream_timeout",
                    "upstream_error": "private-api-key",
                },
            },
        }
    }
    original = copy.deepcopy(run.to_dict())
    receipts = project_call_receipts(run)
    assert [row["execution"]["status"] for row in receipts] == ["running", "unknown"]
    assert [row["call_id"] for row in receipts] == ["request-1", "request-2"]
    assert receipts[1]["execution"]["error_code"] == "upstream_timeout"
    for index, row in enumerate(receipts, 1):
        assert row["protocol"] == "xcagi.call-receipt.v1"
        assert (row["task_id"], row["run_id"], row["tenant_id"], row["mod_id"]) == (
            "task-original",
            "run-original",
            "7",
            "mod-a",
        )
        assert row["logical_call_id"] == "logical-model"
        assert row["attempt"] == index
        assert row["usage"]["total_tokens"] is None
        assert row["usage"]["cost_units"] is None
        assert row["replay_allowed"] is False
    assert receipts[1]["reconciliation_required"] is True
    assert "private-api-key" not in json.dumps(receipts)
    assert run.to_dict() == original
    assert project_call_receipts(run) == receipts


@pytest.mark.parametrize(
    "trace,expected",
    [
        ({"prompt_tokens": 10}, (10, None, None)),
        ({"prompt_tokens": "invalid", "completion_tokens": 3}, (None, 3, None)),
        ({"prompt_tokens": False, "completion_tokens": 1.5}, (None, None, None)),
        ({"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}, (0, 0, 0)),
    ],
)
def test_missing_invalid_and_zero_usage_remain_distinguishable(trace, expected):
    from app.application.agent_orchestrator.trace_model_usage import _llm_call_from_trace

    run = _run()
    run.llm_calls = [_llm_call_from_trace({"call_id": "model-original", "model": "m", **trace})]
    receipt = project_call_receipts(run)[0]
    assert (
        tuple(
            receipt["usage"][key] for key in ("prompt_tokens", "completion_tokens", "total_tokens")
        )
        == expected
    )
    assert receipt["timing"]["duration_ms"] is None


def test_model_reservation_and_usage_record_share_one_original_receipt():
    run = _run()
    run.llm_calls = [
        LLMCall(call_id="local-call", model="m", metadata={"request_id": "physical-request"})
    ]
    run.metadata["xiaox_runtime"] = {
        "model_requests": {
            "physical-request": {
                "state": "completed",
                "model": "m",
                "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
                "cost_units": 0,
            }
        }
    }
    rows = project_call_receipts(run)
    assert len(rows) == 1
    assert (rows[0]["call_id"], rows[0]["request_id"]) == ("local-call", "physical-request")
    assert rows[0]["usage"]["total_tokens"] == rows[0]["usage"]["cost_units"] == 0
    run.llm_calls.append(
        LLMCall(call_id="second-call", model="m", metadata={"request_id": "physical-request"})
    )
    rows = project_call_receipts(run)
    assert len(rows) == 3  # retain both original observations when identity is ambiguous
    assert rows[0]["execution"]["status"] == "unknown"
    assert rows[0]["execution"]["error_code"] == "model_receipt_identity_conflict"
    assert set(rows[0]["evidence"]["conflicting_call_ids"]) == {"local-call", "second-call"}


@pytest.mark.parametrize(
    "output,state,wait",
    [
        ({"success": True, "execution": {"outcome": "unknown"}}, "unknown", ""),
        ({"success": True, "status": "queued"}, "pending", ""),
        ({"success": False, "pending_approval": True}, "waiting_user", "approval"),
        ({"success": False, "needs_user_input": True}, "waiting_user", "input"),
        ({"success": False, "error_code": "invalid_parameters"}, "failed", ""),
    ],
)
def test_tool_transport_completion_cannot_override_original_outcome(output, state, wait):
    run = _run()
    run.tool_calls = [
        ToolCall("step-1", "node-1", "test", "write", status="completed", output=output)
    ]
    row = project_call_receipts(run)[0]
    assert row["execution"]["status"] == state
    assert row["execution"]["wait_reason"] == wait
    assert row["replay_allowed"] is False
    assert row["verification"]["accepted"] is False


@pytest.mark.parametrize("keys", [("request-a", "request-b"), ("request-b", "request-a")])
def test_conflicting_call_and_request_identity_cannot_bind_or_crash(keys):
    run = _run()
    run.llm_calls = [LLMCall(call_id="request-a", model="m", metadata={"request_id": "request-b"})]
    run.metadata["xiaox_runtime"] = {
        "model_requests": {key: {"state": "completed", "model": "m"} for key in keys}
    }
    original = copy.deepcopy(run.to_dict())
    rows = project_call_receipts(run)
    assert len(rows) == 3
    assert all(row["execution"]["status"] == "unknown" for row in rows)
    assert all(row["execution"]["error_code"] == "model_receipt_identity_conflict" for row in rows)
    assert run.to_dict() == original


def test_failed_verification_does_not_erase_completed_execution_or_publish_secret():
    run = _run()
    step = AgentStep("node-1", "test", "write", step_id="step-1", status="failed")
    call = ToolCall(
        step.step_id,
        step.node_id,
        step.tool_id,
        step.action,
        output={"success": True, "secret": "raw-sensitive-body"},
        metadata={
            "execution_status": "succeeded",
            "verification_contract": {"read_only": False},
            "verification": {
                "status": "failed",
                "accepted": False,
                "report_sha256": "report-proof",
            },
        },
    )
    run.steps, run.tool_calls = [step], [call]
    before = copy.deepcopy(run.to_dict())
    row = project_call_receipts(run)[0]
    assert row["execution"]["status"] == "completed"
    assert row["verification"] == {
        "status": "failed",
        "accepted": False,
        "report_sha256": "report-proof",
    }
    assert "raw-sensitive-body" not in json.dumps(row)
    assert run.to_dict() == before


@pytest.mark.parametrize("status", ["unknown", "cancelled", "failed"])
def test_success_flag_cannot_override_explicit_persisted_uncertainty(status):
    run = _run()
    run.tool_calls = [
        ToolCall("step", "node", "test", "write", status=status, output={"success": True})
    ]
    row = project_call_receipts(run)[0]
    assert row["execution"]["status"] == "unknown"
    assert row["reconciliation_required"] is True


def test_large_integer_cost_does_not_overflow_float_conversion():
    run = _run()
    run.tool_calls = [ToolCall("step", "node", "test", "read", cost_units=10**400)]
    assert project_call_receipts(run)[0]["usage"]["cost_units"] == 10**400


@pytest.mark.parametrize("cost", [0, 9])
def test_recorded_cost_does_not_require_token_evidence(cost):
    from app.application.agent_orchestrator.trace_model_usage import _llm_call_from_trace

    run = _run()
    call = _llm_call_from_trace({"call_id": "model-original", "model": "m", "cost_units": cost})
    call.metadata["usage_ledger"] = {"usage_key": "original-usage-key", "status": "recorded"}
    run.llm_calls = [call]
    row = project_call_receipts(run)[0]
    assert row["usage"]["cost_units"] == cost
    assert row["usage"]["total_tokens"] is None
    assert row["usage"]["usage_key"] == "original-usage-key"
    assert row["timing"]["started_at"] is None


def test_nonfinite_historical_receipt_does_not_publish_invented_fingerprint():
    run = _run()
    run.tool_calls = [ToolCall("step", "node", "test", "read", output={"value": float("nan")})]
    row = project_call_receipts(run)[0]
    assert row["evidence"]["output_sha256"] is None
    assert row["evidence"]["receipt_sha256"] is None


def test_explicit_cancelled_call_is_not_reported_as_failed():
    run = _run()
    run.tool_calls = [
        ToolCall("step", "node", "test", "read", status="cancelled", output={"success": False})
    ]
    assert project_call_receipts(run)[0]["execution"]["status"] == "cancelled"


def test_requested_model_is_not_evidence_of_an_observed_upstream_model():
    run = _run()
    run.llm_calls = [LLMCall(call_id="request-1", model="configured-model", status="failed")]
    run.metadata["xiaox_runtime"] = {
        "model_requests": {
            "request-1": {
                "state": "failed",
                "model": "configured-model",
                "diagnostic": {"outcome": "not_started"},
                "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
            }
        }
    }
    row = project_call_receipts(run)[0]
    assert row["target"]["requested_model"] == "configured-model"
    assert row["target"]["observed_model"] == ""
    assert row["target"]["model_identity_verified"] is False


@pytest.mark.parametrize("source", ["xiaox_child_receipt", "codex_child_receipt"])
def test_child_display_copy_keeps_original_provenance(source):
    run = _run()
    run.tool_calls = [
        ToolCall(
            "step",
            "node",
            "test",
            "write",
            status="completed",
            output={"success": True},
            metadata={
                "source": source,
                "child_run_id": "child-run",
                "child_call_id": "child-call",
                "child_verification": {"output_sha256": "original-output-hash"},
            },
        )
    ]
    row = project_call_receipts(run)[0]
    assert row["evidence"]["display_only"] is True
    assert row["evidence"]["child_run_id"] == "child-run"
    assert row["evidence"]["child_call_id"] == "child-call"
    assert row["evidence"]["output_sha256"] == "original-output-hash"
    assert row["verification"]["accepted"] is False


def test_public_run_projection_keeps_storage_snapshot_unchanged():
    from app.fastapi_routes.domains.agent.route_support import public_run_dict

    run = _run()
    run.llm_calls = [
        LLMCall(
            call_id="original-model",
            status="unknown",
            metadata={"api_key": "credential-do-not-project"},
        )
    ]
    before = copy.deepcopy(run.to_dict())
    public = public_run_dict(run)
    assert public["call_receipts"][0]["execution"]["status"] == "unknown"
    assert "credential-do-not-project" not in json.dumps(public["call_receipts"])
    assert "call_receipts" not in run.to_dict()
    assert run.to_dict() == before


def test_native_public_model_observation_keeps_execution_identity_and_cannot_charge_again():
    from app.application.agent_orchestrator.trace_model_usage import _extract_llm_calls
    from app.application.agent_orchestrator.trace_payloads import runtime_model_observation
    from app.application.agent_runtime.chat import runtime_chat_payload

    run = _run()
    run.metadata["xiaox_runtime"] = {
        "model_requests": {
            "original": {
                "purpose": "execution",
                "state": "completed",
                "provider_id": "actual-provider",
                "model": "requested",
                "observed_model": "actual-model",
                "model_identity_verified": True,
                "started_at": 20.0,
                "termination_reason": "completed",
                "usage": {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5},
                "api_key": "never-public",
            },
            "review": {
                "purpose": "verification",
                "state": "completed",
                "provider_id": "reviewer",
                "observed_model": "review-model",
                "model_identity_verified": True,
                "started_at": 30.0,
            },
            "older": {
                "purpose": "execution",
                "state": "completed",
                "provider_id": "previous-provider",
                "observed_model": "previous-model",
                "model_identity_verified": True,
                "started_at": 10.0,
            },
        }
    }
    before = copy.deepcopy(run.to_dict())
    observation = runtime_model_observation(run)
    payload = runtime_chat_payload(
        {
            "run_id": run.run_id,
            "ok": True,
            "execution_state": "completed",
            "output": "verified result",
            **observation,
        }
    )
    assert (payload["data"]["provider"], payload["data"]["model"]) == (
        "actual-provider",
        "actual-model",
    )
    assert payload["data"]["llm_trace"]["request_id"] == "original"
    assert payload["data"]["llm_trace"]["total_tokens"] == 5
    assert _extract_llm_calls(payload) == []
    assert "never-public" not in json.dumps(payload)
    assert run.to_dict() == before
    assert runtime_model_observation(run) == observation


def test_unknown_native_identity_and_usage_are_not_fabricated_from_requested_model():
    from app.application.agent_orchestrator.trace_payloads import runtime_model_observation

    run = _run()
    run.metadata["xiaox_runtime"] = {
        "model_requests": {
            "unconfirmed": {"model": "requested-only", "state": "unknown", "provider_id": "route"}
        }
    }
    observation = runtime_model_observation(run)
    assert observation["model"] == ""
    assert observation["llm_trace"]["requested_model"] == "requested-only"
    assert observation["llm_trace"]["model_identity_verified"] is False
    assert observation["llm_trace"]["total_tokens"] is None
    assert observation["llm_trace"]["status"] == "unknown"


def test_compression_counts_native_statusless_items_without_inventing_tokens_or_model_calls():
    from openai_codex.generated.v2_all import ContextCompactionThreadItem

    from app.application.agent_orchestrator.trace_payloads import runtime_model_observation
    from app.infrastructure.xiaox.lifecycle import RuntimeEventUnchanged, reduce_runtime_event

    run = _run()
    metadata = {"generation": 1, "thread_id": "thread"}
    run.metadata["xiaox_runtime"] = metadata
    item = ContextCompactionThreadItem(id="one", type="contextCompaction").model_dump(
        by_alias=True, mode="json"
    )
    assert "status" not in item
    event = {
        "method": "item/completed",
        "thread_id": "thread",
        "turn_id": "turn",
        "payload": {"item": item},
    }
    reduce_runtime_event(run, metadata, event, generation=1, host_attempt=1)
    with pytest.raises(RuntimeEventUnchanged):
        reduce_runtime_event(run, metadata, event, generation=1, host_attempt=1)
    before = copy.deepcopy(run.to_dict())
    observation = runtime_model_observation(run)
    assert observation["context_compression"] == {
        "source": "agent_runs.native_lifecycle",
        "completed_count": 1,
        "incomplete_count": 0,
        "interrupted_count": 0,
        "failed_count": None,
        "tokens_saved": None,
    }
    assert run.llm_calls == []
    assert run.to_dict() == before


@pytest.mark.parametrize("turn_state", [None, "failed", "interrupted", "completed"])
def test_started_compaction_without_completion_keeps_its_unknown_outcome(turn_state):
    from openai_codex.generated.v2_all import ContextCompactionThreadItem

    from app.application.agent_orchestrator.trace_payloads import runtime_model_observation
    from app.infrastructure.xiaox.lifecycle import reduce_runtime_event

    run = _run()
    metadata = {"generation": 1, "thread_id": "thread"}
    run.metadata["xiaox_runtime"] = metadata
    item = ContextCompactionThreadItem(id="one", type="contextCompaction").model_dump(
        by_alias=True, mode="json"
    )
    event = {"thread_id": "thread", "turn_id": "turn", "payload": {"item": item}}
    reduce_runtime_event(
        run, metadata, {**event, "method": "item/started"}, generation=1, host_attempt=1
    )
    if turn_state:
        reduce_runtime_event(
            run,
            metadata,
            {
                "thread_id": "thread",
                "turn_id": "turn",
                "method": "turn/completed",
                "payload": {"turn": {"id": "turn", "status": turn_state}},
            },
            generation=1,
            host_attempt=1,
        )
    before = copy.deepcopy(run.to_dict())
    assert runtime_model_observation(run)["context_compression"] == {
        "source": "agent_runs.native_lifecycle",
        "completed_count": 0,
        "incomplete_count": 1,
        "interrupted_count": int(turn_state == "interrupted"),
        "failed_count": None,
        "tokens_saved": None,
    }
    assert run.to_dict() == before
    # A late original item receipt resolves only this compaction observation;
    # an interrupted or failed parent turn remains in its original state.
    reduce_runtime_event(
        run, metadata, {**event, "method": "item/completed"}, generation=1, host_attempt=1
    )
    compression = runtime_model_observation(run)["context_compression"]
    assert compression["completed_count"] == 1
    assert compression["incomplete_count"] == compression["interrupted_count"] == 0
    assert compression["failed_count"] is compression["tokens_saved"] is None
    assert metadata["lifecycle"]["turns"]["turn"]["state"] == (turn_state or "running")
    assert run.llm_calls == []

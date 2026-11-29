"""Intent assessment spends the original ledger without taking the completion reserve."""

import time

import pytest

from app.application.agent_runtime.verification_budget import (
    JOB_HEADER,
    JOB_KEY,
    active_verification_job_id,
    phase_deadline,
    verification_reserve,
)
from app.infrastructure.xiaox.model_gateway import MODEL_PATH
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.test_application.test_goal_verification_budget import reserve, reviewing
from tests.test_application.test_xiaox_model_gateway import gateway as gateway


def intent_phase(store, *, calls=24):
    metadata = store.binding.metadata
    reserve(store.run, metadata, calls=calls)
    reviewing(store.run, metadata)
    store.run.metadata[JOB_KEY]["phase"] = "intent"
    metadata["active_phase"] = "intent"
    metadata["runtime_config"]["max_model_calls"] = calls
    return metadata


def post_intent(client, *, job="verify-original", **body):
    return client.post(
        MODEL_PATH,
        headers={
            "authorization": "Bearer model-secret",
            JOB_HEADER: job,
        },
        json={"model": "local-agent", "input": "frozen original request", "tools": [], **body},
    )


def test_intent_uses_original_budget_and_persists_settled_response(gateway):
    client, store, calls, response, _ = gateway
    metadata = intent_phase(store)
    before = verification_reserve(metadata)
    assert post_intent(client).status_code == 200
    row = next(iter(metadata["model_requests"].values()))
    assert row["purpose"] == "intent" and row["state"] == "completed"
    assert row["verification_response"] == response
    assert row["verification_job_id"] == "verify-original"
    assert verification_reserve(metadata) == before
    assert len(calls) == len(store.run.llm_calls) == 1
    assert store.run.metadata["ai_cost_units_total"] == 2


@pytest.mark.parametrize("job", ["", "forged-job"])
def test_intent_cannot_claim_without_original_host_job(gateway, job):
    client, store, calls, _, _ = gateway
    intent_phase(store)
    assert post_intent(client, job=job).status_code == 403
    assert not calls


@pytest.mark.parametrize(
    "body",
    [
        {"stream": True},
        {
            "tools": [
                {
                    "type": "function",
                    "name": "mcp__xcmax__execute_action",
                    "parameters": {"type": "object"},
                }
            ]
        },
    ],
)
def test_intent_is_tool_free_and_cannot_run_the_executor(gateway, body):
    client, store, calls, _, _ = gateway
    intent_phase(store)
    assert post_intent(client, **body).status_code == 400
    assert not calls


@pytest.mark.parametrize("maximum,prior,expected", [(2, 0, 429), (3, 0, 200), (4, 2, 429)])
def test_intent_preserves_one_execution_and_final_review_slot(gateway, maximum, prior, expected):
    client, store, calls, _, _ = gateway
    metadata = intent_phase(store, calls=maximum)
    metadata["model_requests"] = {
        str(i): {"state": "completed", "purpose": "execution"} for i in range(prior)
    }
    assert post_intent(client).status_code == expected
    assert len(calls) == int(expected == 200)
    assert metadata["runtime_config"]["max_model_calls"] == maximum


def test_intent_preserves_execution_cost_and_final_review_cost(gateway):
    client, store, calls, _, _ = gateway
    store.run.metadata["ai_cost_budget_units"] = 64
    intent_phase(store, calls=4)
    assert post_intent(client).status_code == 402
    assert not calls
    assert store.run.metadata.get("reserved_cost_units", 0) == 0


def test_intent_deadline_does_not_spend_final_review_time(gateway):
    client, store, calls, _, _ = gateway
    metadata = intent_phase(store)
    metadata.update(deadline_at=time.time() + 30, execution_deadline_at=time.time() - 1)
    assert active_verification_job_id(store.run, metadata) == "verify-original"
    assert phase_deadline(store.run, metadata) == metadata["execution_deadline_at"]
    assert post_intent(client).status_code == 408
    assert not calls


def test_unknown_intent_metering_preserves_same_request_and_blocks_retry(gateway):
    client, store, calls, response, _ = gateway
    intent_phase(store)
    response.pop("usage")
    assert post_intent(client).status_code == 502
    assert post_intent(client).status_code == 409
    row = next(iter(store.binding.metadata["model_requests"].values()))
    assert row["state"] == "unknown" and row["purpose"] == "intent"
    assert len(calls) == 1

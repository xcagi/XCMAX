"""Original Responses readback is bounded, owner-bound and never a replay."""

import httpx
import pytest

from app.infrastructure.billing import model_usage as ledger
from tests.test_application.test_xiaox_model_gateway import gateway as gateway
from tests.test_application.test_xiaox_model_gateway import post
from tests.test_application.test_xiaox_model_gateway_settlement import (
    market_gateway as market_gateway,
)


@pytest.mark.parametrize(
    "defect",
    [
        None,
        "settling",
        "foreign_request",
        "changed_config",
        "missing_usage",
        "unverified_attempts",
        "context_rejection",
        "unreleased_context_rejection",
        "zero_usage_missing_receipt",
        "zero_usage_missing_hold",
        "active_during_settlement",
    ],
)
def test_original_market_receipt_reconciles_once_without_model_or_tool_replay(
    market_gateway, monkeypatch, defect
):
    from app.application.market_llm.protocols import Connection
    from app.infrastructure.xiaox.receipt_projection import reconcile_model_receipts

    client, store, calls, response, app, control = market_gateway
    control["status"] = 503
    assert post(client, model="enterprise/local-agent").status_code == 502
    key, original = next(iter(store.binding.metadata["model_requests"].items()))
    store.run.status = "blocked"
    original.update(
        purpose="verification",
        verification_job_id="original-review",
        verification_input_digest="original-evidence",
    )
    receipt = {
        "schema": "xcmax.responses-billing.v1",
        "provider": "enterprise",
        "model": "local-agent",
        "key_source": "platform",
        "config_revision": "rev-1",
        "client_request_id": key,
        "request_id": "original-platform-request",
        "hold_no": "original-hold",
        "billed": True,
        "charge_amount": "0.02",
        "billing_status": "settled",
        "usage": response["usage"],
    }
    if defect == "foreign_request":
        receipt["client_request_id"] = "another-request"
    if defect == "changed_config":
        receipt["config_revision"] = "different-revision"
    payload = {**response, "xcagi": receipt}
    if defect in {"zero_usage_missing_receipt", "zero_usage_missing_hold"}:
        payload["usage"] = receipt["usage"] = {
            "input_tokens": 0,
            "output_tokens": 0,
            "total_tokens": 0,
        }
        receipt.update(billed=False, charge_amount="0.00")
        if defect == "zero_usage_missing_receipt":
            payload.pop("xcagi")
        else:
            receipt.pop("hold_no")
    if defect == "missing_usage":
        payload.pop("usage")
    headers = {"X-XCMax-Upstream-Attempts": "1", "X-XCMax-Upstream-Fallbacks": "0"}
    if defect == "unverified_attempts":
        headers.clear()
    reads = []
    real_client = httpx.Client

    def read(request):
        reads.append(request)
        assert request.method == "GET" and request.url.path.endswith("/" + key)
        assert request.headers["authorization"] == "Bearer original-account-session"
        if defect == "settling":
            return httpx.Response(200, json={"state": "settling", "client_request_id": key})
        if defect in {"context_rejection", "unreleased_context_rejection"}:
            return httpx.Response(
                200,
                json={
                    "state": "completed",
                    "client_request_id": key,
                    "rejection": {
                        "code": "CODEX_UPSTREAM_CONTEXT_LIMIT",
                        "provider": "enterprise",
                        "model": "local-agent",
                        "response_model": response["model"],
                        "key_source": "platform",
                        "config_revision": "rev-1",
                        "billing_status": "released" if defect == "context_rejection" else "held",
                    },
                },
            )
        return httpx.Response(
            200,
            json={
                "state": "completed",
                "client_request_id": key,
                "response": payload,
                "headers": headers,
            },
        )

    monkeypatch.setattr(
        "app.application.agent_runtime.configuration._account_connection",
        lambda owner: Connection("http://127.0.0.1:9876", "original-account-session", None, 5),
    )
    monkeypatch.setattr(
        httpx, "Client", lambda **kw: real_client(transport=httpx.MockTransport(read), **kw)
    )
    if defect == "active_during_settlement":
        from app.infrastructure.billing import model_reservation

        record = model_reservation.record_platform_model_usage

        def activate_after_ledger(**kwargs):
            settled = record(**kwargs)
            store.binding.metadata["coordinator_active"] = True
            return settled

        monkeypatch.setattr(model_reservation, "record_platform_model_usage", activate_after_ledger)
    reconcile_model_receipts(store, store.run)
    reconcile_model_receipts(store, store.run)
    assert len(reads) == 1 and len(calls) == 1
    assert store.run.status == "blocked" and not store.run.tool_calls
    if defect == "context_rejection":
        assert original["state"] == "failed"
        assert not store.binding.metadata["model_reconciliation_required"]
        assert original["diagnostic"]["failure_kind"] == "model_input_over_budget"
        assert "verification_response" not in original
        assert original["verification_job_id"] == "original-review"
        assert original["verification_input_digest"] == "original-evidence"
    elif defect:
        assert (
            original["state"] == "unknown"
            and store.binding.metadata["model_reconciliation_required"]
        )
        assert not store.run.llm_calls
        assert "verification_response" not in original
        if defect == "settling":
            assert original["gateway_receipt_state"] == "settling"
    else:
        assert original["state"] == "completed"
        assert not store.binding.metadata["model_reconciliation_required"]
        assert original["reconciled_response"]["xcagi"]["client_request_id"] == key
        assert original["verification_response"] == payload
        assert original["verification_job_id"] == "original-review"
        assert original["verification_input_digest"] == "original-evidence"
        assert len(store.run.llm_calls) == 1 and store.run.metadata["reserved_cost_units"] == 0
    assert ledger.get_model_wallet("71")["balance_units"] == 100


@pytest.mark.parametrize(
    "defect",
    [
        "changed_endpoint",
        "missing_endpoint",
        "active_owner",
        "foreign_session",
        "malformed_state",
        "malformed_headers",
        "future_lease",
    ],
)
def test_original_receipt_guard_never_dispatches_or_releases_unknown(
    market_gateway, monkeypatch, defect
):
    import time

    from app.application.agent_runtime.configuration import RuntimeSetupError
    from app.application.market_llm.protocols import Connection
    from app.infrastructure.xiaox.receipt_projection import reconcile_model_receipts

    client, store, calls, _, _, control = market_gateway
    control["status"] = 503
    assert post(client, model="enterprise/local-agent").status_code == 502
    key, call = next(iter(store.binding.metadata["model_requests"].items()))
    if defect == "missing_endpoint":
        call.pop("receipt_endpoint")
    if defect == "active_owner":
        store.binding.metadata["coordinator_active"] = True
    if defect == "future_lease":
        call["reconciliation_after"] = time.time() + 120

    def connection(owner):
        assert owner == "71"
        if defect == "foreign_session":
            raise RuntimeSetupError("runtime_login_required", "wrong owner")
        return Connection(
            "https://other-market.example"
            if defect == "changed_endpoint"
            else "http://127.0.0.1:9876",
            "session",
            None,
            5,
        )

    reads = []

    def read(request):
        reads.append(request)
        return httpx.Response(
            200,
            json={
                "client_request_id": key,
                "state": [] if defect == "malformed_state" else "completed",
                "headers": [],
            },
        )

    original_client = httpx.Client
    monkeypatch.setattr(
        "app.application.agent_runtime.configuration._account_connection", connection
    )
    monkeypatch.setattr(
        httpx, "Client", lambda **kw: original_client(transport=httpx.MockTransport(read), **kw)
    )
    reconcile_model_receipts(store, store.run)
    assert call["state"] == "unknown"
    assert len(calls) == 1 and not store.run.llm_calls
    assert len(reads) == (1 if defect in {"malformed_state", "malformed_headers"} else 0)


def test_quota_exhaustion_without_an_authorized_backup_never_spends_retry_calls(market_gateway):
    client, store, calls, _, _, control = market_gateway
    control.update(status=429, body={"detail": {"code": "CODEX_UPSTREAM_QUOTA_EXHAUSTED"}})
    response = post(client, model="enterprise/local-agent")
    assert response.status_code == 429
    assert response.json()["error"]["code"] == "CODEX_UPSTREAM_QUOTA_EXHAUSTED"
    assert len(calls) == 1
    call = next(iter(store.binding.metadata["model_requests"].values()))
    assert call["state"] == "failed" and call["usage"]["total_tokens"] == 0
    assert call["diagnostic"]["failure_kind"] == "model_quota_exhausted"
    assert not store.binding.metadata["model_reconciliation_required"]


@pytest.mark.parametrize(
    "corruption",
    [
        [],
        "legacy",
        {123: {}},
        {"bad-key": []},
        {"bad-key": {"state": []}},
        {"old-key1": {"state": "unknown", "reconciliation_after": "bad"}},
        {"old-key1": {"state": "unknown", "reconciliation_after": float("nan")}},
    ],
)
def test_invalid_historical_request_metadata_never_crashes_scan(gateway, monkeypatch, corruption):
    from app.infrastructure.xiaox.receipt_projection import reconcile_model_receipts

    _, store, calls, _, _ = gateway
    store.binding.metadata["model_requests"] = corruption
    monkeypatch.setattr(
        "app.application.agent_runtime.configuration._account_connection",
        lambda *_: pytest.fail("corrupt history cannot authorize network"),
    )
    reconcile_model_receipts(store, store.run)
    assert not calls

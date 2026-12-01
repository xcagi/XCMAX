"""Authorization backup and market receipt settlement tests."""

import asyncio
import json
import time
from contextlib import contextmanager
from dataclasses import replace
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from app.application.agent_orchestrator.run_models import AgentRun
from app.infrastructure.billing import model_usage as ledger
from app.infrastructure.billing.model_reservation import settle_model_usage
from app.infrastructure.xiaox.model_gateway import (
    MODEL_PATH,
    ModelRequestTimeout,
    _finish,
    model_request_deadline,
    model_request_timeout_seconds,
    request_remaining,
    response_usage,
    router,
)
from app.infrastructure.xiaox.policy import ModelRoute
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.test_application.test_xiaox_model_gateway import gateway as gateway
from tests.test_application.test_xiaox_model_gateway import post


@pytest.fixture
def market_gateway(gateway, monkeypatch):
    client, store, calls, response, app = gateway
    route = replace(
        app.state.xiaox_model_route,
        model="enterprise/local-agent",
        gateway_kind="market",
        credential="account-secret",
        route_token="snapshot-secret",
        config_revision="rev-1",
        key_source="platform",
    )
    app.state.xiaox_model_route = route
    store.binding.metadata["runtime_config"] = route.runtime_identity()
    control = {"status": 200, "receipt": True, "attempts": True}
    monkeypatch.setattr(
        "app.infrastructure.billing.model_reservation.reserve_model_usage",
        lambda **kw: pytest.fail("platform request reserved wallet a second time"),
    )

    def handler(request):
        calls.append(request)
        assert ledger.get_model_wallet("71")["balance_units"] == 100
        assert request.headers["authorization"] == "Bearer account-secret"
        assert request.headers["x-xcmax-route-token"] == "snapshot-secret"
        request_id = request.headers["idempotency-key"]
        if control["status"] != 200:
            extra = {"json": control["body"]} if control.get("body") else {}
            return httpx.Response(control["status"], **extra)
        headers = (
            {"x-xcmax-upstream-attempts": "1", "x-xcmax-upstream-fallbacks": "0"}
            if control["attempts"]
            else {}
        )
        payload = dict(response)
        if control["receipt"]:
            payload["xcagi"] = {
                "schema": "xcmax.responses-billing.v1",
                "provider": "enterprise",
                "model": "local-agent",
                "key_source": "platform",
                "config_revision": "rev-1",
                "client_request_id": request_id,
                "request_id": "platform-" + request_id,
                "hold_no": "hold-" + request_id,
                "billed": True,
                "charge_amount": "0.02",
                "billing_status": "settled",
                "usage": response["usage"],
            }
        if b'"stream":true' in request.content:
            headers["content-type"] = "text/event-stream"
            data = json.dumps(
                control.get("stream_event", {"type": "response.completed", "response": payload})
            )
            return httpx.Response(200, headers=headers, content=f"data: {data}\n\n")
        return httpx.Response(200, headers=headers, json=payload)

    app.state.xiaox_http_client_factory = lambda **kwargs: httpx.AsyncClient(
        transport=httpx.MockTransport(handler), **kwargs
    )
    return (client, store, calls, response, app, control)


def test_model_request_timeout_defaults_above_legacy_60s(monkeypatch):
    monkeypatch.delenv("XCAGI_MODEL_REQUEST_TIMEOUT_SEC", raising=False)
    assert model_request_timeout_seconds() == 300.0


def test_model_request_timeout_is_configurable_and_bounded(monkeypatch):
    monkeypatch.setenv("XCAGI_MODEL_REQUEST_TIMEOUT_SEC", "240")
    assert model_request_timeout_seconds() == 240.0
    monkeypatch.setenv("XCAGI_MODEL_REQUEST_TIMEOUT_SEC", "5")
    assert model_request_timeout_seconds() == 30.0
    monkeypatch.setenv("XCAGI_MODEL_REQUEST_TIMEOUT_SEC", "9999")
    assert model_request_timeout_seconds() == 600.0
    monkeypatch.setenv("XCAGI_MODEL_REQUEST_TIMEOUT_SEC", "abc")
    assert model_request_timeout_seconds() == 300.0


@pytest.mark.parametrize("raw", ["nan", "inf", "-inf"])
def test_nonfinite_request_timeout_cannot_disable_the_deadline(monkeypatch, raw):
    monkeypatch.setenv("XCAGI_MODEL_REQUEST_TIMEOUT_SEC", raw)
    assert model_request_timeout_seconds() == 300.0


@pytest.mark.parametrize("as_date", [False, True])
def test_provider_retry_after_exceeding_task_budget_is_returned_without_replay(gateway, as_date):
    from email.utils import formatdate

    client, store, calls, _, app = gateway
    hint = formatdate(time.time() + 180, usegmt=True) if as_date else "180"

    def limited(request):
        calls.append(request)
        return httpx.Response(429, headers={"Retry-After": hint})

    app.state.xiaox_http_client_factory = lambda **kwargs: httpx.AsyncClient(
        transport=httpx.MockTransport(limited), **kwargs
    )
    response = post(client)
    assert response.status_code == 429
    assert 179 <= int(response.headers["retry-after"]) <= 180
    assert len(calls) == 1
    assert ledger.get_model_wallet("71")["balance_units"] == 100
    assert not store.binding.metadata.get("model_reconciliation_required")


def test_request_trace_and_phase_limits_follow_the_same_run(gateway, monkeypatch):
    client, store, calls, _, _ = gateway
    for phase, seconds in {"connect": 2, "pool": 3, "write": 4, "read": 5}.items():
        monkeypatch.setenv(f"XCAGI_MODEL_{phase.upper()}_TIMEOUT_SEC", str(seconds))
    assert post(client).status_code == 200
    assert calls[0].extensions["timeout"] == {"connect": 2, "pool": 3, "write": 4, "read": 5}
    row = next(iter(store.binding.metadata["model_requests"].values()))
    assert row["trace_id"] == store.run.to_dict()["trace_id"]
    assert row["provider_response_id"] == "resp_1"
    assert row["response_headers_ms"] <= row["duration_ms"]
    assert row["finished_at"] >= row["started_at"]


@pytest.mark.parametrize(
    "status,slow_phase", [(200, "inference"), (503, "inference"), (200, "response")]
)
def test_real_http_slow_headers_and_body_share_bounded_phase_deadlines(
    gateway, monkeypatch, status, slow_phase
):
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    client, store, _, _, app = gateway
    received = []
    stopped = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            received.append(self.path)
            self.rfile.read(int(self.headers["content-length"]))
            if slow_phase == "response":
                stopped.wait(1)
            self.send_response(status)
            self.send_header("Content-Length", "1000")
            self.end_headers()
            try:
                for _ in range(1000):
                    if stopped.wait(0.02):
                        break
                    self.wfile.write(b" ")
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    worker = threading.Thread(target=lambda: server.serve_forever(poll_interval=0.01), daemon=True)
    worker.start()
    route = replace(
        app.state.xiaox_model_route, base_url=f"http://127.0.0.1:{server.server_port}/v1"
    )
    app.state.xiaox_model_route = route
    store.binding.metadata["runtime_config"] = route.runtime_identity()
    app.state.xiaox_http_client_factory = httpx.AsyncClient
    monkeypatch.setenv(f"XCAGI_MODEL_{slow_phase.upper()}_TIMEOUT_SEC", "0.1")
    started = time.monotonic()
    try:
        response = post(client)
        assert response.status_code == 504
        assert time.monotonic() - started < 1
        assert received == ["/v1/responses"]
        row = next(iter(store.binding.metadata["model_requests"].values()))
        assert row["state"] == "unknown"
        assert row["diagnostic"]["request_phase"] == slow_phase
        assert store.binding.metadata["model_reconciliation_required"]
        assert post(client).status_code == 409
        assert received == ["/v1/responses"]
    finally:
        stopped.set()
        server.shutdown()
        server.server_close()
        worker.join(timeout=2)


@pytest.mark.asyncio
async def test_disconnect_during_backoff_stops_the_original_request():
    from starlette.requests import Request

    from app.infrastructure.xiaox.model_gateway import _wait_for_model_retry

    async def disconnected():
        return {"type": "http.disconnect"}

    request = Request({"type": "http"}, receive=disconnected)
    started = time.monotonic()
    assert not await _wait_for_model_retry(request, 60)
    assert time.monotonic() - started < 0.1


def authorize_backup(app, store):
    primary = app.state.xiaox_model_route
    backup = replace(
        primary, model="backup-agent", response_model="backup-agent", provider_id="backup"
    )
    app.state.xiaox_model_routes = (primary, backup)
    store.binding.metadata["runtime_config"]["authorized_model_routes"] = [
        primary.identity,
        backup.identity,
    ]
    return (primary, backup)


@pytest.mark.parametrize("failure", ["connect", "rate_limit"])
def test_authorized_fallback_preserves_payload_budget_and_sticks_to_effective_route(
    gateway, monkeypatch, failure
):
    client, store, calls, response, app = gateway
    primary, backup = authorize_backup(app, store)
    from app.infrastructure.xiaox import model_gateway

    async def no_wait(*args):
        return True

    monkeypatch.setattr(model_gateway, "_wait_for_model_retry", no_wait)
    history = [
        {"role": "user", "content": "continue original task; do not repeat its completed tool"}
    ]

    def respond(request):
        body = json.loads(request.content)
        calls.append(body)
        if body["model"] == primary.model:
            if failure == "connect":
                raise httpx.ConnectError("not sent", request=request)
            return httpx.Response(429)
        return httpx.Response(200, json={**response, "model": backup.response_model})

    app.state.xiaox_http_client_factory = lambda **kwargs: httpx.AsyncClient(
        transport=httpx.MockTransport(respond), **kwargs
    )
    assert post(client, input=history).status_code == 200
    assert [item["model"] for item in calls] == [primary.model, backup.model]
    assert calls[0]["input"] == calls[1]["input"] == history
    assert calls[0]["tools"] == calls[1]["tools"]
    attempts = list(store.binding.metadata["model_requests"].values())
    assert len({item["request_group"] for item in attempts}) == 1
    assert [item["state"] for item in attempts] == ["failed", "completed"]
    assert [item["model"] for item in attempts] == [primary.model, backup.model]
    assert store.run.metadata["runtime_effective_model_route"] == backup.identity
    assert ledger.get_model_wallet("71")["balance_units"] == 98
    opaque = [{"type": "reasoning", "encrypted_content": "backup-private-state", "summary": []}]
    assert post(client, input=opaque).status_code == 200
    assert [item["model"] for item in calls] == [primary.model, backup.model, backup.model]
    assert calls[-1]["input"] == opaque
    assert store.binding.metadata["runtime_config"]["model"] == primary.model


@pytest.mark.parametrize(
    "history",
    [
        [{"id": "provider-saved-item"}],
        [{"type": "reasoning", "summary": []}],
        [{"type": "compaction", "encrypted_content": "state"}],
        [{"type": "message", "role": "user", "content": [{"type": "input_file", "file_id": "f1"}]}],
        [
            {
                "type": "message",
                "role": "user",
                "content": [{"type": "input_image", "image_url": "data:image/png;base64,eA=="}],
            }
        ],
        [{"type": "function_call_output", "call_id": "missing-original-call", "output": "done"}],
    ],
)
def test_nonportable_context_never_crosses_a_model_route(gateway, monkeypatch, history):
    client, store, calls, _, app = gateway
    primary, _ = authorize_backup(app, store)
    from app.infrastructure.xiaox import model_gateway

    async def no_wait(*args):
        return True

    monkeypatch.setattr(model_gateway, "_wait_for_model_retry", no_wait)

    def reject(request):
        calls.append(json.loads(request.content))
        return httpx.Response(429)

    app.state.xiaox_http_client_factory = lambda **kwargs: httpx.AsyncClient(
        transport=httpx.MockTransport(reject), **kwargs
    )
    assert post(client, input=history).status_code == 429
    assert len(calls) == 3
    assert {item["model"] for item in calls} == {primary.model}
    assert all(item["input"] == history for item in calls)
    assert store.run.metadata["runtime_effective_model_route"] == primary.identity


@pytest.mark.parametrize("failure", ["read_timeout", "server_error", "forbidden"])
def test_authorized_backup_does_not_permit_replaying_an_unknown_or_denied_request(gateway, failure):
    client, store, calls, _, app = gateway
    primary, _ = authorize_backup(app, store)

    def fail(request):
        calls.append(json.loads(request.content))
        if failure == "read_timeout":
            raise httpx.ReadTimeout("unknown", request=request)
        return httpx.Response(503 if failure == "server_error" else 403)

    app.state.xiaox_http_client_factory = lambda **kwargs: httpx.AsyncClient(
        transport=httpx.MockTransport(fail), **kwargs
    )
    assert post(client).status_code == (403 if failure == "forbidden" else 502)
    assert [item["model"] for item in calls] == [primary.model]


def test_live_candidate_list_cannot_expand_the_tasks_bound_authorization(gateway):
    client, store, calls, _, app = gateway
    authorize_backup(app, store)
    store.binding.metadata["runtime_config"].pop("authorized_model_routes")
    assert post(client).status_code == 409 and (not calls)


def test_plain_business_file_identifiers_do_not_block_a_self_contained_tool_history():
    from app.infrastructure.xiaox.model_gateway import _portable_fallback_body

    body = {
        "tools": [{"parameters": {"properties": {"file_id": {"type": "string"}}}}],
        "input": [
            {
                "type": "function_call",
                "call_id": "c1",
                "name": "mcp__xcmax__task_evidence",
                "arguments": '{"file_id":"business-id"}',
            },
            {
                "type": "function_call_output",
                "call_id": "c1",
                "output": '{"file_id":"business-id","done":true}',
            },
        ],
    }
    assert _portable_fallback_body(body)
    assert not _portable_fallback_body({**body, "prompt": {"id": "provider-template"}})


def test_backup_capacity_does_not_expand_the_original_output_or_call_budget(gateway, monkeypatch):
    from app.infrastructure.xiaox import model_gateway

    client, store, calls, response, app = gateway
    monkeypatch.setenv("XCAGI_XIAOX_MAX_MODEL_CALLS", "2")
    primary, backup = authorize_backup(app, store)
    backup = replace(backup, max_output_tokens=8000, max_model_calls=100)
    app.state.xiaox_model_routes = (primary, backup)
    config = store.binding.metadata["runtime_config"]
    config.update(authorized_model_routes=[primary.identity, backup.identity], max_model_calls=2)

    async def no_wait(*args):
        return True

    monkeypatch.setattr(model_gateway, "_wait_for_model_retry", no_wait)

    def respond(request):
        body = json.loads(request.content)
        calls.append(body)
        return (
            httpx.Response(429)
            if len(calls) == 1
            else httpx.Response(200, json={**response, "model": backup.model})
        )

    app.state.xiaox_http_client_factory = lambda **kwargs: httpx.AsyncClient(
        transport=httpx.MockTransport(respond), **kwargs
    )
    assert post(client).status_code == 200
    assert [item["max_output_tokens"] for item in calls] == [primary.max_output_tokens] * 2
    assert post(client).status_code == 429
    assert len(calls) == 2


def test_fallback_retry_leaves_verification_inside_original_call_ceiling(gateway, monkeypatch):
    from app.application.agent_runtime.verification_budget import initialize_verification_budget
    from app.infrastructure.xiaox import model_gateway
    from tests.test_application.test_goal_verification_budget import post_review, reviewing

    client, store, calls, response, app = gateway
    monkeypatch.setenv("XCAGI_XIAOX_MAX_MODEL_CALLS", "4")
    primary, backup = authorize_backup(app, store)
    backup = replace(backup, max_model_calls=100)
    app.state.xiaox_model_routes = (primary, backup)
    metadata = store.binding.metadata
    metadata["runtime_config"].update(
        authorized_model_routes=[primary.identity, backup.identity], max_model_calls=4
    )
    metadata["model_requests"] = {
        str(index): {"state": "completed", "purpose": "execution"} for index in range(2)
    }
    initialize_verification_budget(
        store.run, metadata, context_window=32000, max_model_calls=4, total_seconds=60
    )

    async def no_wait(*args):
        return True

    monkeypatch.setattr(model_gateway, "_wait_for_model_retry", no_wait)

    def respond(request):
        body = json.loads(request.content)
        calls.append(body)
        return httpx.Response(429) if len(calls) == 1 else httpx.Response(200, json=response)

    app.state.xiaox_http_client_factory = lambda **kwargs: httpx.AsyncClient(
        transport=httpx.MockTransport(respond), **kwargs
    )
    refused = post(client)
    assert refused.status_code == 429 and "reserved" in refused.text
    assert len(calls) == 1 and len(metadata["model_requests"]) == 3
    assert store.run.metadata["runtime_effective_model_route"] == primary.identity
    reviewing(store.run, metadata)
    assert post_review(client).status_code == 200
    assert len(calls) == 2 and len(metadata["model_requests"]) == 4
    receipt = list(metadata["model_requests"].values())[-1]
    assert receipt["purpose"] == "verification" and receipt["state"] == "completed"
    assert receipt["verification_response"] == response
    assert post_review(client).status_code == 429 and len(calls) == 2


def test_verification_fallback_keeps_job_receipt_and_actual_route_observation(gateway, monkeypatch):
    from app.application.agent_runtime.verification_budget import initialize_verification_budget
    from app.infrastructure.xiaox import model_gateway
    from tests.test_application.test_goal_verification_budget import post_review, reviewing

    client, store, calls, response, app = gateway
    primary, backup = authorize_backup(app, store)
    metadata = store.binding.metadata
    initialize_verification_budget(
        store.run, metadata, context_window=32000, max_model_calls=8, total_seconds=60
    )
    reviewing(store.run, metadata)

    async def no_wait(*args):
        return True

    monkeypatch.setattr(model_gateway, "_wait_for_model_retry", no_wait)

    def respond(request):
        body = json.loads(request.content)
        calls.append(body)
        if len(calls) == 1:
            return httpx.Response(429)
        return httpx.Response(200, json={**response, "model": backup.response_model})

    app.state.xiaox_http_client_factory = lambda **kwargs: httpx.AsyncClient(
        transport=httpx.MockTransport(respond), **kwargs
    )
    assert post_review(client).status_code == 200
    attempts = list(metadata["model_requests"].values())
    assert [row["model"] for row in attempts] == [primary.model, backup.model]
    assert [row["state"] for row in attempts] == ["failed", "completed"]
    assert all(row["purpose"] == "verification" for row in attempts)
    assert all(row["verification_job_id"] == "verify-original" for row in attempts)
    assert len({row["request_group"] for row in attempts}) == 1
    assert [row["observation"]["route_identity"] for row in attempts] == [
        primary.identity,
        backup.identity,
    ]
    assert "verification_response" not in attempts[0]
    assert attempts[1]["verification_response"]["model"] == backup.response_model
    assert ledger.get_model_wallet("71")["balance_units"] == 98


def test_effective_route_change_during_backoff_cannot_move_another_requests_context(
    gateway, monkeypatch
):
    from app.infrastructure.xiaox import model_gateway

    client, store, calls, _, app = gateway
    _, backup = authorize_backup(app, store)

    async def concurrent_change(*args):
        store.run.metadata["runtime_effective_model_route"] = backup.identity
        return True

    monkeypatch.setattr(model_gateway, "_wait_for_model_retry", concurrent_change)

    def reject(request):
        calls.append(request)
        return httpx.Response(429)

    app.state.xiaox_http_client_factory = lambda **kwargs: httpx.AsyncClient(
        transport=httpx.MockTransport(reject), **kwargs
    )
    assert post(client).status_code == 409
    assert len(calls) == 1


def test_market_deadline_uses_signed_budget_and_propagates_parent_ceiling(
    market_gateway, monkeypatch
):
    client, store, calls, response, app, control = market_gateway
    monkeypatch.delenv("XCAGI_MODEL_REQUEST_TIMEOUT_SEC", raising=False)
    route = replace(app.state.xiaox_model_route, request_timeout_seconds=300)
    app.state.xiaox_model_route = route
    store.binding.metadata["runtime_config"] = route.runtime_identity()
    assert model_request_timeout_seconds(route) == 300
    result = post(client, model="enterprise/local-agent")
    assert result.status_code == 200, result.text
    deadline = int(calls[0].headers["x-xcmax-request-deadline-ms"]) / 1000
    assert time.time() < deadline <= store.binding.metadata["deadline_at"] + 0.1
    monkeypatch.setenv("XCAGI_MODEL_REQUEST_TIMEOUT_SEC", "600")
    assert model_request_timeout_seconds(route) == 300
    monkeypatch.setenv("XCAGI_MODEL_REQUEST_TIMEOUT_SEC", "30")
    assert model_request_timeout_seconds(route) == 30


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
        lambda owner: Connection("https://market.example", "original-account-session", None, 5),
    )
    monkeypatch.setattr(
        httpx, "Client", lambda **kw: real_client(transport=httpx.MockTransport(read), **kw)
    )
    reconcile_model_receipts(store, store.run)
    reconcile_model_receipts(store, store.run)
    assert len(reads) == 1 and len(calls) == 1
    assert store.run.status == "blocked" and (not store.run.tool_calls)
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

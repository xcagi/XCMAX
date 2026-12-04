"""Native schema reaches the real HTTP adapter and remains part of one SQL request."""

import json
from copy import deepcopy
from dataclasses import replace
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from fastapi import FastAPI

from modstore_server import llm_api, llm_api_merged, llm_billed_chat, llm_billed_once
from modstore_server import llm_client_requests as ledger
from modstore_server import llm_litellm_router as router
from modstore_server.llm_billing_values import WalletHold
from modstore_server.llm_key_resolver import ChatRouteSnapshot
from tests.llm_request_support import KEY
from tests.llm_request_support import db as db
from tests.platform_model_support import upstream as upstream

FORMAT = {
    "type": "json_schema",
    "json_schema": {
        "name": "contract_result",
        "strict": False,
        "schema": {
            "type": "object",
            "properties": {"passed": {"type": "boolean"}},
            "required": ["passed"],
            "additionalProperties": False,
        },
    },
}
BODY = {
    "provider": "openai",
    "model": "gpt-4o-mini",
    "messages": [{"role": "user", "content": "Return JSON according to the schema."}],
    "max_tokens": 128,
    "client_request_id": KEY,
}


@pytest.fixture
def service(db, monkeypatch, upstream):
    route = ChatRouteSnapshot(
        "openai",
        "gpt-4o-mini",
        "explicit",
        "platform",
        "revision-1",
        "synthetic-key",
        "https://synthetic.invalid/v1",
    )
    wallet = SimpleNamespace(
        preauthorize=AsyncMock(return_value=WalletHold("synthetic-hold", Decimal(".01"), True)),
        settle=AsyncMock(),
        release=AsyncMock(),
    )
    monkeypatch.setattr(llm_billed_once, "JavaWalletClient", lambda **kwargs: wallet)
    monkeypatch.setattr(llm_billed_once, "enforce_risk_limits", Mock())
    monkeypatch.setattr(llm_billed_once, "estimate_preauthorization", lambda *a: Decimal(".01"))
    monkeypatch.setattr(llm_billed_once, "rate_usage", lambda *a: (Decimal(".01"), None))
    monkeypatch.setattr(llm_billed_once, "save_success_log", lambda *a, **k: 11)
    monkeypatch.setattr(llm_billed_once, "save_failure_log", Mock())
    # Force the existing HTTP adapter here; the SDK router contract is tested separately.
    monkeypatch.setattr(router, "available", lambda: False)
    snapshot = AsyncMock(return_value=route)
    monkeypatch.setattr(llm_api_merged, "_requested_chat_snapshot", snapshot)
    candidates = AsyncMock(side_effect=AssertionError("structured call cannot select a backup"))
    monkeypatch.setattr(llm_billed_chat, "list_chat_failover_candidates", candidates)
    app = FastAPI()
    app.include_router(llm_api.router)
    app.dependency_overrides[llm_api.get_db] = lambda: db
    app.dependency_overrides[llm_api._get_current_user] = lambda: SimpleNamespace(id=7)
    return SimpleNamespace(
        app=app,
        wallet=wallet,
        snapshot=snapshot,
        candidates=candidates,
        route=route,
        upstream=upstream,
    )


async def post(service, body, path="/api/llm/chat"):
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=service.app), base_url="http://test"
    ) as client:
        return await client.post(path, json=body)


@pytest.mark.asyncio
@pytest.mark.parametrize("automatic", [False, True])
@pytest.mark.parametrize("format", [None, {"type": "json_object"}, FORMAT])
async def test_http_native_format_reaches_upstream_once_and_changed_schema_conflicts(
    service, automatic, format
):
    body = {**BODY, "model": "auto" if automatic else BODY["model"], "response_format": format}
    first = await post(service, body)
    assert first.status_code == 200, first.text
    replay = await post(service, body)
    assert replay.status_code == 200 and replay.json() == first.json()
    assert len(service.upstream["requests"]) == 1
    wire = json.loads(service.upstream["requests"][0].content)
    assert wire.get("response_format") == format
    assert wire["messages"][-len(BODY["messages"]) :] == BODY["messages"]
    assert wire["max_tokens"] == BODY["max_tokens"]
    changed = deepcopy(FORMAT)
    changed["json_schema"]["schema"]["properties"]["passed"] = {"type": "string"}
    conflict = await post(service, {**body, "response_format": changed})
    assert conflict.status_code == 409
    assert len(service.upstream["requests"]) == 1
    service.wallet.preauthorize.assert_awaited_once()
    service.wallet.settle.assert_awaited_once()
    service.candidates.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("automatic,stream", [(False, False), (True, False), (True, True)])
async def test_absent_format_replays_the_exact_legacy_digest(service, db, automatic, stream):
    body = {**BODY, "model": "auto" if automatic else BODY["model"]}
    legacy = {
        "provider": body["provider"],
        "model": body["model"],
        "messages": body["messages"],
        "max_tokens": body["max_tokens"],
        "conversation_id": None,
        "allow_failover": True,
    }
    if automatic:
        legacy = {
            "operation": "native_auto_chat_stream" if stream else "native_auto_chat",
            "request": {
                **legacy,
                "route_token": None,
                "config_revision": None,
                "key_source": None,
                "tools": None,
                "tool_choice": None,
                "client_request_id": KEY,
            },
        }
    else:
        legacy["operation"] = "sync_chat"
    _, row = ledger.begin(db, 7, KEY, ledger.request_digest(legacy), 90)
    receipt = {
        "ok": True,
        "content": "legacy saved answer",
        "conversation_id": None,
        "usage": {},
        "charge_amount": 0,
        "hold_no": "legacy",
        "key_source": "platform",
        "billed": True,
    }
    ledger.finish(db, row, receipt)
    response = await post(service, body, "/api/llm/chat/stream" if stream else "/api/llm/chat")
    assert response.status_code == 200, response.text
    assert "legacy saved answer" in response.text
    assert service.upstream["requests"] == []
    service.wallet.preauthorize.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "format",
    [
        {"type": "text"},
        {"type": "json_schema"},
        {"type": "json_object", "json_schema": {}},
        {"type": "json_schema", "json_schema": {"name": "result", "schema": {"type": "bogus"}}},
        {"type": "json_schema", "json_schema": {"name": "result", "schema": {}, "strict": "false"}},
    ],
)
async def test_invalid_schema_is_rejected_before_route_resolution_or_payment(service, format):
    response = await post(service, {**BODY, "response_format": format})
    assert response.status_code == 422
    service.snapshot.assert_not_awaited()
    service.wallet.preauthorize.assert_not_awaited()
    assert service.upstream["requests"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "provider,key",
    [
        ("anthropic", "synthetic"),
        ("google", "synthetic"),
        ("minimax", "sk-cp-synthetic"),
    ],
)
async def test_unsupported_protocol_never_silently_drops_format(service, provider, key):
    from modstore_server.llm_chat_proxy import chat_dispatch

    service.snapshot.return_value = replace(service.route, provider=provider, api_key=key)
    response = await post(service, {**BODY, "response_format": FORMAT})
    assert response.status_code == 422
    direct = await chat_dispatch(
        provider,
        api_key=key,
        base_url=None,
        model="fixture",
        messages=BODY["messages"],
        response_format=FORMAT,
    )
    assert direct["ok"] is False and direct["status"] == 422
    service.wallet.preauthorize.assert_not_awaited()
    assert service.upstream["requests"] == []


@pytest.mark.asyncio
async def test_native_format_does_not_retry_or_change_mode_after_rejection(service, monkeypatch):
    monkeypatch.setenv("MODSTORE_LLM_PRIMARY_MAX_ATTEMPTS", "3")
    service.upstream["status"] = 503
    response = await post(service, {**BODY, "response_format": FORMAT})
    assert response.status_code == 409  # Existing original-request reconciliation boundary.
    assert len(service.upstream["requests"]) == 1
    assert json.loads(service.upstream["requests"][0].content)["response_format"] == FORMAT
    service.wallet.preauthorize.assert_awaited_once()
    service.wallet.release.assert_not_awaited()
    service.candidates.assert_not_awaited()


@pytest.mark.asyncio
async def test_stream_endpoint_rejects_unimplemented_format_before_dispatch(service):
    response = await post(service, {**BODY, "response_format": FORMAT}, "/api/llm/chat/stream")
    assert response.status_code == 422
    service.snapshot.assert_not_awaited()
    service.wallet.preauthorize.assert_not_awaited()
    assert service.upstream["requests"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [200, 503])
@pytest.mark.filterwarnings(
    "ignore:Items? .* on TypedDict class .* (is|are) using the `ReadOnly` qualifier:UserWarning"
)
async def test_http_through_real_litellm_and_openai_sdk_preserves_schema_and_single_attempt(
    service, monkeypatch, status
):
    litellm = pytest.importorskip("litellm")
    sent = []

    def upstream(request):
        sent.append(request)
        if status != 200:
            return httpx.Response(status, json={"error": {"message": "synthetic unavailable"}})
        return httpx.Response(
            200,
            json={
                "id": "chatcmpl-native-schema",
                "object": "chat.completion",
                "created": 1,
                "model": "gpt-4o-mini",
                "usage": {"prompt_tokens": 9, "completion_tokens": 5, "total_tokens": 14},
                "choices": [
                    {
                        "index": 0,
                        "finish_reason": "stop",
                        "message": {"role": "assistant", "content": '{"passed":true}'},
                    }
                ],
            },
        )

    service.snapshot.return_value = replace(
        service.route,
        api_key=f"synthetic-native-sdk-{status}",
        base_url=f"https://native-sdk-{status}.invalid/v1",
    )
    monkeypatch.setattr(router, "available", lambda: True)
    monkeypatch.setattr(router, "_ROUTER_CACHE", {})
    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
        monkeypatch.setattr(litellm, "aclient_session", client)
        response = await post(service, {**BODY, "response_format": FORMAT})
    assert response.status_code == (200 if status == 200 else 409), response.text
    assert len(sent) == 1
    assert sent[0].url.path == "/v1/chat/completions"
    wire = json.loads(sent[0].content)
    assert wire["response_format"] == FORMAT
    assert wire["messages"][-len(BODY["messages"]) :] == BODY["messages"]
    assert service.upstream["requests"] == []  # The fallback adapter was never called.
    service.wallet.preauthorize.assert_awaited_once()

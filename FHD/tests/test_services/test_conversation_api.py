"""Legacy conversation contracts exercised against the single active runtime.

These tests keep the historical discovery path while using the authenticated
Responses gateway and SQL receipts. They do not resurrect ApiMixin or its loop.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest

from app.application.agent_runtime.chat import runtime_chat_payload
from app.infrastructure.billing import model_usage as ledger
from app.infrastructure.xiaox.model_gateway import MODEL_PATH
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.test_application.test_xiaox_model_gateway import gateway as gateway
from tests.test_application.test_xiaox_model_gateway import post


@pytest.mark.parametrize("requested, expected", [(None, 1024), (512, 512), (2000, None)])
def test_conversation_output_budget_uses_qualified_route(gateway, requested, expected):
    client, store, calls, _, app = gateway
    route = replace(app.state.xiaox_model_route, max_output_tokens=1024)
    app.state.xiaox_model_route = route
    store.binding.metadata["runtime_config"] = route.runtime_identity()
    result = post(client, **({"max_output_tokens": requested} if requested is not None else {}))
    if expected is None:
        assert result.status_code == 400
        assert calls == [] and not store.binding.metadata.get("model_requests")
        assert ledger.get_model_wallet("71")["balance_units"] == 100
    else:
        assert result.status_code == 200 and len(calls) == 1
        submitted = json.loads(calls[0].content)
        assert submitted["model"] == route.model
        assert submitted["max_output_tokens"] == expected
        assert store.run.llm_calls[0].provider_id == route.provider_id


@pytest.mark.parametrize("field", ["input", "instructions", "tools", "text"])
def test_oversized_context_is_rejected_before_provider_or_billing(gateway, field):
    client, store, calls, _, _ = gateway
    content = "1" * 128000
    value = {
        "input": content,
        "instructions": content,
        "tools": [
            {"type": "function", "name": "mcp__xcmax__capability_search", "description": content}
        ],
        "text": {
            "format": {
                "type": "json_schema",
                "name": "reply",
                "schema": {"type": "object", "description": content},
            }
        },
    }[field]
    result = post(client, max_output_tokens=30, **{field: value})
    assert result.status_code == 400
    assert "context" in result.json()["detail"].lower()
    assert calls == [] and not store.binding.metadata.get("model_requests")
    assert ledger.get_model_wallet("71")["balance_units"] == 100


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(
    "window, output, status", [(16384, 1024, 400), (32000, 1024, 200), (32000, 20000, 400)]
)
def test_same_input_uses_selected_capacity_and_actual_output_reserve(
    gateway, stream, window, output, status
):
    client, store, calls, reply, app = gateway
    route = replace(app.state.xiaox_model_route, context_window=window, max_output_tokens=output)
    app.state.xiaox_model_route = route
    store.binding.metadata["runtime_config"] = route.runtime_identity()
    original = "1" * 80000

    def respond(request):
        calls.append(json.loads(request.content))
        if stream:
            event = json.dumps({"type": "response.completed", "response": reply})
            return httpx.Response(
                200, headers={"content-type": "text/event-stream"}, content=f"data: {event}\n\n"
            )
        return httpx.Response(200, json=reply)

    app.state.xiaox_http_client_factory = lambda **kwargs: httpx.AsyncClient(
        transport=httpx.MockTransport(respond), **kwargs
    )
    result = post(client, input=original, stream=stream, max_output_tokens=output)
    assert result.status_code == status
    if status == 200:
        assert len(calls) == 1
        assert calls[0]["input"] == original and calls[0]["max_output_tokens"] == output
        assert ledger.get_model_wallet("71")["balance_units"] == 98
    else:
        assert calls == [] and not store.binding.metadata.get("model_requests")
        assert ledger.get_model_wallet("71")["balance_units"] == 100


@pytest.mark.parametrize(
    "kind, field",
    [
        ("reasoning", "encrypted_content"),
        ("compaction", "encrypted_content"),
        ("input_image", "image_url"),
        ("input_file", "file_data"),
    ],
)
@pytest.mark.parametrize("large_text", [False, True])
def test_opaque_input_is_preserved_without_hiding_oversized_text(gateway, kind, field, large_text):
    client, store, calls, _, _ = gateway
    opaque = {"type": kind, field: "a" * 150000}
    history = (
        [opaque]
        if kind in {"reasoning", "compaction"}
        else [{"type": "message", "role": "user", "content": [opaque]}]
    )
    history.append({"role": "user", "content": "1" * (128000 if large_text else 10)})
    result = post(client, input=history)
    if large_text:
        assert result.status_code == 400 and calls == []
        assert not store.binding.metadata.get("model_requests")
        assert ledger.get_model_wallet("71")["balance_units"] == 100
    else:
        assert result.status_code == 200 and len(calls) == 1
        assert json.loads(calls[0].content)["input"] == history


@pytest.mark.parametrize("kind", [["compaction"], {"type": "compaction"}])
def test_malformed_type_cannot_exempt_large_input_from_text_budget(gateway, kind):
    client, store, calls, _, _ = gateway
    result = post(client, input=[{"type": kind, "encrypted_content": "1" * 128000}])
    assert result.status_code == 400 and "context" in result.json()["detail"].lower()
    assert calls == [] and not store.binding.metadata.get("model_requests")
    assert ledger.get_model_wallet("71")["balance_units"] == 100


@pytest.mark.parametrize("with_media", [False, True])
@pytest.mark.parametrize("large_text", [False, True])
def test_prompt_variables_respect_text_budget_and_preserve_original_payload(
    gateway, with_media, large_text
):
    client, store, calls, _, _ = gateway
    variables = {"question": "1" * (128000 if large_text else 10)}
    if with_media:
        variables.update(
            image={"type": "input_image", "image_url": "data:image/png;base64," + "a" * 150000},
            file={"type": "input_file", "file_data": "a" * 150000, "filename": "input.pdf"},
        )
    prompt = {"id": "pmpt-audit", "variables": variables}
    result = post(client, prompt=prompt)
    if large_text:
        assert result.status_code == 400 and "context" in result.json()["detail"].lower()
        assert calls == [] and not store.binding.metadata.get("model_requests")
        assert ledger.get_model_wallet("71")["balance_units"] == 100
    else:
        assert result.status_code == 200 and len(calls) == 1
        assert json.loads(calls[0].content)["prompt"] == prompt


def test_authorized_fallback_preserves_text_budget_and_original_input(gateway, monkeypatch):
    from app.infrastructure.xiaox import model_gateway
    from tests.test_application.test_xiaox_model_gateway_settlement import authorize_backup

    client, store, calls, reply, app = gateway
    primary, backup = authorize_backup(app, store)

    async def no_wait(*args):
        return True

    monkeypatch.setattr(model_gateway, "_wait_for_model_retry", no_wait)

    def limited(request):
        body = json.loads(request.content)
        calls.append(body)
        return (
            httpx.Response(429)
            if body["model"] == primary.model
            else httpx.Response(200, json={**reply, "model": backup.model})
        )

    app.state.xiaox_http_client_factory = lambda **kwargs: httpx.AsyncClient(
        transport=httpx.MockTransport(limited), **kwargs
    )
    result = post(client, input="1" * 80000)
    assert result.status_code == 200
    assert [item["model"] for item in calls] == [primary.model, backup.model]
    assert all(item["input"] == "1" * 80000 for item in calls)
    assert all(item["max_output_tokens"] == primary.max_output_tokens for item in calls)
    requests = list(store.binding.metadata["model_requests"].values())
    assert [item["state"] for item in requests] == ["failed", "completed"]
    assert len({item["request_group"] for item in requests}) == 1
    assert store.run.metadata["runtime_effective_model_route"] == backup.identity
    assert ledger.get_model_wallet("71")["balance_units"] == 98


@pytest.mark.parametrize("stream", [False, True])
def test_model_usage_is_queryable_after_sql_reopen(gateway, trusted_actor, stream):
    from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
    from app.infrastructure.xiaox.binding import XiaoxBindingStore
    from app.mod_sdk.employee_specialized_tools import TOOL_REGISTRY
    from tests.test_application.test_xiaox_binding import make_binding

    client, _, calls, _, app = gateway
    actor = trusted_actor(user_id=71)
    route = app.state.xiaox_model_route
    store, run, grant = make_binding(actor, runtime_config=route.runtime_identity())
    app.state.xiaox_binding_store = store
    app.state.xiaox_run_id = run.run_id
    response = client.post(
        MODEL_PATH,
        headers={"authorization": f"Bearer {grant.model_token}"},
        json={"model": route.model, "input": "test", "stream": stream},
    )
    assert response.status_code == 200 and len(calls) == 1
    reopened = XiaoxBindingStore(SQLAlchemyAgentRunRepository(session_factory=actor.factory))
    saved = reopened.get(run.run_id)
    assert len(saved.run.llm_calls) == 1
    receipt = saved.run.llm_calls[0]
    assert (receipt.provider_id, receipt.model) == (route.provider_id, route.model)
    assert (receipt.prompt_tokens, receipt.completion_tokens, receipt.total_tokens) == (
        1500,
        500,
        2000,
    )
    summary = asyncio.run(
        TOOL_REGISTRY["query_local_token_usage"](
            {"user_id": "71", "run_id": run.run_id}, actor.context
        )
    )
    assert summary["ok"] is True
    assert summary["usage_summary"] == {
        "total_calls": 1,
        "prompt_tokens": 1500,
        "completion_tokens": 500,
        "total_tokens": 2000,
        "cost_units": 2,
    }
    assert summary["groups"][route.model]["total_tokens"] == 2000
    assert ledger.get_model_wallet("71")["balance_units"] == 98


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["completed", "waiting_user", "waiting_approval", "blocked"])
async def test_compatibility_chat_keeps_canonical_response_fields(monkeypatch, state):
    from app.domain.shared_services.conversation.manager import AIConversationService

    original = runtime_chat_payload(
        {
            "ok": state == "completed",
            "execution_state": state,
            "run_id": "original-run",
            "output": "请提供客户名称" if state == "waiting_user" else "本轮真实答复",
            "needs_user_input": state == "waiting_user",
            "pending_approval": state == "waiting_approval",
            "clarification": {"question": "请提供客户名称", "missing_slots": ["customer_name"]},
            "business_receipts": [{"id": "receipt-1", "status": state}],
        },
        conversation_id="original-conversation",
    )
    app = SimpleNamespace(process_chat=Mock(return_value=original))
    monkeypatch.setattr("app.application.get_ai_chat_app_service", lambda: app)
    service = AIConversationService.__new__(AIConversationService)
    context = {"conversation_id": "original-conversation", "file_context": {"name": "input.csv"}}
    result = await service.chat("owner", "当前请求", context, "web")
    app.process_chat.assert_called_once_with(
        "owner", "当前请求", context, "web", {"name": "input.csv"}
    )
    assert result["text"] == original["response"] == result["message"]
    assert result["action"] == original["data"]["action"]
    assert result["data"] == original["data"]
    assert result["success"] is (state == "completed")
    assert result["needs_user_input"] is (state == "waiting_user")
    assert result["requires_confirmation"] is (state == "waiting_approval")
    assert result["execution_state"] == state and result["run_id"] == "original-run"

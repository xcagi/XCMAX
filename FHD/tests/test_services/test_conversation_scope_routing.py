"""Isolation regressions for conversation scope and nested model calls."""

from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from app.application.agent_task_context import (
    scoped_conversation_user_id,
    scoped_personal_memory_id,
)


@pytest.mark.parametrize("action", ["新增", "修改", "更新", "删除"])
def test_describing_a_previous_write_does_not_request_another_write(action):
    from app.domain.conversation.services.chat_tool_intent import looks_like_business_db_write

    assert not looks_like_business_db_write(f"刚才{action}的客户，联系人现在是谁？请查询实际记录。")
    assert looks_like_business_db_write(f"把刚才{action}的客户，联系人改为测试员")


def test_state_scope_binds_owner_tenant_mod_and_conversation():
    base = {"local_user_id": 1, "tenant_id": 1, "mod_id": "a", "conversation_id": "same"}
    key = scoped_conversation_user_id("caller", base)
    assert scoped_conversation_user_id("different-body-user", base) == key
    for field, value in [
        ("local_user_id", 2),
        ("tenant_id", 2),
        ("mod_id", "b"),
        ("conversation_id", "other"),
    ]:
        assert scoped_conversation_user_id("caller", {**base, field: value}) != key


def test_personal_memory_scope_survives_sessions_but_respects_owner_boundaries():
    base = {"local_user_id": 1, "tenant_id": 1, "mod_id": "a", "session_id": "first"}
    key = scoped_personal_memory_id(base)
    assert scoped_personal_memory_id({**base, "session_id": "next"}) == key
    for field, value in [
        ("local_user_id", 2),
        ("tenant_id", 2),
        ("mod_id", "b"),
    ]:
        assert scoped_personal_memory_id({**base, field: value}) != key


def test_provider_registry_does_not_retain_previous_users_adapter(monkeypatch):
    from app.infrastructure.llm.providers import registry

    monkeypatch.setattr(registry, "_routing_order", lambda: ("modstore",))
    providers = registry.LLMProviderRegistry()
    assert providers.resolve(conversation_service=SimpleNamespace(modstore_adapter=object()))
    assert providers.resolve(conversation_service=SimpleNamespace(modstore_adapter=None)) is None


def test_nested_non_agent_calls_keep_each_threads_model_without_environment_key(monkeypatch):
    from app.infrastructure.llm import client as routing

    monkeypatch.setattr(routing, "_first_api_key", lambda: ("", None))
    # The assertion below is for online mode; other tests may have switched the
    # process-wide LLM mode to offline, where an API key is intentionally optional.
    monkeypatch.setattr(routing, "resolve_mode", lambda: "online")

    def run(model):
        payload = {"model": model, "choices": [{"message": {"content": model}}]}
        reply = SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=model, tool_calls=[]))],
            model_dump=lambda: payload,
        )
        client = MagicMock()
        client.chat.completions.create.return_value = reply
        with routing.llm_client_scope(client, model):
            result = routing.get_llm_client().chat.completions.create(
                model=routing.resolve_chat_model(), messages=[{"role": "user", "content": "test"}]
            )
        assert result.model_dump()["model"] == model
        assert {call.kwargs["model"] for call in client.chat.completions.create.call_args_list} == {
            model
        }

    with ThreadPoolExecutor(max_workers=2) as workers:
        list(workers.map(run, ["owner-a/model", "owner-b/model"]))
    with pytest.raises(RuntimeError):
        routing.require_api_key()


@pytest.mark.asyncio
@pytest.mark.parametrize("suffix", ["", "_batch"])
async def test_json_chat_routes_bind_request_credentials_lazily(monkeypatch, suffix):
    import asyncio

    from starlette.requests import Request

    from app.application import planner_compat_service as service
    from app.infrastructure.llm.client import get_llm_client, resolve_mode

    request, client = Request({"type": "http", "headers": []}), object()
    turn_id = "request-credentials-turn"
    body = (
        service.XcagiCompatChatBatchBody(messages=["hello"], context={"turn_id": turn_id})
        if suffix
        else service.XcagiCompatChatBody(message="hello", context={"turn_id": turn_id})
    )
    factory = MagicMock(return_value=client)
    monkeypatch.setattr(service, "create_modstore_openai_client_from_request", factory)
    expected_body = body.model_dump(exclude={"context"})
    if not suffix:
        expected_body["mode"] = resolve_mode()

    async def execute(actual_request, actual_body):
        assert actual_request is request
        assert actual_body.model_dump(exclude={"context"}) == expected_body
        assert actual_body.context["turn_id"] == turn_id
        factory.assert_not_called()
        assert await asyncio.to_thread(get_llm_client) is client
        return {"success": True}

    monkeypatch.setattr(service, f"_execute_compat_chat{suffix}_impl", execute)
    expected = {"success": True} if suffix else {"success": True, "turn_id": turn_id}
    assert await getattr(service, f"execute_compat_chat{suffix}")(request, body) == expected
    factory.assert_called_once_with(request)


def test_platform_worker_scope_keeps_model_and_credentials_out_of_environment(monkeypatch):
    from app.domain.shared_services.conversation.modstore_adapter import (
        ModstoreOpenAICompatibleClient,
        ModstorePlatformAdapter,
    )
    from app.infrastructure.llm import client as routing

    adapter = ModstorePlatformAdapter(auth_token="fake-owner-a")
    adapter.default_provider, adapter.default_model = "owner-a", "model"
    with routing.llm_client_factory_scope(lambda: ModstoreOpenAICompatibleClient(adapter)):
        snapshot = routing.capture_worker_llm_scope({"local_user_id": 17})
    monkeypatch.setenv("MODSTORE_AUTH_TOKEN", "fake-owner-b")
    monkeypatch.setenv("LLM_MODEL", "owner-b/model")
    with routing.llm_client_factory_scope(lambda: routing.restore_worker_llm_client(snapshot)):
        assert routing.get_llm_client().adapter.auth_token == "fake-owner-a"
        assert routing.resolve_chat_model() == "owner-a/model"
    with routing.llm_client_factory_scope(
        lambda: routing.restore_worker_llm_client({"kind": "unavailable"})
    ):
        with pytest.raises(RuntimeError, match="不能回退"):
            routing.get_llm_client()


def test_resumed_worker_resolves_only_the_authenticated_tasks_account(monkeypatch):
    import httpx

    from app.domain.shared_services.conversation import modstore_adapter
    from app.fastapi_routes import market_account
    from app.infrastructure.llm import client as routing

    def resolved(request):
        assert request.headers["Authorization"] == "Bearer fake-task-owner"
        assert request.url.path == "/api/llm/resolve-chat-default"
        return httpx.Response(
            200, json={"ok": True, "provider": "account", "model": "task-default"}
        )

    monkeypatch.setattr(
        modstore_adapter,
        "_httpx_sync_client",
        lambda **kwargs: httpx.Client(transport=httpx.MockTransport(resolved), **kwargs),
    )
    monkeypatch.setenv("MODSTORE_PLATFORM_URL", "https://market.invalid")
    reader = MagicMock(return_value="fake-task-owner")
    monkeypatch.setattr(market_account, "latest_session_market_token", reader)
    snapshot = routing.capture_worker_llm_scope({"local_user_id": 17})
    assert snapshot == {"kind": "account", "owner": 17}
    client, model = routing.restore_worker_llm_client(snapshot)
    assert client.adapter.auth_token == "fake-task-owner"
    assert model == "account/task-default"
    reader.assert_called_once_with(user_id=17)
    reader.return_value = ""
    with pytest.raises(RuntimeError, match="重新登录"):
        routing.restore_worker_llm_client(snapshot)
    with routing.llm_client_factory_scope(lambda: routing.restore_worker_llm_client(snapshot)):
        nested_snapshot = routing.capture_worker_llm_scope({"local_user_id": 18})
    assert nested_snapshot == {"kind": "unavailable"}
    with routing.llm_client_factory_scope(
        lambda: routing.restore_worker_llm_client(nested_snapshot)
    ):
        with pytest.raises(RuntimeError, match="不能回退"):
            routing.get_llm_client()

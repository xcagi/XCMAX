"""Legacy intent contracts at the single runtime and request-mode boundaries."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, Mock

import pytest

from app.infrastructure.llm import client
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor


@pytest.mark.parametrize(
    ("mode", "expected"),
    [
        ("offline", "offline"),
        ("local", "offline"),
        ("OFFLINE", "offline"),
        ("ollama", "offline"),
        ("online", "online"),
        ("cloud", "online"),
        ("api", "online"),
    ],
)
def test_legacy_mode_aliases_match_environment_and_request_scope(monkeypatch, mode, expected):
    from app.application.planner_compat.offline import is_offline

    monkeypatch.setattr(client, "_mode", "online" if expected == "offline" else "offline")
    monkeypatch.setenv("FHD_LLM_MODE", mode)
    assert client._env_mode() == expected
    with client.request_llm_mode(mode):
        assert client.resolve_mode() == expected
        assert is_offline(mode) is (expected == "offline")
    assert client.resolve_mode() != expected


@pytest.mark.parametrize("mode", [None, "", "deepseek"])
@pytest.mark.parametrize("default", ["online", "offline"])
def test_unselected_or_unknown_mode_preserves_current_configuration(monkeypatch, mode, default):
    from app.application.planner_compat.offline import is_offline

    monkeypatch.setattr(client, "_mode", default)
    with client.request_llm_mode(mode):
        assert client.resolve_mode() == default
        assert is_offline(mode) is (default == "offline")


@pytest.mark.asyncio
async def test_mode_aliases_remain_request_local_and_restore_after_failure(monkeypatch):
    monkeypatch.setattr(client, "_mode", "online")
    ready = asyncio.Event()
    entered = 0

    async def observe(mode):
        nonlocal entered
        try:
            with client.request_llm_mode(mode):
                entered += 1
                if entered == 2:
                    ready.set()
                await asyncio.wait_for(ready.wait(), timeout=5)
                observed = await asyncio.to_thread(client.resolve_mode)
                with pytest.raises(ValueError, match="probe"):
                    with client.request_llm_mode("local"):
                        raise ValueError("probe")
                assert client.resolve_mode() == observed
                return observed
        finally:
            assert client.resolve_mode() == "online"

    assert await asyncio.gather(observe("local"), observe("online")) == ["offline", "online"]
    assert client.resolve_mode() == "online"


@pytest.fixture
def runtime_surface(monkeypatch, tmp_path):
    from app.application.agent_runtime import chat, gateway
    from app.application.ai_chat_app_service import AIChatApplicationService

    monkeypatch.setattr(client, "_mode", "online")
    monkeypatch.setenv("XCAGI_DIALOGUE_MEMORY_DIR", str(tmp_path / "dialogue"))
    service = AIChatApplicationService()
    monkeypatch.setattr(chat, "_chat_file_lock_path", lambda _owner: tmp_path / "chat.lock")
    monkeypatch.setattr(service, "_persist_chat_turn", Mock(return_value={"status": "saved"}))
    monkeypatch.setattr(service, "_persist_recallable_chat_turn", Mock())
    for name in ("_inject_excel_vector_context", "_inject_wechat_contact_context"):
        monkeypatch.setattr(service, name, Mock(side_effect=lambda message, context: context))
    execute = Mock(
        return_value={
            "ok": False,
            "run_id": "original-run",
            "execution_state": "failed",
            "output": "runtime failure",
        }
    )
    monkeypatch.setattr(gateway, "run_runtime_task", execute)
    return service, execute


@pytest.mark.parametrize(
    "source", ["pro", "pro_mode", "promode", "pro-mode", "PRO", "web", None, ""]
)
def test_all_legacy_source_aliases_use_the_same_runtime(runtime_surface, source):
    service, execute = runtime_surface
    payload = service.process_chat("source-alias", "生成发货单", source=source)
    execute.assert_called_once()
    request = execute.call_args.kwargs
    assert request["task"] == "生成发货单"
    assert request["completion_mode"] == "auto"
    assert request["runtime_context"]["ai_feature_channel"] == "smart_chat"
    assert payload["success"] is False
    assert payload["run_id"] == "original-run"
    assert payload["data"]["action"] == "runtime_reply"
    assert not payload.get("toolCall")


@pytest.mark.parametrize(
    ("env", "context_skip"),
    [
        (None, None),
        ("1", None),
        ("true", None),
        ("yes", None),
        ("on", None),
        ("0", None),
        ("", None),
        (None, True),
        (None, False),
    ],
)
def test_retired_intent_flags_do_not_bypass_runtime_or_fabricate_success(
    monkeypatch, runtime_surface, env, context_skip
):
    if env is None:
        monkeypatch.delenv("XCAGI_SKIP_INTENT_LLM", raising=False)
    else:
        monkeypatch.setenv("XCAGI_SKIP_INTENT_LLM", env)
    service, execute = runtime_surface
    context = {} if context_skip is None else {"skip_intent_llm": context_skip}
    payload = service.process_chat("intent-flags", "确认", context=context)
    execute.assert_called_once()
    assert execute.call_args.kwargs["task"] == "确认"
    assert payload["success"] is False
    assert payload["execution_state"] == "failed"
    assert payload["business_completed"] is False
    assert not payload.get("toolCall")


@pytest.fixture
def preference_actor(monkeypatch, trusted_actor):
    from app.domain.shared_services import user_preference_service

    monkeypatch.setattr(
        user_preference_service,
        "get_user_preference_service",
        user_preference_service.UserPreferenceService,
    )
    return trusted_actor(user_id=71, tenant_id=7)


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("aiMode", "offline"),
        ("aiMode", "local"),
        ("aiMode", "OFFLINE"),
        ("aiModel", "local"),
        ("aiModel", "offline"),
    ],
)
def test_saved_offline_preference_blocks_direct_chat_before_enrichment(
    runtime_surface, preference_actor, key, value
):
    from app.application.tenant_workspace_prefs import set_owner_preference

    set_owner_preference("tenant:7", key, value)
    service, execute = runtime_surface
    payload = service.process_chat(
        "untrusted-body-id",
        "普通问答",
        context={
            **preference_actor.context,
            "local_user_id": 71,
            "conversation_id": "offline-preference",
        },
    )
    execute.assert_not_called()
    service._inject_excel_vector_context.assert_not_called()
    service._inject_wechat_contact_context.assert_not_called()
    assert payload["success"] is False
    assert payload["data"]["mode"] == "offline"
    assert payload["data"]["model_called"] is False


def test_compat_basic_request_resolves_authenticated_saved_mode(monkeypatch, preference_actor):
    from app.application import planner_compat_service as compat
    from app.application.tenant_workspace_prefs import set_owner_preference
    from app.fastapi_routes.xcagi_compat_chat_models import XcagiCompatChatBody

    set_owner_preference("tenant:7", "aiMode", "offline")
    body = XcagiCompatChatBody(
        message="普通问答",
        mode="basic",
        user_id="tenant:999",
        context={"conversation_id": "prefs-compat"},
    )
    prepared = compat._prepare_compat_chat_body(preference_actor.request, body)
    assert prepared.mode == "offline"
    assert prepared.context["user_id"] == str(preference_actor.user_id)
    assert body.mode == "basic"


@pytest.mark.asyncio
async def test_offline_attachment_evidence_never_starts_model_enrichment(monkeypatch, tmp_path):
    from app.application import attachment_evidence
    from app.application import planner_compat_service as compat
    from app.fastapi_routes.xcagi_compat_chat_models import XcagiCompatChatBody

    monkeypatch.setenv("XCAGI_DATA_DIR", str(tmp_path))
    collect = AsyncMock(side_effect=AssertionError("offline must not collect model evidence"))
    monkeypatch.setattr(attachment_evidence, "collect_evidence", collect)
    body = XcagiCompatChatBody(
        message="查看文件",
        mode="offline",
        context={
            "user_id": "71",
            "local_user_id": 71,
            "tenant_id": 7,
            "artifact_ids": ["private-file"],
        },
    )
    prepared, trace = await compat._with_attachment_evidence(body)
    assert prepared is body
    assert trace == []
    collect.assert_not_awaited()


@pytest.mark.parametrize("explicit", ["online", "offline", "local"])
def test_explicit_request_mode_precedes_saved_preference(monkeypatch, preference_actor, explicit):
    from app.application import tenant_workspace_prefs as prefs
    from app.application.planner_compat.offline import resolve_chat_mode

    reader = Mock(side_effect=AssertionError("explicit mode must not read a saved default"))
    monkeypatch.setattr(prefs, "get_owner_preferences", reader)
    expected = "online" if explicit == "online" else "offline"
    assert resolve_chat_mode(explicit, preference_actor.context) == expected
    with client.request_llm_mode(explicit):
        assert resolve_chat_mode(None, preference_actor.context) == expected
    reader.assert_not_called()


def test_preference_read_failure_cannot_fall_back_to_online(
    monkeypatch, runtime_surface, preference_actor
):
    import sqlite3

    from app.application import tenant_workspace_prefs as prefs

    monkeypatch.setattr(
        prefs, "get_owner_preferences", Mock(side_effect=sqlite3.OperationalError("read failed"))
    )
    service, execute = runtime_surface
    with pytest.raises(sqlite3.OperationalError, match="read failed"):
        service.process_chat("caller", "普通问答", context=preference_actor.context)
    execute.assert_not_called()
    service._inject_excel_vector_context.assert_not_called()
    service._inject_wechat_contact_context.assert_not_called()
    assert client.resolve_mode() == "online"


def test_untrusted_body_owner_never_selects_another_owners_preferences(monkeypatch):
    from app.application import tenant_workspace_prefs as prefs
    from app.application.planner_compat.offline import resolve_chat_mode

    monkeypatch.setattr(client, "_mode", "online")
    reader = Mock(side_effect=AssertionError("unbound owner must not read preferences"))
    monkeypatch.setattr(prefs, "get_owner_preferences", reader)
    assert (
        resolve_chat_mode("basic", {"local_user_id": 71, "tenant_id": 7, "user_id": "tenant:7"})
        == "online"
    )
    reader.assert_not_called()


def test_revoked_actor_stops_before_preference_read_or_online_execution(
    monkeypatch, runtime_surface, preference_actor
):
    from app.application import tenant_workspace_prefs as prefs
    from app.application.agent_orchestrator.runtime_context import RuntimeContextOwnershipError
    from app.db.models.user import User

    with preference_actor.factory.begin() as db:
        db.get(User, preference_actor.user_id).is_active = False
    reader = Mock(side_effect=AssertionError("revoked actor must not read preferences"))
    monkeypatch.setattr(prefs, "get_owner_preferences", reader)
    service, execute = runtime_surface
    with pytest.raises(RuntimeContextOwnershipError):
        service.process_chat("caller", "普通问答", context=preference_actor.context)
    reader.assert_not_called()
    execute.assert_not_called()


@pytest.mark.asyncio
async def test_saved_modes_are_owner_scoped_across_overlapping_requests(monkeypatch, trusted_actor):
    from app.application import tenant_workspace_prefs as prefs
    from app.application.planner_compat.offline import resolve_chat_mode
    from app.domain.shared_services import user_preference_service

    monkeypatch.setattr(client, "_mode", "online")
    monkeypatch.setattr(
        user_preference_service,
        "get_user_preference_service",
        user_preference_service.UserPreferenceService,
    )
    first = trusted_actor(user_id=71, tenant_id=7)
    second = trusted_actor(user_id=72, tenant_id=8)
    prefs.set_owner_preference("tenant:7", "aiMode", "offline")
    prefs.set_owner_preference("tenant:8", "aiMode", "online")
    ready = asyncio.Event()
    entered = 0

    async def observe(actor):
        nonlocal entered
        chosen = await asyncio.to_thread(resolve_chat_mode, "basic", actor.context)
        with client.request_llm_mode(chosen):
            entered += 1
            if entered == 2:
                ready.set()
            await asyncio.wait_for(ready.wait(), timeout=5)
            assert resolve_chat_mode(None, actor.context) == chosen
            return await asyncio.to_thread(client.resolve_mode)

    assert await asyncio.gather(observe(first), observe(second)) == ["offline", "online"]
    assert client.resolve_mode() == "online"
    assert prefs.get_owner_preferences("tenant:7")["aiMode"] == "offline"
    assert prefs.get_owner_preferences("tenant:8")["aiMode"] == "online"


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True])
async def test_compat_preparation_is_nonblocking_and_returns_scoped_body(monkeypatch, streaming):
    import threading
    from contextvars import ContextVar

    from starlette.requests import Request

    from app.application import planner_compat_service as compat
    from app.fastapi_routes.xcagi_compat_chat_models import XcagiCompatChatBody

    marker = ContextVar("conversation-mode-preparation", default="outside")
    marker_token = marker.set("request-context")
    loop = asyncio.get_running_loop()
    loop_thread = threading.get_ident()
    entered, release = asyncio.Event(), threading.Event()
    request = Request({"type": "http", "headers": []})
    body = XcagiCompatChatBody(message="ordinary question", mode="basic")
    context = {"turn_id": "original-turn", "conversation_id": "original-conversation"}

    def prepare(actual_request, actual_body):
        assert threading.get_ident() != loop_thread
        assert marker.get() == "request-context"
        assert actual_request is request and actual_body is body
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(5), "event loop did not release the preparation worker"
        return body.model_copy(update={"mode": "offline", "context": context})

    def assert_prepared(actual_body):
        assert actual_body.context is context
        assert actual_body.mode == "offline"
        assert client.resolve_mode() == "offline"
        assert marker.get() == "request-context"

    async def execute(actual_request, actual_body):
        assert actual_request is request
        assert_prepared(actual_body)
        return {"success": False, "data": {"mode": "offline", "model_called": False}}

    async def stream(_self, actual_request, actual_body, **_kwargs):
        yield compat._sse_event(
            {"type": "done", "result": await execute(actual_request, actual_body)}
        )

    monkeypatch.setattr(compat, "_prepare_compat_chat_body", prepare)
    monkeypatch.setattr(compat, "_execute_compat_chat_impl", execute)
    monkeypatch.setattr(compat.CompatStream, "run", stream)
    monkeypatch.setattr(compat, "assert_p2_elevated_claim_or_raise", lambda _request: None)
    monkeypatch.setattr(compat, "request_route_metadata", lambda _request: {})
    monkeypatch.setattr(compat, "_persist_compat_chat_turn", Mock())
    monkeypatch.setattr(compat, "_settle_dialogue_turn", Mock())
    factory = Mock(side_effect=AssertionError("offline must not create a remote client"))
    monkeypatch.setattr(compat, "create_modstore_openai_client_from_request", factory)

    async def run():
        if streaming:
            return [chunk async for chunk in compat.compat_chat_stream_async(request, body)]
        return await compat.execute_compat_chat(request, body)

    task = asyncio.create_task(run())
    try:
        await asyncio.wait_for(entered.wait(), timeout=5)
        for _ in range(5):
            await asyncio.sleep(0)
            assert not task.done()
        assert body.mode == "basic" and body.context is None
    finally:
        release.set()
        result = await asyncio.wait_for(task, timeout=5)
        marker.reset(marker_token)
    assert result
    factory.assert_not_called()
    assert marker.get() == "outside"


@pytest.mark.parametrize(
    ("current", "legacy", "expected"),
    [
        ("online", "local", "online"),
        ("offline", "cloud", "offline"),
        ("", "local", "offline"),
        ("", "cloud", "online"),
        ("", "", "online"),
    ],
)
def test_current_preference_wins_and_legacy_is_read_without_rewriting(
    monkeypatch, preference_actor, current, legacy, expected
):
    from app.application import tenant_workspace_prefs as prefs
    from app.application.planner_compat.offline import resolve_chat_mode

    monkeypatch.setattr(client, "_mode", "online")
    if current:
        prefs.set_owner_preference("tenant:7", "aiMode", current)
    if legacy:
        prefs.set_owner_preference("tenant:7", "aiModel", legacy)
    before = prefs.get_owner_preferences("tenant:7")
    assert resolve_chat_mode("basic", preference_actor.context) == expected
    assert prefs.get_owner_preferences("tenant:7") == before


@pytest.mark.asyncio
async def test_batch_children_resolve_saved_offline_mode_at_the_same_entry(
    monkeypatch, preference_actor
):
    from app.application import planner_compat_service as compat
    from app.application.tenant_workspace_prefs import set_owner_preference
    from app.fastapi_routes.xcagi_compat_chat_models import XcagiCompatChatBatchBody

    set_owner_preference("tenant:7", "aiMode", "offline")
    received = []

    async def execute(actual_request, body):
        assert actual_request is preference_actor.request
        assert body.mode == client.resolve_mode() == "offline"
        assert body.context["user_id"] == str(preference_actor.user_id)
        received.append(body)
        return {
            "success": False,
            "response": "offline",
            "data": {"mode": "offline", "model_called": False},
        }

    monkeypatch.setattr(compat, "_execute_compat_chat_impl", execute)
    monkeypatch.setattr(compat, "assert_p2_elevated_claim_or_raise", lambda _request: None)
    monkeypatch.setattr(compat, "request_route_metadata", lambda _request: {})
    monkeypatch.setattr(compat, "_persist_compat_chat_turn", Mock())
    monkeypatch.setattr(compat, "_settle_dialogue_turn", Mock())
    factory = Mock(side_effect=AssertionError("offline must not create a remote client"))
    monkeypatch.setattr(compat, "create_modstore_openai_client_from_request", factory)
    body = XcagiCompatChatBatchBody(
        messages=["first", "second"],
        mode="basic",
        user_id="tenant:999",
        context={"conversation_id": "batch-prefs"},
    )
    result = await compat.execute_compat_chat_batch(preference_actor.request, body)
    assert len(received) == result["processed_count"] == 2
    assert {item.message for item in received} == {"first", "second"}
    assert len({item.context["turn_id"] for item in received}) == 2
    assert all(item["data"]["model_called"] is False for item in result["results"])
    factory.assert_not_called()

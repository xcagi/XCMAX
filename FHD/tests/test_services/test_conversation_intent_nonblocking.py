"""Concurrent conversation contracts on the active chat/runtime boundary.

The retired intent engines had two lanes. Both old flag values must now keep
the same request isolation and responsiveness through the unified chat entry.
"""

from __future__ import annotations

import asyncio
import threading
from contextvars import ContextVar
from types import SimpleNamespace

import pytest
from starlette.requests import Request


@pytest.mark.parametrize("neuro_enabled", [False, True])
@pytest.mark.parametrize("runtime_fails", [False, True], ids=["reply", "error"])
def test_concurrent_chat_keeps_loop_responsive_and_request_scopes_isolated(
    monkeypatch, tmp_path, neuro_enabled, runtime_fails
):
    from app.application import ai_chat_app_service
    from app.application.agent_runtime import chat, gateway
    from app.application.ai_chat import dialogue_memory
    from app.application.ai_feature_isolation import current_ai_feature_channel
    from app.domain.context.current_request import (
        get_current_request,
        reset_current_request,
        set_current_request,
    )
    from app.domain.shared_services.conversation.manager import AIConversationService
    from app.infrastructure.llm import client as routing
    from app.infrastructure.llm import model_admission
    from app.infrastructure.tenant_scope import current_tenant_id, tenant_scope

    # Keep the real async entry, application identity/scopes, runtime admission
    # and gateway call. Only external execution and unrelated storage are probes.
    service = ai_chat_app_service.AIChatApplicationService()
    monkeypatch.setattr("app.application.get_ai_chat_app_service", lambda: service)
    monkeypatch.setattr(dialogue_memory, "prepare_chat_turn", lambda *args: None)
    monkeypatch.setattr(dialogue_memory, "settle_chat_turn", lambda *args: None)
    monkeypatch.setattr(service, "_persist_chat_turn", lambda *args: {"status": "saved"})
    monkeypatch.setattr(service, "_persist_recallable_chat_turn", lambda **kwargs: None)
    for name in ("_inject_excel_vector_context", "_inject_wechat_contact_context"):
        monkeypatch.setattr(service, name, lambda **kwargs: kwargs["context"])
    monkeypatch.setattr(
        "app.application.agent_orchestrator.business_harness."
        "attach_visible_business_result_to_chat_payload",
        lambda payload: payload,
    )
    for name in ("neuro_notify_chat_received", "neuro_notify_chat_completed"):
        monkeypatch.setattr(f"app.neuro_bus.application_neuro_bridge.{name}", lambda *args: None)
    monkeypatch.setattr(chat, "_chat_file_lock_path", lambda owner: tmp_path / f"{owner}.lock")
    monkeypatch.setenv("XCAGI_NEURO_INTENT", "1" if neuro_enabled else "0")
    monkeypatch.setenv("XCAGI_SKIP_INTENT_LLM", "0")
    host = AIConversationService.__new__(AIConversationService)
    request_id = ContextVar("conversation_probe_request_id", default="unset")
    release = threading.Event()
    observed = {}
    loop_ticks = 0
    outer_tenant = current_tenant_id()
    outer_request = get_current_request()
    outer_client = routing.has_request_llm_client()

    async def run():
        loop = asyncio.get_running_loop()
        loop_thread = threading.get_ident()
        entered = {label: asyncio.Event() for label in ("first", "second")}

        def execute(**kwargs):
            label = kwargs["task"]
            ctx = kwargs["runtime_context"]
            assert threading.get_ident() != loop_thread, "runtime blocked the event loop"
            assert request_id.get() == label, "worker lost the caller's ContextVars"

            def snapshot():
                return (
                    request_id.get(),
                    current_tenant_id(),
                    get_current_request(),
                    routing.get_llm_client(),
                    routing.resolve_chat_model(),
                    current_ai_feature_channel(),
                    model_admission._provider_identity(None),
                )

            before = snapshot()
            observed[label] = (dict(ctx), before, loop_ticks)
            loop.call_soon_threadsafe(entered[label].set)
            assert release.wait(5), "heartbeat did not run while both requests were active"
            assert snapshot() == before, "another request replaced the worker's scope"
            assert loop_ticks - observed[label][2] >= 12
            # Worker-local writes must not leak back into the async caller.
            request_id.set("worker-local")
            if runtime_fails:
                raise ValueError(f"probe-failure-{label}")
            return {
                "ok": True,
                "execution_state": "completed",
                "run_id": f"run-{label}",
                "output": f"reply-{before[0]}",
            }

        monkeypatch.setattr(gateway, "run_runtime_task", execute)

        async def call(label, owner, tenant, source):
            client = SimpleNamespace(auth_token=f"synthetic-{label}")
            request = Request({"type": "http", "headers": []})
            request.state.user_id = owner
            context = {
                "local_user_id": owner,
                "tenant_id": tenant,
                "conversation_id": f"conversation-{label}",
                "turn_id": f"turn-{label}",
            }
            original_context = dict(context)
            token = request_id.set(label)
            request_token = set_current_request(request)
            try:
                with (
                    tenant_scope(tenant),
                    routing.request_llm_mode("online"),
                    routing.llm_client_scope(client, f"{label}/model"),
                ):
                    before_channel = current_ai_feature_channel()
                    before_quota = model_admission._provider_identity(None)
                    response = await host.chat("same-body-user", label, context, source)
                    assert request_id.get() == label
                    assert current_tenant_id() == tenant
                    assert get_current_request() is request
                    assert routing.get_llm_client() is client
                    assert routing.resolve_chat_model() == f"{label}/model"
                    assert current_ai_feature_channel() == before_channel
                    assert model_admission._provider_identity(None) == before_quota
                    assert context == original_context
                    expected_channel = "business_docking" if source == "elt" else "smart_chat"
                    assert observed[label][1] == (
                        label,
                        tenant,
                        request,
                        client,
                        f"{label}/model",
                        expected_channel,
                        f"tenant:{tenant}:actor:{owner}",
                    )
                    actual = observed[label][0]
                    assert all(actual[key] == value for key, value in original_context.items())
                    if runtime_fails:
                        assert response["action"] == "error"
                        assert f"probe-failure-{label}" in response["text"]
                    else:
                        assert response["success"] is True
                        assert response["text"] == f"reply-{label}"
                        assert response["run_id"] == f"run-{label}"
                    assert str(owner) not in chat._ACTIVE_SLOTS
            finally:
                reset_current_request(request_token)
                request_id.reset(token)

        async def heartbeat():
            nonlocal loop_ticks
            await asyncio.wait_for(
                asyncio.gather(*(event.wait() for event in entered.values())), timeout=5
            )
            # Count scheduling opportunities only after *both* workers entered.
            # There is no wall-clock performance threshold or guessed sleep.
            for _ in range(12):
                loop_ticks += 1
                await asyncio.sleep(0)
            release.set()

        tasks = [
            asyncio.create_task(call("first", 711, 811, "chat")),
            asyncio.create_task(call("second", 712, 812, "elt")),
            asyncio.create_task(heartbeat()),
        ]
        try:
            await asyncio.wait_for(asyncio.gather(*tasks), timeout=10)
        finally:
            release.set()
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    asyncio.run(run())
    assert set(observed) == {"first", "second"}
    assert loop_ticks == 12
    assert request_id.get() == "unset"
    assert current_tenant_id() == outer_tenant
    assert get_current_request() is outer_request
    assert routing.has_request_llm_client() is outer_client

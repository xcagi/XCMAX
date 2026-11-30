"""Behavior at the injectable history, session and task-ledger boundaries."""

import json
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from starlette.responses import JSONResponse

from app.application.agent_orchestrator.run_models import AgentRun, AgentStep
from app.application.agent_orchestrator.run_repository import InMemoryAgentRunRepository
from app.application.agent_orchestrator.run_usage import RunUsageLedger
from app.application.agent_orchestrator.runtime_dependencies import RuntimeDependencies
from app.application.agent_orchestrator.step_execution import StepExecution
from app.application.agent_orchestrator.tool_spec import ToolActionSpecV2, ToolValidationResult
from app.application.ai_chat.context_enrichment import (
    inject_excel_vector_context,
    inject_wechat_contact_context,
)
from app.application.ai_chat.conversation_history import ConversationStore, persist_chat_turn
from app.application.workflow.workflow_types import NodeExecutionResult, PlanGraph, WorkflowNode


def test_history_uses_trusted_owner_and_stable_per_role_idempotency():
    store = Mock(spec=ConversationStore)
    context = {"session_id": "session-1", "turn_id": "turn-1", "local_user_id": 42}
    response = {"success": True, "response": "查询完成", "run_id": "run-1"}

    for _ in range(2):
        persist_chat_turn("web_normal_untrusted", "查询产品", context, response, store=store)

    calls = [
        {**call.kwargs, **message}
        for call in store.save_turn.call_args_list
        for message in call.kwargs["messages"]
    ]
    assert [call["role"] for call in calls] == [
        "user",
        "assistant",
        "user",
        "assistant",
    ]
    assert {call["user_id"] for call in calls} == {"42"}
    assert calls[0]["idempotency_key"] == calls[2]["idempotency_key"]
    assert calls[1]["idempotency_key"] == calls[3]["idempotency_key"]
    assert calls[0]["idempotency_key"] != calls[1]["idempotency_key"]
    assert json.loads(calls[1]["metadata"])["summary"]["run_id"] == "run-1"


def test_retrieval_ports_enrich_a_copy_and_clear_stale_contact_context():
    context = {"excel_index_id": " index-1 ", "wechat_contact_context": {"name": "old"}}
    search = SimpleNamespace(query=Mock(return_value={"success": True, "hits": [{"row": 4}]}))

    enriched = inject_excel_vector_context("单价", context, search_service=search)
    assert enriched["excel_vector_context"]["hits"] == [{"row": 4}]
    assert "excel_vector_context" not in context
    search.query.assert_called_once_with(index_id="index-1", query_text="单价", top_k=5)
    cleared = inject_wechat_contact_context("新消息", enriched, resolver=lambda *_: None)
    assert cleared["wechat_contact_context"] is None
    assert enriched["wechat_contact_context"] == {"name": "old"}


@pytest.mark.parametrize("missing_spec", [False, True])
def test_injected_validation_rejects_before_dispatch_or_billing(missing_spec):
    repository = InMemoryAgentRunRepository()
    executor = Mock()
    dependencies = RuntimeDependencies(
        action_spec=lambda tool, action: (
            None if missing_spec else ToolActionSpecV2(tool_id=tool, action=action)
        ),
        validate=lambda tool, action, params: ToolValidationResult(
            ok=False,
            tool_id=tool,
            action=action,
            error_code="invalid_input",
            message="blocked",
        ),
        refresh_budget=lambda run: None,
    )
    usage = Mock(spec=RunUsageLedger)
    execute = StepExecution(
        repository,
        executor,
        usage,
        dependencies,
        attach_artifacts=lambda *args, **kwargs: None,
        observe=lambda *args, **kwargs: {},
    )
    step = AgentStep(node_id="read", tool_id="products", action="query")
    run = AgentRun(user_id="owner", message="query", steps=[step])
    repository.save(run)

    execute.execute_step(run, step, runtime_context={}, node_outputs={})

    executor.execute.assert_not_called()
    executor.execute_with_deadline.assert_not_called()
    assert run.tool_calls[0].permission == ""
    assert "authorization_permission" not in run.tool_calls[0].metadata
    usage.record_tool_usage_entry.assert_not_called()
    assert step.status == "failed" and step.output["error_code"] == "invalid_input"


@pytest.mark.parametrize("state", ["selected", "completed", "failed", "invalid"])
def test_history_saves_only_public_route_receipt_for_the_authenticated_owner(state):
    store = Mock(spec=ConversationStore)
    public = {
        "provider": "xiaomi",
        "model": "flash",
        "route_source": "platform_default",
        "key_source": "platform",
        "config_revision": "r1",
    }
    persist_chat_turn(
        "forged-owner",
        "hello",
        {
            "session_id": "owned-session",
            "turn_id": "turn-1",
            "local_user_id": 42,
        },
        {
            "success": state == "completed",
            "response": "reply",
            "route_metadata": {
                **public,
                "route_state": state,
                "route_token": "private-token",
                "api_key": "private-key",
                "api_key_masked": "private-mask",
                "base_url": "https://private.invalid",
            },
        },
        store=store,
    )
    calls = [
        {**call.kwargs, **message}
        for call in store.save_turn.call_args_list
        for message in call.kwargs["messages"]
    ]
    assert {call["user_id"] for call in calls} == {"42"}
    assert "route_metadata" not in json.loads(calls[0]["metadata"])
    saved = json.loads(calls[1]["metadata"])["route_metadata"]
    assert saved == {**public, **({"route_state": state} if state != "invalid" else {})}
    assert "private-" not in calls[1]["metadata"] and "private.invalid" not in calls[1]["metadata"]


def test_history_route_receipt_does_not_authorize_a_foreign_session_owner():
    store = Mock(spec=ConversationStore)
    persist_chat_turn(
        "42",
        "hello",
        {"session_id": "foreign-session", "local_user_id": 42, "actor_id": 43},
        {
            "success": True,
            "response": "reply",
            "route_metadata": {
                "provider": "xiaomi",
                "model": "flash",
                "route_state": "completed",
            },
        },
        store=store,
    )
    store.save_turn.assert_not_called()


@pytest.mark.parametrize(
    "detail,message",
    [
        ("safe failure", "safe failure"),
        ({"message": "safe failure"}, "safe failure"),
        (["private-mask"], "对话执行失败"),
    ],
)
@pytest.mark.asyncio
async def test_sync_error_receipt_preserves_status_and_safe_history_for_any_detail(
    monkeypatch, detail, message
):
    from unittest.mock import AsyncMock

    from fastapi import HTTPException

    from app.application import planner_compat_service as compat

    body = SimpleNamespace(message="触发错误回执测试", context={}, mode="online")
    route = {"provider": "xiaomi", "model": "flash", "route_state": "failed"}
    monkeypatch.setattr(compat, "_prepare_compat_chat_body", lambda request, value: body)
    monkeypatch.setattr(
        compat,
        "_execute_compat_chat_impl",
        AsyncMock(side_effect=HTTPException(status_code=401, detail=detail)),
    )
    monkeypatch.setattr(compat, "request_route_metadata", lambda request: route)
    persist = Mock()
    monkeypatch.setattr(compat, "_persist_compat_chat_turn", persist)
    with pytest.raises(HTTPException) as failure:
        await compat.execute_compat_chat(SimpleNamespace(), body)
    assert failure.value.status_code == 401
    assert failure.value.detail == {"message": message, "route_metadata": route}
    assert persist.call_args.args == (
        body,
        {
            "success": False,
            "response": message,
            "route_metadata": route,
            "turn_id": None,
        },
    )


def test_history_persists_visible_business_result_on_assistant_ui() -> None:
    store = Mock(spec=ConversationStore)
    persist_chat_turn(
        "web_normal_untrusted",
        "新增客户",
        {"session_id": "session-1", "turn_id": "turn-1", "local_user_id": 42},
        {
            "success": True,
            "response": "客户创建成功",
            "run_id": "run-1",
            "businessResult": {
                "status": "completed",
                "summary": "客户创建成功",
                "facts": {"customer_id": 23},
            },
        },
        store=store,
    )
    metadata = json.loads(store.save_turn.call_args.kwargs["messages"][1]["metadata"])
    assert metadata["ui"]["businessResult"]["facts"]["customer_id"] == 23


def test_history_does_not_persist_casual_completed_business_result() -> None:
    store = Mock(spec=ConversationStore)
    persist_chat_turn(
        "web_normal_untrusted",
        "你好",
        {"session_id": "session-1", "turn_id": "turn-1", "local_user_id": 42},
        {
            "success": True,
            "response": "你好，需要我做什么？",
            "run_id": "run-casual",
            "business_result": {
                "status": "completed",
                "summary": "你好，需要我做什么？",
                "facts": {},
            },
        },
        store=store,
    )
    metadata = json.loads(store.save_turn.call_args.kwargs["messages"][1]["metadata"])
    assert "businessResult" not in metadata["ui"]


def test_history_persists_summary_only_tool_business_result() -> None:
    store = Mock(spec=ConversationStore)
    persist_chat_turn(
        "web_normal_untrusted",
        "删除该客户",
        {"session_id": "session-1", "turn_id": "turn-1", "local_user_id": 42},
        {
            "success": True,
            "response": "已删除",
            "run_id": "run-delete",
            "business_result": {
                "status": "completed",
                "summary": "已删除",
                "facts": {},
                "evidence": {"completed_tool_count": 1},
            },
        },
        store=store,
    )
    metadata = json.loads(store.save_turn.call_args.kwargs["messages"][1]["metadata"])
    assert metadata["ui"]["businessResult"]["summary"] == "已删除"

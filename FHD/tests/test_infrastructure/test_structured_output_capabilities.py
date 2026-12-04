"""Native formats stay bound to the selected account's declared capabilities."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.application.agent_orchestrator.context_window_manager import ContextWindowExceeded
from app.infrastructure.llm import invoke, structured_output
from app.infrastructure.llm.model_context_windows import ModelLimits, resolve_model_limits

SCHEMA = {
    "type": "object",
    "properties": {"accepted": {"type": "boolean"}},
    "required": ["accepted"],
    "additionalProperties": False,
}


@pytest.fixture
def bound_provider(monkeypatch):
    monkeypatch.setattr(
        "app.infrastructure.llm.instrumented_provider.wrap_provider", lambda value, **_: value
    )
    monkeypatch.setattr("app.infrastructure.llm.model_admission.rate_limit_provider", lambda p: p)
    return SimpleNamespace(
        provider_id="fixture",
        model_name="same-alias",
        model_info={"same-alias": {"context_window": 16000, "structured_output": "json_schema"}},
        chat_completion=AsyncMock(
            return_value={
                "choices": [{"message": {"content": '{"accepted":true}'}, "finish_reason": "stop"}]
            }
        ),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["json_schema", "json_object", None, "unknown", []])
async def test_format_uses_only_current_provider_metadata(bound_provider, mode):
    bound_provider.model_info["same-alias"]["structured_output"] = mode
    result = await structured_output.complete_structured([], schema=SCHEMA, provider=bound_provider)
    assert result.data == {"accepted": True}
    call = bound_provider.chat_completion.await_args
    if isinstance(mode, str) and mode in {"json_schema", "json_object"}:
        assert call.kwargs["response_format"]["type"] == mode
    else:
        assert "response_format" not in call.kwargs
    assert "JSON Schema" in call.args[0][0]["content"]
    if mode == "json_schema":
        assert call.kwargs["response_format"]["json_schema"]["schema"] == SCHEMA
    assert "output_schema" not in call.kwargs


@pytest.mark.asyncio
async def test_alias_capabilities_do_not_cross_accounts(bound_provider):
    first = await resolve_model_limits(bound_provider)
    bound_provider.model_info = {"same-alias": {"context_window": 8000}}
    second = await resolve_model_limits(bound_provider)
    assert first.structured_output == "json_schema"
    assert second.structured_output is None and second.context_window == 8000


@pytest.mark.asyncio
async def test_excessive_schema_or_input_is_rejected_before_provider_io(bound_provider):
    bound_provider.model_info["same-alias"]["context_window"] = 256
    with pytest.raises(ContextWindowExceeded):
        await structured_output.complete_structured(
            [{"role": "user", "content": "1234567890" * 1000}],
            schema=SCHEMA,
            provider=bound_provider,
        )
    bound_provider.chat_completion.assert_not_awaited()


@pytest.mark.asyncio
async def test_prepared_route_and_authority_guard_are_preserved(bound_provider, monkeypatch):
    route = object()
    calls = []
    limits = ModelLimits(
        model="same-alias",
        context_window=16000,
        structured_output="json_object",
        request_options={
            "_prepared_chat_route": route,
            "model": "vendor/same-alias",
            "allow_failover": False,
        },
        request_guard=lambda: calls.append("checked"),
    )
    monkeypatch.setattr(
        "app.infrastructure.llm.model_context_windows.resolve_model_limits",
        AsyncMock(return_value=limits),
    )
    await invoke.chat_completion_openai_format([], provider=bound_provider, output_schema=SCHEMA)
    assert calls == ["checked"]
    assert bound_provider.chat_completion.await_args.kwargs["_prepared_chat_route"] is route
    assert bound_provider.chat_completion.await_args.kwargs["allow_failover"] is False


@pytest.mark.parametrize(
    "raw",
    [
        '{"accepted":false,"accepted":true}',
        '```json\n{"nested":{"accepted":false,"accepted":true}}\n```',
        '{"accepted":true,"confidence":NaN}',
        '说明 {"accepted":true,"confidence":Infinity}',
        '{"accepted":true,"confidence":1e999}',
    ],
)
def test_ambiguous_or_non_finite_json_is_never_accepted(raw):
    assert structured_output.extract_json(raw) is None


@pytest.mark.asyncio
async def test_duplicate_judgment_requires_a_new_valid_response(bound_provider):
    response = lambda text: {"choices": [{"message": {"content": text}, "finish_reason": "stop"}]}
    bound_provider.chat_completion.side_effect = [
        response('{"accepted":false,"accepted":true}'),
        response('{"accepted":false}'),
    ]
    result = await structured_output.complete_structured([], schema=SCHEMA, provider=bound_provider)
    assert result.data == {"accepted": False}
    assert result.attempts == 2 and result.repaired

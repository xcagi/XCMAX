"""Provider normalization never promotes incomplete replies to complete output."""

from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from app.infrastructure.llm.response_completion import completion_is_incomplete, load_model_json
from tests.test_application.test_xiaox_model_gateway import gateway as gateway
from tests.test_application.test_xiaox_model_gateway import post


@pytest.mark.parametrize("shape", ["market", "openai"])
@pytest.mark.parametrize("finish_reason", [None, "length", "end_turn"])
def test_market_normalization_never_invents_successful_finish(monkeypatch, shape, finish_reason):
    from app.infrastructure.llm.modstore_response_normalize import normalize_market_chat_response

    text = '{"mode":"reply","reply":"你好"}'
    raw = {"content": text} if shape == "market" else {"choices": [{"message": {"content": text}}]}
    if finish_reason is not None:
        (raw if shape == "market" else raw["choices"][0])["finish_reason"] = finish_reason
    response = normalize_market_chat_response(raw, "fixture", "test")
    assert response["choices"][0]["finish_reason"] == finish_reason
    assert completion_is_incomplete(response) is (finish_reason != "end_turn")


@pytest.mark.asyncio
@pytest.mark.parametrize("finish_reason", [None, "end_turn", "max_tokens"])
async def test_minimax_adapter_preserves_unknown_finish(monkeypatch, finish_reason):
    from app.domain.shared_services.conversation.llm_adapter import OpenAICompatibleAdapter
    from app.infrastructure.llm.response_completion import completion_is_incomplete

    adapter = OpenAICompatibleAdapter(provider="minimax", api_key="sk-cp-synthetic")
    data = {"content": [{"type": "text", "text": "你好"}]}
    if finish_reason is not None:
        data["stop_reason"] = finish_reason
    response = Mock(json=Mock(return_value=data))
    client = AsyncMock()
    client.post.return_value = response
    monkeypatch.setattr(adapter, "_get_client", AsyncMock(return_value=client))
    result = await adapter.chat_completion([{"role": "user", "content": "你好"}])
    assert result["choices"][0]["finish_reason"] == finish_reason
    assert completion_is_incomplete(result) is (finish_reason != "end_turn")


def test_model_json_repairs_json_syntax_without_a_second_model_call():
    parsed = load_model_json('{"mode":"workflow","nodes":[{"node_id":"n1",}]}')
    assert parsed["nodes"][0]["node_id"] == "n1"


@pytest.mark.parametrize("extra", ['"model":"wrong",', '"extra":NaN,', '"extra":1e999,'])
@pytest.mark.parametrize("stream", [False, True])
def test_native_gateway_rejects_ambiguous_json_before_settlement(gateway, extra, stream):
    import json

    client, store, calls, response, app = gateway
    raw = "{" + extra + json.dumps(response)[1:]
    if stream:
        raw = 'data: {"type":"response.completed","response":' + raw + "}\n\n"

    def malformed(request):
        calls.append(request)
        return httpx.Response(200, content=raw, headers={"content-type": "text/event-stream"})

    app.state.xiaox_http_client_factory = lambda **kwargs: httpx.AsyncClient(
        transport=httpx.MockTransport(malformed), **kwargs
    )
    received = post(client, stream=stream)
    assert received.status_code == (200 if stream else 502)
    if stream:
        assert '"type": "response.completed"' not in received.text
    assert not store.run.llm_calls
    row = next(iter(store.binding.metadata["model_requests"].values()))
    assert row["state"] == "unknown"
    assert post(client).status_code == 409 and len(calls) == 1


@pytest.mark.parametrize("fault", ["duplicate", "conflict", "gap", "missing", "wrong_response"])
@pytest.mark.parametrize("first_sequence", [0, 37])
def test_native_stream_sequence_cannot_duplicate_or_replace_original(
    gateway, fault, first_sequence
):
    import json

    client, store, calls, response, app = gateway
    created = {"type": "response.created", "sequence_number": first_sequence, "response": response}
    delta = {
        "type": "response.output_text.delta",
        "sequence_number": first_sequence + 1,
        "delta": "original",
    }
    terminal = {
        "type": "response.completed",
        "sequence_number": first_sequence + 2,
        "response": response,
    }
    events = [created, delta, terminal]
    if fault == "duplicate":
        events.insert(2, delta)
    elif fault == "conflict":
        events.insert(2, {**delta, "delta": "changed"})
    elif fault == "gap":
        events[1] = {**delta, "sequence_number": first_sequence + 3}
    elif fault == "missing":
        events[1] = {key: value for key, value in delta.items() if key != "sequence_number"}
    else:
        events[2] = {**terminal, "response": {**response, "id": "another-request"}}

    def stream(request):
        calls.append(request)
        return httpx.Response(
            200,
            content="".join(f"data: {json.dumps(event)}\n\n" for event in events),
            headers={"content-type": "text/event-stream"},
        )

    app.state.xiaox_http_client_factory = lambda **kwargs: httpx.AsyncClient(
        transport=httpx.MockTransport(stream), **kwargs
    )
    received = post(client, stream=True)
    row = next(iter(store.binding.metadata["model_requests"].values()))
    if fault == "duplicate":
        assert received.text.count('"delta": "original"') == 1
        assert row["state"] == "completed" and len(store.run.llm_calls) == 1
    else:
        assert row["state"] == "unknown" and not store.run.llm_calls
        assert '"type": "response.completed"' not in received.text
        assert post(client).status_code == 409
    assert len(calls) == 1


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("reason", ["refused", "truncated", "rate_limited"])
def test_native_terminal_reason_preserves_known_usage_and_original_status(gateway, stream, reason):
    client, store, calls, response, _ = gateway
    if reason == "refused":
        response["output"] = [
            {"type": "message", "content": [{"type": "refusal", "refusal": "refused"}]}
        ]
    elif reason == "truncated":
        response.update(status="incomplete", incomplete_details={"reason": "max_output_tokens"})
    else:
        response.update(status="failed", error={"code": "rate_limit_exceeded"})
    # The existing fixture always emits response.completed; use matching raw SSE.
    if stream:
        import json

        app = gateway[-1]

        def terminal(request):
            calls.append(request)
            data = {"type": "response." + response["status"], "response": response}
            return httpx.Response(
                200,
                content="data: " + json.dumps(data) + "\n\n",
                headers={"content-type": "text/event-stream"},
            )

        app.state.xiaox_http_client_factory = lambda **kwargs: httpx.AsyncClient(
            transport=httpx.MockTransport(terminal), **kwargs
        )
    assert post(client, stream=stream).status_code == 200
    row = next(iter(store.binding.metadata["model_requests"].values()))
    assert row["termination_reason"] == row["diagnostic"]["termination_reason"] == reason
    assert row["diagnostic"]["outcome"] == "settled" and row["diagnostic"]["retryable"] is False
    assert row["state"] == ("completed" if reason == "refused" else "failed")
    assert len(calls) == len(store.run.llm_calls) == 1


@pytest.mark.parametrize(
    "response,expected",
    [
        ({"status": "completed", "output": []}, "completed"),
        (
            {"status": "incomplete", "incomplete_details": {"reason": "max_output_tokens"}},
            "truncated",
        ),
        ({"status": "incomplete", "incomplete_details": {"reason": "content_filter"}}, "refused"),
        ({"status": "failed", "error": {"code": "rate_limit_exceeded"}}, "rate_limited"),
        ({"status": "failed"}, "failed"),
        ({"status": "in_progress"}, "unknown"),
        ({"choices": [{"finish_reason": "length"}]}, "truncated"),
        ({"choices": [{"finish_reason": "end_turn"}]}, "completed"),
        ({"choices": [{"finish_reason": "content_filter"}]}, "refused"),
        (
            {"choices": [{"finish_reason": "tool_calls", "message": {"tool_calls": [{}]}}]},
            "tool_calls",
        ),
        ({"choices": [{"finish_reason": "stop", "message": {"refusal": "refused"}}]}, "refused"),
        ({"choices": [{"finish_reason": None}]}, "unknown"),
    ],
)
def test_provider_termination_is_classified_without_granting_replay(response, expected):
    from app.infrastructure.llm.response_completion import termination_reason

    assert termination_reason(response) == expected


@pytest.mark.parametrize(
    "fault",
    [
        None,
        "missing_final",
        "argument_conflict",
        "id_conflict",
        "duplicate_key",
        "nonfinite",
        "duplicate_done",
        "missing_delta",
    ],
)
def test_stream_tools_require_the_original_complete_terminal_snapshot(gateway, fault):
    import copy
    import json

    client, store, calls, response, app = gateway
    arguments = '{"tool_id":"rows","action":"read","params":{"x":1}}'
    if fault == "duplicate_key":
        arguments = '{"x":0,"x":1}'
    elif fault == "nonfinite":
        arguments = '{"x":NaN}'
    item = {
        "type": "function_call",
        "id": "fc-original",
        "call_id": "call-original",
        "name": "mcp__xcmax__execute_action",
        "arguments": arguments,
    }
    response["output"] = [copy.deepcopy(item)]
    events = [
        {
            "type": "response.created",
            "response": {**response, "status": "in_progress", "output": []},
        },
        {
            "type": "response.output_item.added",
            "output_index": 0,
            "item": {**item, "arguments": ""},
        },
        {
            "type": "response.function_call_arguments.delta",
            "output_index": 0,
            "item_id": item["id"],
            "delta": arguments[:10],
        },
        {
            "type": "response.function_call_arguments.delta",
            "output_index": 0,
            "item_id": item["id"],
            "delta": arguments[10:],
        },
        {
            "type": "response.function_call_arguments.done",
            "output_index": 0,
            "item_id": item["id"],
            "arguments": arguments,
        },
        {"type": "response.output_item.done", "output_index": 0, "item": item},
        {"type": "response.completed", "response": response},
    ]
    if fault == "missing_final":
        response["output"] = []
    elif fault == "argument_conflict":
        response["output"][0]["arguments"] = arguments.replace('"x":1', '"x":2')
    elif fault == "id_conflict":
        response["output"][0]["id"] = "different-item"
    elif fault == "duplicate_done":
        events.insert(-1, copy.deepcopy(events[-2]))
    elif fault == "missing_delta":
        events.pop(3)

    def stream(request):
        calls.append(request)
        return httpx.Response(
            200,
            content="".join(
                "data: " + json.dumps({**event, "sequence_number": index}) + "\n\n"
                for index, event in enumerate(events)
            ),
            headers={"content-type": "text/event-stream"},
        )

    app.state.xiaox_http_client_factory = lambda **kwargs: httpx.AsyncClient(
        transport=httpx.MockTransport(stream), **kwargs
    )
    received = post(client, stream=True)
    row = next(iter(store.binding.metadata["model_requests"].values()))
    if fault in (None, "duplicate_done"):
        assert received.text.count('"type": "response.output_item.done"') == 1
        assert '"type": "response.completed"' in received.text
        assert row["state"] == "completed" and len(store.run.llm_calls) == 1
    else:
        assert "call-original" not in received.text
        assert row["state"] == "unknown" and not store.run.llm_calls
        assert post(client).status_code == 409
    assert len(calls) == 1


@pytest.mark.parametrize("arguments", ['{"x":0,"x":1}', '{"x":Infinity}', '{"x":1e999}', "[]"])
def test_nonstream_tool_arguments_are_strict_json_objects(gateway, arguments):
    client, store, calls, response, _ = gateway
    response["output"] = [
        {
            "type": "function_call",
            "call_id": "call-original",
            "name": "mcp__xcmax__execute_action",
            "arguments": arguments,
        }
    ]
    assert post(client).status_code == 502
    assert not store.run.llm_calls
    assert next(iter(store.binding.metadata["model_requests"].values()))["state"] == "unknown"
    assert post(client).status_code == 409 and len(calls) == 1

"""Decode provider JSON envelopes and retain explicit completion evidence."""

import json
import re
from typing import Any

# 模型偶尔在 JSON 字符串值里输出裸控制字符（\x00-\x1f），json.loads 会直接拒绝。
_BARE_CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


def strict_json_loads(raw: str | bytes | bytearray) -> Any:
    """Reject ambiguous keys and non-finite numbers at model protocol boundaries."""

    def object_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result = dict(pairs)
        if len(result) != len(pairs):
            raise ValueError("Duplicate JSON object key")
        return result

    parsed = json.loads(raw, object_pairs_hook=object_pairs)
    json.dumps(parsed, allow_nan=False)
    return parsed


def required_model_capabilities(body: Any) -> tuple[str, ...]:
    """Infer protocol requirements from actual input shapes, never message keywords."""
    found: set[str] = set()
    if isinstance(body, dict):
        if body.get("tools"):
            found.add("tools")
        text = body.get("text")
        format_ = text.get("format") if isinstance(text, dict) else None
        if isinstance(format_, dict) and format_.get("type") in ("json_schema", "json_object"):
            found.add("schema")
    pending = [body]
    while pending:
        item = pending.pop()
        if isinstance(item, dict):
            if item.get("type") in ("input_image", "image_url"):
                found.add("vision")
            pending.extend(item.values())
        elif isinstance(item, list):
            pending.extend(item)
    return tuple(sorted(found))


def sanitize_model_json(raw: str) -> str:
    """清洗模型输出中的裸控制字符，保留换行与制表符，避免合法计划被误拒。"""
    return _BARE_CONTROL_CHARS.sub("", raw)


def load_model_json(raw: str) -> Any:
    """严格 JSON 优先；失败时用 json-repair 容忍模型常见截断/尾逗号。"""
    try:
        return json.loads(raw)
    except (json.JSONDecodeError, ValueError):
        try:
            from json_repair import loads as repair_loads
        except ImportError:
            return None
        try:
            return repair_loads(raw)
        except (ValueError, TypeError):
            return None


def model_payload(response_data: dict[str, Any]) -> tuple[Any, str]:
    """返回（解析后的 JSON, 原始正文）；不校验业务结构。"""
    choices = response_data.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        return None, ""
    message = choices[0].get("message")
    if not isinstance(message, dict):
        return None, ""
    raw = str(message.get("content") or "").strip()
    if not raw:
        return None, ""
    raw = raw.removeprefix("```json").removeprefix("```").removesuffix("```").strip()
    return load_model_json(sanitize_model_json(raw)), raw


def normal_finish_reason(value: Any) -> bool:
    return isinstance(value, str) and value.strip().lower() in {"stop", "end_turn", "stop_sequence"}


def termination_reason(response: Any) -> str:
    """Normalize explicit Responses/Chat facts; this never authorizes a retry."""
    if not isinstance(response, dict):
        return "unknown"
    error = response.get("error")
    code = error.get("code") if isinstance(error, dict) else None
    if code in ("rate_limit_exceeded", "rate_limit_error", "too_many_requests"):
        return "rate_limited"
    if code in ("content_filter", "content_policy_violation", "refusal"):
        return "refused"
    choices = response.get("choices")
    first = choices[0] if isinstance(choices, list) and choices else {}
    first = first if isinstance(first, dict) else {}
    message = first.get("message")
    if isinstance(message, dict) and message.get("refusal"):
        return "refused"
    output = response.get("output")
    output = output if isinstance(output, list) else []
    for item in output:
        content = item.get("content") if isinstance(item, dict) else None
        if isinstance(content, list) and any(
            isinstance(part, dict) and part.get("type") == "refusal" for part in content
        ):
            return "refused"
    details = response.get("incomplete_details")
    reason = details.get("reason") if isinstance(details, dict) else first.get("finish_reason")
    if reason in ("length", "max_tokens", "max_output_tokens", "model_length"):
        return "truncated"
    if reason in ("content_filter", "refusal", "safety", "blocked"):
        return "refused"
    if response.get("status") in ("failed", "cancelled") or error:
        return "failed"
    if reason in ("tool_calls", "tool_use", "function_call"):
        return (
            "tool_calls"
            if isinstance(message, dict)
            and (message.get("tool_calls") or message.get("function_call"))
            else "unknown"
        )
    if response.get("status") == "completed" or normal_finish_reason(reason):
        return (
            "tool_calls"
            if any(
                isinstance(item, dict) and item.get("type") == "function_call" for item in output
            )
            else "completed"
        )
    return "unknown"


def provider_supports_streaming(provider: Any) -> bool:
    return callable(getattr(provider, "stream_chat_completion", None)) and bool(
        getattr(provider, "supports_streaming", True)
    )


def completion_is_incomplete(response: Any) -> bool:
    choices = response.get("choices") if isinstance(response, dict) else None
    first = choices[0] if isinstance(choices, list) and choices else None
    if not isinstance(first, dict):
        return False
    reason = first.get("finish_reason")
    # Existing non-streaming completion ports can omit terminal metadata.
    # An explicit abnormal reason always wins over a parseable reply body.
    if "finish_reason" not in first or normal_finish_reason(reason):
        return False
    message = first.get("message")
    return not (reason == "tool_calls" and isinstance(message, dict) and message.get("tool_calls"))

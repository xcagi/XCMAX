"""Bounded payload traversal, trusted actor resolution and response normalization."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

from app.domain.task_lifecycle.results import (
    STATE_DIMENSION_FIELDS,
    STATE_DIMENSION_PROTOCOL,
    execution_result_envelopes,
    execution_result_error,
    execution_result_states,
    execution_result_wait_reason,
)
from app.utils import scalars as _scalars

from .run_models import AgentRun, RunStatus

_MAX_TRACE_STRING_CHARS = 4000
_MAX_TRACE_LIST_ITEMS = 20
_MAX_TRACE_DICT_ITEMS = 40


def _trace_safe_value(value: Any, *, depth: int = 0) -> Any:
    if depth >= 4:
        return str(value)[:_MAX_TRACE_STRING_CHARS]
    if isinstance(value, str):
        if len(value) <= _MAX_TRACE_STRING_CHARS:
            return value
        return value[:_MAX_TRACE_STRING_CHARS] + "...[truncated]"
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    if isinstance(value, (list, tuple)):
        return [_trace_safe_value(item, depth=depth + 1) for item in value[:_MAX_TRACE_LIST_ITEMS]]
    if isinstance(value, dict):
        safe: dict[str, Any] = {}
        for idx, (key, item) in enumerate(value.items()):
            if idx >= _MAX_TRACE_DICT_ITEMS:
                safe["_truncated"] = True
                break
            safe[str(key)] = _trace_safe_value(item, depth=depth + 1)
        return safe
    return str(value)[:_MAX_TRACE_STRING_CHARS]


def _resolved_user_id(*, runtime_context: dict[str, Any] | None, user_id: str | None) -> str:
    context = runtime_context or {}
    candidates = (
        context.get("local_user_id"),
        context.get("actor_id"),
        user_id,
        context.get("user_id"),
        context.get("userId"),
        context.get("uid"),
        context.get("username"),
    )
    for candidate in candidates:
        text = str(candidate or "").strip()
        if text:
            return text
    return "anonymous"


def _payload_data(payload: dict[str, Any]) -> dict[str, Any]:
    data = payload.get("data")
    return data if isinstance(data, dict) else {}


def _payload_status(payload: dict[str, Any]) -> RunStatus:
    envelopes = list(execution_result_envelopes(payload))
    states = set().union(*(execution_result_states(item) for item in envelopes))
    if states & {"unknown", "interrupted", "partial", "partial_success"} or any(
        item.get("requires_reconciliation") or item.get("reconciliation_required")
        for item in envelopes
    ):
        return "blocked"
    wait_reason = execution_result_wait_reason(payload)
    if wait_reason == "paused":
        return "paused"
    if wait_reason:
        return "waiting_user"
    if states & {"cancelled", "canceled"}:
        return "cancelled"
    if states & {"rejected", "expired"}:
        return "rejected"
    if "blocked" in states:
        return "blocked"
    if states & {"failed", "timeout", "timed_out"}:
        return "failed"
    if "queued" in states:
        return "queued"
    if "planning" in states:
        return "planning"
    if "retrying" in states:
        return "retrying"
    if states & {"pending", "accepted", "running", "processing"}:
        return "running"
    return "failed" if execution_result_error(payload) else "completed"


def _payload_error_message(payload: dict[str, Any]) -> str:
    data = _payload_data(payload)
    return str(
        payload.get("message")
        or payload.get("error")
        or data.get("message")
        or data.get("error")
        or "Chat run failed"
    )


def _iter_payload_dicts(payload: dict[str, Any], *, max_depth: int = 3) -> Iterator[dict[str, Any]]:
    stack: list[tuple[dict[str, Any], int]] = [(payload, 0)]
    seen: set[int] = set()
    while stack:
        item, depth = stack.pop(0)
        item_id = id(item)
        if item_id in seen:
            continue
        seen.add(item_id)
        yield item
        if depth >= max_depth:
            continue
        for key in ("data", "payload", "result"):
            nested = item.get(key)
            if isinstance(nested, dict):
                stack.append((nested, depth + 1))


def _attach_run_id(payload: dict[str, Any], run_id: str) -> dict[str, Any]:
    payload["run_id"] = run_id
    payload["agent_run_id"] = run_id
    data = payload.get("data")
    if isinstance(data, dict):
        data["run_id"] = run_id
        data["agent_run_id"] = run_id
    else:
        payload["data"] = {"run_id": run_id, "agent_run_id": run_id}
    return payload


_coerce_trace_int = _scalars.coerce_int

_coerce_trace_float = _scalars.coerce_float


def agent_node_output(run: Any, node_id: str, *, include_run_error: bool = True) -> dict[str, Any]:
    from copy import deepcopy

    from app.application.agent_orchestrator.run_state_dimensions import run_state_dimensions

    final_output = getattr(run, "final_output", None)
    node_outputs = dict((final_output or {}).get("node_outputs") or {})
    output = deepcopy(node_outputs.get(node_id) or {})
    for step in getattr(run, "steps", []) or []:
        if str(getattr(step, "node_id", "")) == node_id:
            from app.application.agent_orchestrator.result_verification import verified_step_output
            from app.application.agent_orchestrator.run_models import AgentStep

            if isinstance(run, AgentRun) and isinstance(step, AgentStep):
                output = verified_step_output(run, step)
            elif not output:
                output = deepcopy(getattr(step, "output", {}) or {})
            break
    if not output:
        output = {
            "success": False,
            "error_code": "execution_receipt_missing",
            "message": "原执行回执缺失，不能根据任务状态推定业务成功",
        }
    for call in reversed(getattr(run, "tool_calls", []) or []):
        if str(getattr(call, "node_id", "")) != node_id:
            continue
        metadata = getattr(call, "metadata", {}) or {}
        verification = metadata.get("verification") or {}
        status = verification.get("status")
        if (
            metadata.get("verification_contract")
            and verification.get("accepted") is False
            and status in {"failed", "inconclusive"}
            and output.get("success") is True
        ):
            # The HTTP projection must not promote a raw tool receipt rejected
            # by its host verifier. The original receipt stays on the run.
            output.update(
                success=False,
                error_code=f"result_verification_{status}",
                message="工具结果尚未通过独立核验，请核对原操作结果，勿重复提交。",
                verification_code=str(verification.get("code") or ""),
                retryable=False,
                reconciliation_required=True,
                outcome="unknown",
            )
        break
    if (
        include_run_error
        and not output.get("success")
        and getattr(run, "error", False)
        and not output.get("message")
    ):
        output["message"] = getattr(run, "error", False)
    run_id = str(getattr(run, "run_id", "") or "")
    if run_id:
        output["run_id"] = run_id
        output["agent_run_id"] = run_id
    output["agent_status"] = str(getattr(run, "status", "") or "")
    output["state_dimensions"] = (
        run_state_dimensions(run)
        if isinstance(run, AgentRun)
        else {
            "state_protocol": STATE_DIMENSION_PROTOCOL,
            **dict.fromkeys(STATE_DIMENSION_FIELDS, "unknown"),
        }
    )
    metadata = getattr(run, "metadata", {})
    metadata = metadata if isinstance(metadata, dict) else {}
    context = metadata.get("task_context") or {}
    runtime = metadata.get("runtime_context") or {}
    output["task_id"] = str(context.get("task_id") or runtime.get("task_id") or run_id)
    output["root_run_id"] = str(context.get("root_run_id") or run_id)
    for key in ("turn_id", "client_request_id"):
        if value := context.get(key) or runtime.get(key):
            output[key] = str(value)
    if isinstance(metadata.get("verification"), dict):
        output["verification"] = deepcopy(metadata["verification"])
    if output["agent_status"] != "completed" or execution_result_error(output):
        output["success"] = False
    return output

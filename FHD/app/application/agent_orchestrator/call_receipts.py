"""Read-only model/tool receipt views over the existing SQL AgentRun evidence.

This is a projection, not another ledger or permission to replay an operation.
Raw tool results, verification contracts and model reservations remain unchanged.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import Any

from app.application.agent_orchestrator.business_action_ledger import canonical_hash
from app.application.agent_orchestrator.result_verification import summarize_verification
from app.application.agent_orchestrator.run_model_support import normalize_call_status
from app.application.agent_orchestrator.run_models import AgentRun, LLMCall, ToolCall
from app.application.agent_orchestrator.task_context import ensure_run_trace
from app.application.agent_orchestrator.task_models import mod_id_of_run, tenant_id_of_run
from app.domain.task_lifecycle.results import (
    execution_result_outcome_unknown,
    execution_result_pending_state,
    execution_result_requires_reconciliation,
    execution_result_wait_reason,
)

PROTOCOL = "xcagi.call-receipt.v1"
_TOKEN_FIELDS = ("prompt_tokens", "completion_tokens", "total_tokens")


def _dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _number(value: Any) -> int | float | None:
    import math

    if type(value) is int:
        return value if value >= 0 else None
    return value if type(value) is float and math.isfinite(value) and value >= 0 else None


def _count(value: Any) -> int | None:
    return value if type(value) is int and value >= 0 else None


def _digest(value: Any) -> str | None:
    try:
        return canonical_hash(value)
    except (TypeError, ValueError, OverflowError, RecursionError):
        # Old SQL snapshots accept non-finite values. Do not invent a digest
        # after coercing their content, or make the original receipt unreadable.
        return None


def _error_code(*values: Any) -> str:
    return next(
        (
            value
            for value in values
            if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", value)
        ),
        "",
    )


def _time(value: Any) -> str | None:
    try:
        if isinstance(value, str) and value:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            return (
                parsed.replace(tzinfo=UTC).isoformat()
                if parsed.tzinfo is None
                else parsed.astimezone(UTC).isoformat()
            )
        if type(value) in (int, float):
            return datetime.fromtimestamp(value, UTC).isoformat()
    except (ValueError, TypeError, OverflowError, OSError):
        pass
    return None


def _base(run: AgentRun, *, kind: str, call_id: str, request_id: str, metadata: dict) -> dict:
    context = _dict(run.metadata.get("runtime_context"))
    trace = ensure_run_trace(run, live=False)
    observation = _dict(metadata.get("observation"))
    return {
        "protocol": PROTOCOL,
        "kind": kind,
        "call_id": call_id,
        "request_id": request_id,
        "task_id": trace["task_id"],
        "run_id": run.run_id,
        "parent_run_id": str(context.get("parent_run_id") or ""),
        "tenant_id": tenant_id_of_run(run),
        "user_id": run.user_id,
        "mod_id": mod_id_of_run(run),
        "trace_id": trace["trace_id"],
        "span_id": str(observation.get("span_id") or metadata.get("span_id") or ""),
        "attempt": _count(metadata.get("attempt", metadata.get("attempt_count"))),
        "replay_allowed": False,
    }


def _tool_receipt(run: AgentRun, call: ToolCall, report: dict) -> dict:
    metadata, output = call.metadata, call.output
    contract = _dict(metadata.get("verification_contract"))
    display_only = metadata.get("source") in {"xiaox_child_receipt", "codex_child_receipt"}
    if display_only:
        report = {}
    wait_reason = execution_result_wait_reason(output)
    state = normalize_call_status(call.status)
    unknown = (
        execution_result_outcome_unknown(output, include_execution=True)
        or metadata.get("execution_status") in {"unknown", "timeout"}
        or state == "unknown"
        or (
            state in {"failed", "cancelled"}
            and output.get("success") is True
            and not (state == "failed" and metadata.get("execution_status") == "succeeded")
        )
    )
    pending = execution_result_pending_state(output)
    if unknown:
        state = "unknown"
    elif state == "cancelled":
        state = "cancelled"
    elif wait_reason:
        state = (
            "waiting_user" if wait_reason in {"approval", "input", "authorization"} else "blocked"
        )
    elif pending:
        state = (
            "pending"
            if pending in {"queued", "pending", "accepted"}
            else "blocked"
            if pending == "blocked"
            else "running"
        )
    elif metadata.get("execution_status") == "succeeded" or output.get("success") is True:
        state = "completed"
    elif metadata.get("execution_status") == "cancelled":
        state = "cancelled"
    elif metadata.get("execution_status") == "failed" or output.get("success") is False:
        state = "failed"
    return {
        **_base(
            run,
            kind="tool",
            call_id=call.call_id,
            request_id=str(metadata.get("request_id") or ""),
            metadata=metadata,
        ),
        "step_id": call.step_id,
        "logical_call_id": str(metadata.get("idempotency_key") or call.call_id),
        "target": {
            "tool_id": call.tool_id,
            "action": call.action,
            "version": str(contract.get("tool_version") or ""),
        },
        "execution": {
            "status": state,
            "wait_reason": wait_reason,
            "error_code": _error_code(metadata.get("error_code"), output.get("error_code")),
        },
        "verification": {
            "status": str(report.get("status") or "not_verified"),
            "accepted": report.get("accepted") is True,
            "report_sha256": str(report.get("report_sha256") or ""),
        },
        "reconciliation_required": unknown or execution_result_requires_reconciliation(output),
        "usage": {**dict.fromkeys(_TOKEN_FIELDS), "cost_units": _number(call.cost_units)},
        "timing": {
            "started_at": _time(call.started_at),
            "finished_at": _time(call.finished_at),
            "duration_ms": _number(call.duration_ms) if call.finished_at else None,
        },
        "evidence": {
            "source": "agent_runs.tool_calls.display_projection"
            if display_only
            else "agent_runs.tool_calls",
            "display_only": display_only,
            "child_run_id": str(metadata.get("child_run_id") or ""),
            "child_call_id": str(metadata.get("child_call_id") or ""),
            "input_sha256": ""
            if display_only
            else contract.get("input_sha256") or _digest(call.params),
            "output_sha256": (
                _dict(metadata.get("child_verification")).get("output_sha256") or ""
                if display_only
                else metadata.get("verification_output_sha256")
                or (_digest(output) if output else "")
            ),
            "receipt_sha256": _digest(call.to_dict()),
        },
    }


def _model_receipt(
    run: AgentRun, request_id: str, request: dict | None, call: LLMCall | None
) -> dict:
    metadata = request if request is not None else _dict(call.metadata if call else None)
    raw_trace = _dict(metadata.get("raw_trace"))
    state = request.get("state") if request is not None else call.status if call else None
    status = normalize_call_status("running" if state == "reserved" else state)
    usage = (
        _dict(request.get("usage"))
        if request is not None
        else _dict(raw_trace.get("usage")) or raw_trace
    )
    usage = {
        "prompt_tokens": usage.get(
            "prompt_tokens", usage.get("promptTokens", usage.get("input_tokens"))
        ),
        "completion_tokens": usage.get(
            "completion_tokens", usage.get("completionTokens", usage.get("output_tokens"))
        ),
        "total_tokens": usage.get("total_tokens", usage.get("totalTokens")),
    }
    # Dataclass defaults cannot establish that an unmetered request consumed zero.
    if (
        request is None
        and call
        and not raw_trace
        and (
            any(getattr(call, key) for key in _TOKEN_FIELDS)
            or metadata.get("usage_key")
            or metadata.get("usage_ledger")
        )
    ):
        usage = {key: getattr(call, key) for key in _TOKEN_FIELDS}
    known_usage = any(_count(usage.get(key)) is not None for key in _TOKEN_FIELDS)
    call_id = call.call_id if call else request_id
    diagnostic = _dict(metadata.get("diagnostic"))
    ledger = _dict(metadata.get("usage_ledger"))
    cost = (
        metadata.get("cost_units")
        if request is not None
        else raw_trace.get(
            "cost_units",
            raw_trace.get(
                "costUnits",
                call.cost_units if call and (known_usage or ledger or call.cost_units) else None,
            ),
        )
    )
    return {
        **_base(run, kind="model", call_id=call_id, request_id=request_id, metadata=metadata),
        "step_id": str(metadata.get("step_id") or raw_trace.get("step_id") or ""),
        "logical_call_id": str(
            metadata.get("request_group") or raw_trace.get("request_group") or call_id
        ),
        "target": {
            "provider_id": str(metadata.get("provider_id") or (call.provider_id if call else "")),
            "requested_model": str(
                metadata.get("requested_model")
                or metadata.get("model")
                or (call.model if call else "")
            ),
            "observed_model": str(
                metadata.get("observed_model") or raw_trace.get("observed_model") or ""
            ),
            "model_identity_verified": metadata.get("model_identity_verified") is True,
        },
        "execution": {
            "status": status,
            "wait_reason": "",
            "purpose": str(metadata.get("purpose") or "execution"),
            "error_code": _error_code(
                metadata.get("error_code"),
                diagnostic.get("error_code"),
                diagnostic.get("failure_kind"),
                raw_trace.get("error_code"),
            ),
        },
        "verification": {"status": "not_applicable", "accepted": False, "report_sha256": ""},
        "reconciliation_required": status == "unknown",
        "usage": {
            **{key: _count(usage.get(key)) for key in _TOKEN_FIELDS},
            "cost_units": _count(cost),
            "billing_status": str(call.billing_status if call else ""),
            "billing_source": str(call.billing_source if call else ""),
            "usage_key": str(metadata.get("usage_key") or ledger.get("usage_key") or ""),
        },
        "timing": {
            "started_at": _time(metadata.get("started_at") or raw_trace.get("started_at")),
            "recorded_at": _time(call.created_at) if call else None,
            "finished_at": _time(metadata.get("finished_at")),
            "duration_ms": _number(
                metadata.get(
                    "duration_ms",
                    _dict(metadata.get("observation")).get(
                        "duration_ms",
                        raw_trace.get(
                            "latency_ms",
                            raw_trace.get(
                                "latencyMs", call.latency_ms if call and call.latency_ms else None
                            ),
                        ),
                    ),
                )
            ),
        },
        "evidence": {
            "source": "agent_runs.metadata.xiaox_runtime.model_requests"
            if request is not None
            else "agent_runs.llm_calls",
            "provider_response_id": str(metadata.get("provider_response_id") or ""),
            "receipt_sha256": _digest(
                request if request is not None else call.to_dict() if call else {}
            ),
        },
    }


def project_call_receipts(run: AgentRun) -> list[dict[str, Any]]:
    """Project only this already-authorized run; never fetch children or perform I/O."""
    reports = {row["step_id"]: row for row in summarize_verification(run)["steps"]}
    latest = {call.step_id: call.call_id for call in run.tool_calls}
    receipts = [
        _tool_receipt(
            run, call, reports.get(call.step_id, {}) if latest[call.step_id] == call.call_id else {}
        )
        for call in run.tool_calls
    ]
    models = {call.call_id: call for call in run.llm_calls}
    requests = _dict(_dict(run.metadata.get("xiaox_runtime")).get("model_requests"))
    aliases: dict[str, list[str]] = {}
    targets: dict[str, set[str]] = {}
    for call in models.values():
        trace = _dict(call.metadata.get("raw_trace"))
        request_id = str(call.metadata.get("request_id") or trace.get("request_id") or "")
        targets[call.call_id] = {key for key in (call.call_id, request_id) if key in requests}
        for key in targets[call.call_id]:
            aliases.setdefault(key, []).append(call.call_id)
    consumed: set[str] = set()
    conflicted: set[str] = set()
    for request_id, request in requests.items():
        if isinstance(request, dict):
            candidates = aliases.get(str(request_id), [])
            conflict = len(candidates) > 1 or any(len(targets[key]) > 1 for key in candidates)
            bound = models[candidates[0]] if len(candidates) == 1 and not conflict else None
            if bound:
                consumed.add(bound.call_id)
            receipt = _model_receipt(run, str(request_id), request, bound)
            if conflict:
                conflicted.update(candidates)
                receipt["execution"].update(
                    status="unknown", error_code="model_receipt_identity_conflict"
                )
                receipt["reconciliation_required"] = True
                receipt["evidence"]["conflicting_call_ids"] = candidates
            receipts.append(receipt)
    for call in models.values():
        if call.call_id in consumed:
            continue
        trace = _dict(call.metadata.get("raw_trace"))
        request_id = str(call.metadata.get("request_id") or trace.get("request_id") or "")
        receipt = _model_receipt(run, request_id, None, call)
        if call.call_id in conflicted:
            receipt["execution"].update(
                status="unknown", error_code="model_receipt_identity_conflict"
            )
            receipt["reconciliation_required"] = True
        receipts.append(receipt)
    return receipts

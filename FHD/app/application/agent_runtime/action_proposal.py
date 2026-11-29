"""Existing host proposal adapters for the same MCP bridge and original task."""

from __future__ import annotations

import hashlib
import json
from typing import Any

from app.application.capability_catalog import CapabilityCatalogError, capability_failure
from app.domain.task_lifecycle.results import execution_result_proven_not_executed
from app.infrastructure.xiaox.binding import XiaoxBindingError
from app.utils.operational_errors import RECOVERABLE_ERRORS


def _catalog_response(bridge: Any, token: str, name: str, arguments: dict) -> dict:
    try:
        result = bridge.invoke(token, name, arguments)
    except (CapabilityCatalogError, XiaoxBindingError):
        raise
    except RECOVERABLE_ERRORS as exc:
        raise CapabilityCatalogError(capability_failure(exc)) from exc
    if not isinstance(result, dict):
        raise CapabilityCatalogError(capability_failure(ValueError("invalid catalog response")))
    _raise_catalog_failure(result)
    if result.get("success") is False:
        raise XiaoxBindingError(
            str(result.get("error_code") or "proposal_capability_unavailable"),
            "原动作能力尚未通过目录检查，未派发新动作",
        )
    return result


def _raise_catalog_failure(result: dict) -> None:
    if result.get("success") is False and result.get("failure_stage") in {
        "capability_catalog",
        "tool_authorization",
        "tool_gate",
    }:
        raise CapabilityCatalogError(result)


def dispatch_action_proposal(
    bridge: Any,
    token: str,
    run_id: str,
    output: str,
    options: dict[str, tuple[str, str]],
) -> dict[str, Any]:
    """Resolve the advertised pair, then run ordinary MCP authority and schema checks."""
    try:
        payload = json.loads(output)
    except (TypeError, ValueError):
        return {}
    if not isinstance(payload, dict) or not isinstance(payload.get("capability"), str):
        return {}
    pair = options.get(payload["capability"])
    if pair is None:
        return {
            "dispatched": False,
            "status": "not_started",
            "error_code": "proposal_capability_unavailable",
        }
    tool_id, action = pair
    selected = {"tool_id": tool_id, "action": action}
    params = payload.get("params")
    if payload.keys() != {"capability", "params"} or not isinstance(params, dict):
        return {
            "dispatched": False,
            **selected,
            "status": "not_started",
            "error_code": "proposal_shape_invalid",
        }
    try:
        described = _catalog_response(bridge, token, "capability_describe", selected)
        digest = str((described.get("capability") or {}).get("schema_digest") or "")
        if not digest:
            raise CapabilityCatalogError(capability_failure(ValueError("missing live schema")))
    except XiaoxBindingError as exc:
        return {
            "dispatched": False,
            **selected,
            "status": "not_started",
            "error_code": exc.code,
        }
    call_id = (
        "host-"
        + hashlib.sha256(
            json.dumps(
                [run_id, tool_id, action, params],
                sort_keys=True,
                ensure_ascii=False,
                default=str,
            ).encode()
        ).hexdigest()[:32]
    )
    # Once this call begins, an exception cannot prove absence of an effect.
    # The original task boundary must reconcile its existing call identity.
    receipt = bridge.invoke(
        token,
        "execute_action",
        {
            **selected,
            "params": params,
            "schema_digest": digest,
            "call_id": call_id,
        },
    )
    _raise_catalog_failure(receipt)
    return {
        "dispatched": not execution_result_proven_not_executed(receipt),
        **selected,
        "call_id": call_id,
        "status": receipt.get("status"),
        "error_code": receipt.get("error_code"),
        **{
            key: receipt[key]
            for key in (
                "schema_violation",
                "execution",
                "outcome",
                "reconciliation_required",
                "retryable",
                "failure_stage",
                "cause_type",
                "retry_scope",
            )
            if key in receipt
        },
        "success": receipt.get("success") is True,
        "verified": receipt.get("verified") is True,
    }


def write_proposal_options(bridge: Any, token: str) -> dict[str, tuple[str, str]]:
    options: dict[str, tuple[str, str]] = {}
    offset = 0
    for _ in range(9):
        found = _catalog_response(
            bridge, token, "capability_search", {"query": "", "limit": 30, "offset": offset}
        )
        for row in found.get("capabilities") or []:
            if row["read_only"] is False:
                tool_id, action = row["tool_id"], row["action"]
                options[f"{tool_id}.{action}"] = (tool_id, action)
        next_offset = found.get("next_offset")
        if next_offset is None:
            return options
        if type(next_offset) is not int or next_offset <= offset:
            raise CapabilityCatalogError(capability_failure(ValueError("invalid catalog cursor")))
        offset = next_offset
    raise CapabilityCatalogError(capability_failure(ValueError("incomplete catalog pagination")))


def proposal_contract(
    bridge: Any,
    token: str,
    options: dict[str, tuple[str, str]],
    denial: dict[str, Any],
) -> dict[str, Any] | None:
    if not options:
        return None
    schema: dict[str, Any] = {
        "type": "object",
        "additionalProperties": False,
        "required": ["capability", "params"],
        "properties": {"capability": {"enum": list(options)}, "params": {"type": "object"}},
    }
    selected = f"{denial.get('tool_id')}.{denial.get('action')}"
    if selected in options and (
        denial.get("schema_violation") or denial.get("error_code") == "proposal_shape_invalid"
    ):
        tool_id, action = options[selected]
        response = _catalog_response(
            bridge, token, "capability_describe", {"tool_id": tool_id, "action": action}
        )
        params = (response.get("capability") or {}).get("input_schema")
        if (
            isinstance(params, dict)
            and len(json.dumps(params, ensure_ascii=False).encode()) <= 16384
        ):
            schema["if"] = {"properties": {"capability": {"const": selected}}}
            schema["then"] = {"properties": {"params": params}}
    return schema

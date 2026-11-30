"""Failure facts and recovery decisions for the existing execution owners.

These helpers do not authorize an operation, schedule retries or verify effects.
Callers supply host-owned dispatch/read facts; persisted receipts keep their
original identity, attempt budget, approval and independent verification.
"""

from __future__ import annotations

import asyncio
import errno
import sqlite3
from typing import Any

from app.domain.task_lifecycle.results import (
    execution_result_envelopes,
    execution_result_error,
    execution_result_outcome_unknown,
    execution_result_pending_state,
    execution_result_states,
    execution_result_wait_reason,
)
from app.utils.operational_errors import is_database_lock_error

_PROGRAMMING_TYPES = frozenset(
    {
        "TypeError",
        "AttributeError",
        "KeyError",
        "IndexError",
        "LookupError",
        "RuntimeError",
        "AssertionError",
        "ZeroDivisionError",
        "OverflowError",
        "ArithmeticError",
    }
)
_CODE_KINDS = {
    "authorization": {"tool_auth_failure", "tool_permission_denied", "mod_authorization_invalid"},
    "approval": {"compensation_approval_required", "tool_approval_required"},
    "invalid_input": {"tool_bad_request", "tool_result_not_object", "invalid_tool_timeout"},
    "not_found": {"tool_not_found"},
    "rate_limited": {
        "tool_rate_limited",
        "tool_concurrency_limited",
        "tool_rate_limit_unavailable",
    },
    "transient": {"tool_unavailable", "tool_circuit_open"},
    "budget_exhausted": {"budget_exceeded", "tool_billing_blocked", "tool_deadline_expired"},
    "cancelled": {"tool_cancelled", "agent_phase_cancelled"},
}


def _fields(kind: str, action: str, outcome: str) -> dict[str, Any]:
    return {
        "failure_kind": kind,
        "recovery_action": action,
        "retryable": action == "retry",
        "outcome": outcome,
        "reconciliation_required": action == "reconcile",
    }


def _exception_kind(error: BaseException) -> str:
    if isinstance(error, asyncio.CancelledError):
        return "cancelled"
    if isinstance(error, PermissionError):
        return "authorization"
    if isinstance(error, (FileNotFoundError, IsADirectoryError, NotADirectoryError)):
        return "not_found"
    if isinstance(error, (ValueError, UnicodeError)):
        return "invalid_input"
    if isinstance(
        error,
        (TypeError, AttributeError, LookupError, RuntimeError, ArithmeticError, AssertionError),
    ):
        return "programming_error"
    status = getattr(error, "status_code", None)
    if type(status) is not int:
        status = getattr(getattr(error, "response", None), "status_code", None)
    if type(status) is int:
        if status in {401, 403}:
            return "authorization"
        if status == 429:
            return "rate_limited"
        if status == 503:
            return "transient"
        if status in {400, 422}:
            return "invalid_input"
        if status == 404:
            return "not_found"
        return "dependency_failure"
    if isinstance(error, OSError):
        return "resource_exhausted" if error.errno in {errno.ENOSPC, errno.ENOMEM} else "transient"
    # Only known transport families grant safe read retries. Importing a model
    # SDK into the domain would couple this protocol to a second retry owner.
    if type(error).__module__.split(".")[0] in {"httpx", "httpx2"} and type(error).__name__ in {
        "ConnectError",
        "ConnectTimeout",
        "PoolTimeout",
        "ReadError",
        "ReadTimeout",
        "WriteError",
        "WriteTimeout",
        "RemoteProtocolError",
        "ProxyError",
        "NetworkError",
    }:
        return "transient"
    original = getattr(error, "orig", error)
    if is_database_lock_error(error):
        return "transient"
    code = getattr(original, "sqlite_errorcode", None)
    if isinstance(original, sqlite3.OperationalError) and type(code) is int:
        return (
            "transient"
            if code & 0xFF in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED}
            else "dependency_failure"
        )
    return "dependency_failure" if isinstance(error, ImportError) else "unclassified"


def failure_details(
    error: BaseException, *, read_only: bool, dispatched: bool = True, uncertain: bool = False
) -> dict[str, Any]:
    """Classify a caught exception without exposing its message or replaying it.

    A write handler may commit before raising any exception. Even a connection
    error inside that handler cannot prove that the whole action was unstarted.
    """
    kind = _exception_kind(error)
    if uncertain or (dispatched and not read_only):
        return _fields(kind, "reconcile", "unknown")
    action = (
        "retry"
        if kind in {"transient", "rate_limited"}
        else "wait_authorization"
        if kind == "authorization"
        else "repair"
        if kind in {"invalid_input", "not_found"}
        else "stop"
    )
    return _fields(kind, action, "failed" if dispatched else "not_started")


def recovery_decision(result: dict[str, Any]) -> dict[str, Any]:
    """Project one normalized receipt; never infer replay safety from HTTP alone.

    Legacy unclassified failures remain eligible for an explicitly supplied
    repair policy. A retry flag is considered only after uncertainty, control
    waits and programming failures have been ruled out.
    """
    rows = list(execution_result_envelopes(result, include_execution=True))
    kinds: set[str] = set()
    for row in rows:
        if str(row.get("error_type") or row.get("exception_type") or "") in _PROGRAMMING_TYPES:
            kinds.add("programming_error")
        code = str(row.get("error_code") or "")
        kinds.update(name for name, codes in _CODE_KINDS.items() if code in codes)
        kinds.add(str(row.get("failure_kind") or ""))
    kind = next(
        (
            name
            for name in (
                "programming_error",
                "authorization",
                "approval",
                "budget_exhausted",
                "cancelled",
                "resource_exhausted",
                "invalid_input",
                "not_found",
                "rate_limited",
                "transient",
                "dependency_failure",
            )
            if name in kinds
        ),
        str(result.get("failure_kind") or "unclassified"),
    )
    if execution_result_outcome_unknown(result, include_execution=True) or any(
        "unknown" in str(row.get("error_code") or "").lower() for row in rows
    ):
        return _fields(kind, "reconcile", "unknown")
    outcome = str(result.get("outcome") or "failed")
    states = set().union(*(execution_result_states(row) for row in rows))
    if states & {"cancelled", "canceled", "rejected", "expired"} or "cancelled" in kinds:
        return _fields("cancelled", "stop", outcome)
    waits = {execution_result_wait_reason(row) for row in rows}
    waiting = next(
        (reason for reason in ("authorization", "approval", "input", "paused") if reason in waits),
        "",
    )
    if waiting or kind in {"authorization", "approval"}:
        action = {
            "authorization": "wait_authorization",
            "approval": "wait_approval",
            "input": "wait_input",
            "paused": "resume",
        }.get(waiting or kind, "stop")
        return _fields(kind, action, outcome)
    if any(execution_result_pending_state(row) for row in rows):
        return _fields(kind, "resume", outcome)
    if (result.get("success") is True or result.get("ok") is True) and not any(
        execution_result_error(row) for row in rows
    ):
        return _fields("", "none", str(result.get("outcome") or "completed"))
    if kind in {"programming_error", "budget_exhausted", "resource_exhausted"}:
        return _fields(kind, "stop", outcome)
    if any(row.get("retryable") is False for row in rows):
        return _fields(
            kind, "repair" if kind in {"invalid_input", "not_found"} else "stop", outcome
        )
    return _fields(kind, "retry" if result.get("retryable") is True else "repair", outcome)

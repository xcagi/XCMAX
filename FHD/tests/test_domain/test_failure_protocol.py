"""Recovery cannot promote a partial, unauthorized or uncertain execution."""

import json

import httpx
import pytest

from app.domain.task_lifecycle.failure_protocol import failure_details, recovery_decision


@pytest.mark.parametrize(
    "error,kind,action",
    [
        (ConnectionError("private"), "transient", "retry"),
        (httpx.ReadTimeout("private"), "transient", "retry"),
        (TypeError("private"), "programming_error", "stop"),
        (RuntimeError("private"), "programming_error", "stop"),
        (KeyError("private"), "programming_error", "stop"),
        (ValueError("private"), "invalid_input", "repair"),
        (UnicodeDecodeError("utf-8", b"\xff", 0, 1, "private"), "invalid_input", "repair"),
        (json.JSONDecodeError("private", "", 0), "invalid_input", "repair"),
        (FileNotFoundError("private"), "not_found", "repair"),
        (PermissionError("private"), "authorization", "wait_authorization"),
    ],
)
def test_same_exception_requires_different_recovery_after_a_possible_write(error, kind, action):
    safe_read = failure_details(error, read_only=True)
    assert safe_read["failure_kind"] == kind and safe_read["recovery_action"] == action
    assert safe_read["outcome"] == "failed" and not safe_read["reconciliation_required"]
    for read_only, uncertain in [(False, False), (True, True)]:
        effect = failure_details(error, read_only=read_only, uncertain=uncertain)
        assert effect["failure_kind"] == kind and effect["recovery_action"] == "reconcile"
        assert effect["outcome"] == "unknown" and effect["retryable"] is False
        assert "private" not in str(effect)


@pytest.mark.parametrize("wrapper", ["output", "result", "execution"])
def test_nested_uncertainty_overrides_outer_success_retry_and_old_decision(wrapper):
    decision = recovery_decision(
        {
            "success": True,
            "retryable": True,
            "recovery_action": "retry",
            wrapper: {"outcome": "unknown", "retryable": True},
        }
    )
    assert decision["recovery_action"] == "reconcile" and decision["retryable"] is False


@pytest.mark.parametrize(
    "receipt,action",
    [
        ({"outcome": "not_started", "retryable": True}, "retry"),
        ({"outcome": "not_started", "retryable": False}, "stop"),
        ({"error_type": "RuntimeError", "retryable": True}, "stop"),
        (
            {"pending_approval": True, "error_code": "compensation_approval_required"},
            "wait_approval",
        ),
        ({"execution_state": "cancelled", "retryable": True}, "stop"),
        ({"execution_state": "running", "retryable": True}, "resume"),
        ({"execution": {"state": "running"}, "retryable": True}, "resume"),
        ({"execution": {"state": "waiting_approval"}, "retryable": True}, "wait_approval"),
        ({"pending_approval": True, "execution_state": "cancelled"}, "stop"),
        (
            {
                "error_code": "tool_auth_failure",
                "result": {"error_code": "tool_unavailable", "retryable": True},
            },
            "wait_authorization",
        ),
    ],
)
def test_control_outcomes_are_not_automatic_retry_permission(receipt, action):
    result = {"success": False, **receipt}
    decision = recovery_decision(result)
    assert decision["recovery_action"] == action
    assert decision["retryable"] is (action == "retry")
    if receipt.get("outcome") == "not_started":
        assert decision["outcome"] == "not_started"

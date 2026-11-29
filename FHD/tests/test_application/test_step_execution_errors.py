"""The task boundary records a safe failure and preserves checkpoint handoff."""

import time
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from app.application.agent_orchestrator.elt_checkpoint_recovery import EltCheckpointWorkerExited
from app.application.agent_orchestrator.run_models import AgentRun, AgentStep, ToolCall
from app.application.agent_orchestrator.run_repository import InMemoryAgentRunRepository
from app.application.agent_orchestrator.step_execution import StepExecution


def _failing_call(monkeypatch, error, *, read_only=True):
    calls = []

    def execute(*_args, **_kwargs):
        calls.append(True)
        raise error

    monkeypatch.setattr(
        "app.application.agent_orchestrator.tool_executor.execute_with_tool_deadline", execute
    )
    step = AgentStep(node_id="read", tool_id="synthetic", action="read", idempotent=True)
    run = AgentRun(user_id="synthetic-owner", message="read a synthetic result", steps=[step])
    call = ToolCall(
        step_id=step.step_id, node_id=step.node_id, tool_id=step.tool_id, action=step.action
    )
    execution = StepExecution(
        InMemoryAgentRunRepository(),
        object(),
        SimpleNamespace(record_tool_usage_entry=lambda *_: True),
        SimpleNamespace(validate=lambda *_: SimpleNamespace(ok=True)),
        attach_artifacts=lambda *_: None,
        observe=lambda *_: {},
    )

    def invoke():
        execution._execute_call(
            run,
            step,
            call,
            {},
            {},
            {},
            SimpleNamespace(timeout_seconds=1, is_read_only_call=lambda _: read_only),
        )

    return invoke, step, calls


@pytest.mark.parametrize("error_type", [RuntimeError, ValueError, TypeError, KeyError])
def test_tool_exception_boundary_preserves_type_without_exception_details(
    monkeypatch, caplog, error_type
):
    secret = "password=synthetic-private-error"
    invoke, step, calls = _failing_call(monkeypatch, error_type(secret))

    invoke()

    assert calls == [True]
    assert step.output == {
        "success": False,
        "error_code": "tool_exception",
        "error_type": error_type.__name__,
        "message": "工具执行失败",
        "failure_kind": "invalid_input" if error_type is ValueError else "programming_error",
        "recovery_action": "repair" if error_type is ValueError else "stop",
        "retryable": False,
        "outcome": "failed",
        "reconciliation_required": False,
    }
    assert error_type.__name__ in caplog.text
    assert secret not in caplog.text


def test_programming_failure_after_write_dispatch_preserves_uncertainty(monkeypatch):
    invoke, step, calls = _failing_call(monkeypatch, TypeError("private detail"), read_only=False)
    invoke()
    assert calls == [True]
    assert step.output["failure_kind"] == "programming_error"
    assert step.output["recovery_action"] == "reconcile"
    assert step.output["outcome"] == "unknown"
    assert step.output["retryable"] is False


def test_checkpoint_worker_exit_reaches_the_recovery_owner(monkeypatch):
    error = EltCheckpointWorkerExited("synthetic checkpoint handoff")
    invoke, step, calls = _failing_call(monkeypatch, error)

    with pytest.raises(EltCheckpointWorkerExited) as caught:
        invoke()

    assert caught.value is error
    assert calls == [True]
    assert step.output == {}


@pytest.mark.parametrize("error_type", [RuntimeError, TimeoutError])
def test_failure_before_execution_slot_never_fabricates_an_unknown_invocation(
    monkeypatch, error_type
):
    from app.application.agent_orchestrator.tool_executor import execute_with_tool_deadline

    @contextmanager
    def reject(*args, **kwargs):
        raise error_type("private admission detail")
        yield

    monkeypatch.setattr("app.utils.resilience.rate_limiter.tool_execution_slot", reject)
    result = execute_with_tool_deadline(
        object(),
        AgentStep(node_id="read", tool_id="reports", action="sales_summary"),
        runtime_context={},
        timeout_seconds=10,
    )
    assert result["outcome"] == "not_started"
    assert result["reconciliation_required"] is False
    assert "private" not in str(result)


def test_programming_fault_after_trusted_unknown_io_keeps_original_reconciliation(monkeypatch):
    from app.application.agent_orchestrator.tool_executor import execute_with_tool_deadline
    from app.application.tool_execution_deadline import invocation_deadline

    def fail(*args, **kwargs):
        with invocation_deadline(time.monotonic() + 10) as budget:
            budget.uncertain.append({"kind": "http_transport_error", "method": "POST"})
        raise TypeError("private post-write error")

    result = execute_with_tool_deadline(
        SimpleNamespace(execute_with_deadline=fail),
        AgentStep(node_id="read", tool_id="reports", action="sales_summary", idempotent=True),
        runtime_context={},
        timeout_seconds=10,
    )
    assert result["outcome"] == "unknown" and result["retryable"] is False
    assert result["reconciliation_required"] is True

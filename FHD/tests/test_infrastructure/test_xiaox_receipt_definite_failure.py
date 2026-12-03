"""Do not infer absence of business effects from failed verification."""

from __future__ import annotations

import copy
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.application.agent_orchestrator import result_verification
from app.application.agent_orchestrator.run_models import (
    AgentArtifact,
    AgentRun,
    AgentStep,
    ToolCall,
)
from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest
from app.domain.task_lifecycle.results import execution_result_proven_not_executed
from app.infrastructure.xiaox import receipts
from app.infrastructure.xiaox.binding import XiaoxBinding, XiaoxBindingStore
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.test_application.test_xiaox_tools import (
    bind_official_customers,
    official_customers_output,
)


def _revised_failure(trusted_actor, monkeypatch):
    from app.application.agent_orchestrator.tool_spec import get_tool_action_spec

    actor = trusted_actor(permissions=["customer.view", "customer.edit"])
    monkeypatch.setenv("XCAGI_PRODUCT_SKU", "enterprise")
    bind_official_customers(actor, monkeypatch, ("original",))
    run = AgentRun(str(actor.user_id), "Create the original record", status="failed")
    run.metadata["runtime_context"] = actor.context
    for identity, action in (("old", "create"), ("inspect", "query"), ("new", "create")):
        output = (
            official_customers_output(actor, "")
            if action == "query"
            else {
                "success": False,
                "execution": {"outcome": "not_executed", "committed": False, "effect": "none"},
            }
        )
        step = AgentStep(
            identity,
            "customers",
            action,
            params={} if action == "query" else {"unit_name": "original"},
            output=copy.deepcopy(output),
            status="completed" if action == "query" else "failed",
        )
        record = ToolCall(
            step.step_id,
            step.node_id,
            step.tool_id,
            step.action,
            params=copy.deepcopy(step.params),
            status=step.status,
            output=copy.deepcopy(output),
        )
        run.steps.append(step)
        run.tool_calls.append(record)
        context = {**actor.context, "run_id": run.run_id, "step_id": step.step_id}
        result_verification.freeze_verification_contract(
            run,
            step,
            record,
            get_tool_action_spec(step.tool_id, action),
            context,
        )
        result_verification.bind_execution_receipt(record)
        result_verification.verify_step_result(run=run, step=step, call=record, context=context)
    run.steps[0].status = "skipped"
    run.metadata["plan_revision"] = {"version": 1, "superseded_step_ids": [run.steps[0].step_id]}
    return run


def test_revised_failure_checks_each_original_write_and_keeps_read_progress(
    trusted_actor, monkeypatch
):
    run = _revised_failure(trusted_actor, monkeypatch)
    assert receipts.failed_execution_receipt(run) == {
        "outcome": "not_executed",
        "committed": False,
        "effect": "none",
    }
    assert run.steps[1].status == "completed"
    assert run.tool_calls[1].metadata["verification"]["accepted"] is True


@pytest.mark.parametrize(
    "defect",
    ["unknown", "partial", "running", "input", "contract", "late", "duplicate", "artifact"],
)
def test_revised_no_effect_cannot_hide_old_uncertainty_or_unbound_history(
    defect, trusted_actor, monkeypatch
):
    run = _revised_failure(trusted_actor, monkeypatch)
    record = run.tool_calls[0]
    if defect in {"unknown", "partial"}:
        record.output["execution"] = {"outcome": defect, "committed": defect == "partial"}
        run.steps[0].output = copy.deepcopy(record.output)
        result_verification.bind_execution_receipt(record)
    elif defect == "running":
        record.status = "running"
    elif defect == "input":
        record.params["unit_name"] = "other"
    elif defect == "contract":
        record.metadata["verification_contract"]["read_only"] = True
    elif defect == "late":
        run.metadata.update(
            non_retryable=True, recovery={"state": "manual_reconciliation_required"}
        )
    elif defect == "duplicate":
        run.tool_calls.append(copy.deepcopy(record))
    else:
        run.artifacts.append(AgentArtifact("file", name="unbound.xlsx"))
    assert receipts.failed_execution_receipt(run) is None


@pytest.mark.parametrize(
    "output",
    [
        {"success": False, "error": "missing evidence"},
        {"success": False, "execution": {"outcome": "unknown", "committed": False}},
        {"success": False, "execution": {"outcome": "not_executed", "committed": True}},
        {
            "success": False,
            "execution": {"outcome": "not_executed", "committed": False},
            "data": {"result": {"success": True}},
        },
        {
            "success": False,
            "execution": {"outcome": "not_executed", "committed": False},
            "data": {"result": {"execution": {"outcome": "unknown"}}},
        },
    ],
)
def test_failure_without_consistent_no_effect_evidence_is_not_proven(output):
    assert execution_result_proven_not_executed(output) is False
    step = SimpleNamespace(status="failed")
    record = SimpleNamespace(status="failed", output=output)
    child = SimpleNamespace(status="failed", artifacts=[], tool_calls=[record])
    assert receipts._failed_execution_receipt(child, step, record) is None


def test_no_effect_receipt_requires_original_frozen_binding(monkeypatch):
    output = {
        "success": False,
        "execution": {"outcome": "not_executed", "committed": False, "effect": "none"},
    }
    step = SimpleNamespace(status="failed")
    record = SimpleNamespace(status="failed", output=output, metadata={})
    child = SimpleNamespace(status="failed", artifacts=[], tool_calls=[record], metadata={})
    assert execution_result_proven_not_executed(output) is True
    assert receipts._failed_execution_receipt(child, step, record) is None
    monkeypatch.setattr(result_verification, "_binding_valid", lambda *args: True)
    assert receipts._failed_execution_receipt(child, step, record) == output["execution"]
    child.artifacts.append(object())
    assert receipts._failed_execution_receipt(child, step, record) is None
    child.artifacts.clear()
    child.tool_calls.append(record)
    assert receipts._failed_execution_receipt(child, step, record) is None


@pytest.mark.parametrize("status", ["failed", "blocked"])
@pytest.mark.parametrize(
    "output",
    [
        {"success": False, "error": "readback failed"},
        {"success": False, "execution": {"outcome": "unknown"}},
    ],
)
def test_uncertain_write_receipt_cannot_be_retried(monkeypatch, status, output):
    operation = {"tool_id": "customers", "action": "ensure_exists", "params": {}}
    step = AgentStep("write", "customers", "ensure_exists", status="failed", output=output)
    record = ToolCall(
        step.step_id, step.node_id, step.tool_id, step.action, status="failed", output=output
    )
    child = SimpleNamespace(
        status=status,
        user_id="owner",
        run_id="original",
        updated_at="now",
        metadata={
            "runtime_context": {"tenant_id": "tenant", "parent_run_id": "parent"},
            "task_context": {"task_id": "task"},
            "plan": {"nodes": [{"node_id": "write", "depends_on": [], **operation}]},
        },
        steps=[step],
        tool_calls=[record],
        llm_calls=[],
        artifacts=[],
    )
    monkeypatch.setattr(
        result_verification,
        "summarize_verification",
        lambda run: {"accepted": False, "status": "inconclusive", "steps": []},
    )
    repository = Mock(spec=SQLAlchemyAgentRunRepository)
    repository.get.return_value = child
    binding = _receipt_binding()
    result = receipts.read_call_receipt(
        XiaoxBindingStore(repository),
        binding,
        {
            "child_task_id": "task",
            "child_run_id": "original",
            "fingerprint": canonical_digest(operation),
            **operation,
        },
    )
    assert result["status"] == "unknown"
    assert result["retryable"] is False
    assert result["reconciliation_required"] is True
    repository.get_task.assert_not_called()


@pytest.mark.parametrize(
    "conflict", ["none", "partial", "nested_success", "unknown", "other_attempt"]
)
def test_legacy_http_rejection_does_not_create_replay_authority(conflict):
    from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest
    from app.domain.task_lifecycle.agent_runtime_results import receipt_settled_failure

    output = {"success": False, "status_code": 403, "data": {"message": "denied"}}
    if conflict == "partial":
        output["execution"] = {"outcome": "partial", "committed": True}
    elif conflict == "nested_success":
        output["data"]["result"] = {"success": True}
    elif conflict == "unknown":
        output["outcome"] = "unknown"
    child = AgentRun("owner", "Create the original customer", run_id="original", status="completed")
    child.metadata.update(
        runtime_context={"tenant_id": "tenant", "parent_run_id": "parent"},
        task_context={"task_id": "task"},
    )
    step = AgentStep(
        "write",
        "customers",
        "create",
        params={"unit_name": "fixture"},
        status="completed",
        output=output,
    )
    record = ToolCall(
        step.step_id,
        step.node_id,
        step.tool_id,
        step.action,
        params=step.params,
        status="completed",
        output=output,
    )
    child.steps, child.tool_calls = [step], [record]
    operation = {"tool_id": step.tool_id, "action": step.action, "params": step.params}
    child.metadata["plan"] = {"nodes": [{"node_id": step.node_id, **operation}]}
    if conflict == "other_attempt":
        child.tool_calls.append(
            ToolCall(
                step.step_id,
                step.node_id,
                step.tool_id,
                step.action,
                params=step.params,
                status="completed",
                output=copy.deepcopy(output),
            )
        )
    repository = Mock(spec=SQLAlchemyAgentRunRepository)
    repository.get.return_value = child
    binding = _receipt_binding()
    result = receipts.read_call_receipt(
        XiaoxBindingStore(repository),
        binding,
        {
            "child_task_id": "task",
            "child_run_id": child.run_id,
            "fingerprint": canonical_digest(operation),
            **operation,
        },
    )
    assert result["status"] == ("failed" if conflict == "none" else "unknown")
    assert result["verified"] is False and result["retryable"] is False
    assert result["reconciliation_required"] is (conflict != "none")
    assert "execution" not in result
    assert not receipt_settled_failure(
        {"state": result["status"], "read_only": False, "receipt": result}
    )


def _receipt_binding():
    return XiaoxBinding(
        AgentRun(
            user_id="owner",
            message="Read the original persisted receipt",
            run_id="parent",
            metadata={
                "runtime_context": {"tenant_id": "tenant"},
                "xiaox_runtime": {
                    "version": 1,
                    "generation": 1,
                    "coordinator_active": True,
                    "revoked": False,
                    "expires_at": 10**12,
                },
            },
        )
    )


def test_missing_bound_child_cannot_adopt_current_attempt_or_report_claimed():
    repository = Mock(spec=SQLAlchemyAgentRunRepository)
    repository.get.return_value = None
    result = receipts.read_call_receipt(
        XiaoxBindingStore(repository),
        _receipt_binding(),
        {
            "child_task_id": "task",
            "child_run_id": "original",
            "state": "claimed",
            "generation": 1,
        },
    )
    assert result["run_id"] == "original"
    assert result["status"] == "unknown"
    assert result["reconciliation_required"] is True
    assert result["retryable"] is False
    repository.get.assert_called_once_with("original")
    repository.get_task.assert_not_called()


@pytest.mark.parametrize(("attempt", "run_count"), [(2, 2), (1, 2), (2, 1)])
def test_unbound_receipt_cannot_adopt_multiple_admissions(attempt, run_count):
    repository = Mock(spec=SQLAlchemyAgentRunRepository)
    repository.get_task.return_value = SimpleNamespace(
        attempt=attempt,
        run_count=run_count,
        active_run_id="replacement",
    )
    result = receipts.read_call_receipt(
        XiaoxBindingStore(repository),
        _receipt_binding(),
        {"child_task_id": "task", "state": "claimed", "generation": 1},
    )
    assert result["status"] == "unknown"
    assert result["retryable"] is False
    repository.get.assert_not_called()
    repository.get_task.assert_called_once_with(user_id="owner", task_id="task", tenant_id="tenant")


def test_lost_binding_ack_can_read_only_the_single_original_admission():
    repository = Mock(spec=SQLAlchemyAgentRunRepository)
    repository.get_task.return_value = SimpleNamespace(
        attempt=1,
        run_count=1,
        active_run_id="original",
    )
    repository.get.return_value = SimpleNamespace(user_id="other", metadata={})
    with pytest.raises(receipts.XiaoxBindingError) as exc:
        receipts.read_call_receipt(
            XiaoxBindingStore(repository),
            _receipt_binding(),
            {"child_task_id": "task", "state": "claimed", "generation": 1},
        )
    assert exc.value.code == "owner_changed"
    repository.get.assert_called_once_with("original")

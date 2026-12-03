"""Host compensation admission must remain readable through the original call ledger."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.application.agent_orchestrator.compensation import execute_authorized_compensation
from app.infrastructure.xiaox.binding import XiaoxBindingError
from app.infrastructure.xiaox.receipts import read_call_receipt
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.test_application.test_xiaox_plan_revisions import _failed_native_child
from tests.test_application.test_xiaox_tools import (
    _invoke,
    bind_official_customers,
    official_customers_output,
)
from tests.test_application.test_xiaox_tools import bridge_setup as bridge_setup


@pytest.fixture(autouse=True)
def compensation_customers(bridge_setup, monkeypatch):
    bind_official_customers(bridge_setup.actor, monkeypatch, ("readback", "compensation-readback"))


@pytest.mark.parametrize("revised", [False, True])
def test_registered_compensation_step_does_not_invalidate_original_call_shape(
    bridge_setup, monkeypatch, revised
):
    setup = bridge_setup
    child, args, _, _ = _failed_native_child(setup, monkeypatch)
    if revised:
        setup.bridge.invoke(setup.grant.mcp_token, "revise_task_plan", args)

        def fail_refinement(tool, action, params):
            if params.get("keyword") == "refine":
                return {
                    "success": False,
                    "error_code": "business_rule",
                    "execution": {"outcome": "not_executed", "committed": False},
                }
            return official_customers_output(setup.actor, params.get("keyword", ""))

        monkeypatch.setattr(
            "app.application.facades.tools_facade.execute_registered_workflow_tool",
            fail_refinement,
        )
        child = setup.bridge.orchestrator.execute_dispatched_run(child.run_id)
    assert child.status == "failed"
    original_calls = [call.to_dict() for call in child.tool_calls]
    # Exercise the real host compensation admission/StepExecution/SQL boundary
    # with a safe readback action. This does not claim a business undo occurred.
    execute_authorized_compensation(
        setup.bridge.orchestrator,
        child,
        "customers",
        "query",
        {"keyword": "compensation-readback"},
        runtime_context=child.metadata["runtime_context"],
    )
    stored = setup.store.repository.get(child.run_id)
    assert len(stored.tool_calls) == len(original_calls) + 1
    assert [call.to_dict() for call in stored.tool_calls[:-1]] == original_calls
    assert stored.tool_calls[-1].status == "completed"
    receipt = setup.bridge.invoke(setup.grant.mcp_token, "task_evidence", {"call_id": "original"})
    assert receipt["status"] == "failed"
    assert receipt["verified"] is False
    assert len(receipt["tool_calls"]) == len(original_calls) + 1
    assert setup.store.repository.get(setup.run.run_id).status == "running"


@pytest.mark.parametrize("defect", ["prefix", "model_metadata", "input", "source", "contract"])
def test_forged_or_unbound_compensation_cannot_be_removed_from_original_plan_shape(
    bridge_setup, monkeypatch, defect
):
    setup = bridge_setup
    child, _, _, _ = _failed_native_child(setup, monkeypatch)
    execute_authorized_compensation(
        setup.bridge.orchestrator,
        child,
        "customers",
        "query",
        {"keyword": "readback"},
        runtime_context=child.metadata["runtime_context"],
    )
    observed = setup.store.repository.get(child.run_id)
    compensation = observed.steps[-1]
    if defect in {"prefix", "model_metadata"}:
        observed.events = [
            event for event in observed.events if event.event_type != "compensation.admitted"
        ]
        if defect == "model_metadata":
            observed.metadata["plan"]["metadata"]["compensation_step_ids"] = [compensation.step_id]
    elif defect == "input":
        compensation.params["keyword"] = "unrelated"
    elif defect == "source":
        observed.tool_calls[0].output["message"] = "rewritten original receipt"
    else:
        observed.tool_calls[-1].metadata["verification_contract"]["read_only"] = False
    # Read a deliberately corrupted observation through the production receipt
    # reader; the durable SQL originals remain untouched by this negative test.
    reader = SimpleNamespace(
        repository=SimpleNamespace(get=lambda _: observed),
        _validate_goal=setup.store._validate_goal,
    )
    binding = setup.store.get(setup.run.run_id)
    if defect == "contract":
        result = read_call_receipt(reader, binding, binding.metadata["calls"]["original"])
        assert result["status"] == "unknown" and result["reconciliation_required"] is True
        return
    with pytest.raises(XiaoxBindingError) as error:
        read_call_receipt(reader, binding, binding.metadata["calls"]["original"])
    assert error.value.code == "evidence_mismatch"


@pytest.mark.parametrize("pending", [False, True])
def test_unverified_host_compensation_cannot_complete_the_original_goal(
    bridge_setup, monkeypatch, pending
):
    setup = bridge_setup
    monkeypatch.setattr(
        "app.application.facades.tools_facade.execute_registered_workflow_tool",
        lambda _tool, _action, params: official_customers_output(
            setup.actor, params.get("keyword", "")
        ),
    )
    original = _invoke(
        setup.bridge,
        setup.grant.mcp_token,
        "execute_action",
        {"call_id": "original", "tool_id": "customers", "action": "query", "params": {}},
    )
    assert original["verified"] is True
    child = setup.store.repository.get(original["run_id"])
    if pending:
        monkeypatch.setattr(
            setup.bridge.orchestrator, "_execute_step", lambda *args, **kwargs: None
        )
    result = execute_authorized_compensation(
        setup.bridge.orchestrator,
        child,
        "customers",
        "query",
        {"keyword": "readback"},
        runtime_context=child.metadata["runtime_context"],
    )
    # A non-failed original task cannot admit a new undo, so the completed
    # receipt keeps its original independently verified status.
    assert result["success"] is False
    assert result["error_code"] == "compensation_parent_not_failed"
    receipt = setup.bridge.invoke(setup.grant.mcp_token, "task_evidence", {"call_id": "original"})
    assert receipt["verified"] is True and receipt["success"] is True
    assert receipt["status"] == "completed"
    assert setup.store.repository.get(setup.run.run_id).status == "running"


def test_admitted_compensation_survives_revision_and_original_dispatcher_resume(
    bridge_setup, monkeypatch
):
    setup = bridge_setup
    child, arguments, dispatched, _ = _failed_native_child(setup, monkeypatch)
    execute_authorized_compensation(
        setup.bridge.orchestrator,
        child,
        "customers",
        "query",
        {"keyword": "readback"},
        runtime_context=child.metadata["runtime_context"],
    )
    original_calls = [
        call.to_dict() for call in setup.store.repository.get(child.run_id).tool_calls
    ]
    submitted = setup.bridge.invoke(setup.grant.mcp_token, "revise_task_plan", arguments)
    assert submitted["revision_committed"] is True
    resumed = setup.bridge.orchestrator.execute_dispatched_run(child.run_id)
    assert resumed.status == "completed", resumed.to_dict()
    assert dispatched == ["unavailable", "readback", "lookup", "refine"]
    assert [call.to_dict() for call in resumed.tool_calls[:2]] == original_calls
    receipt = setup.bridge.invoke(setup.grant.mcp_token, "task_evidence", {"call_id": "original"})
    assert len(receipt["tool_calls"]) == 4
    # The normal plan can continue, but a merely contract-checked compensation
    # read is not independent proof of a completed undo or of the original goal.
    assert receipt["verified"] is False and receipt["success"] is False
    assert setup.store.repository.get(setup.run.run_id).status == "running"

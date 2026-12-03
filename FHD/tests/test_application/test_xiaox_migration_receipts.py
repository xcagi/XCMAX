"""Original operation evidence survives execution handoff without granting authority."""

from __future__ import annotations

import copy

import pytest

from app.application.agent_orchestrator.run_models import ToolCall
from app.infrastructure.xiaox.binding import XiaoxBindingError
from tests.test_application.test_xiaox_tools import _invoke, official_customers_output
from tests.test_application.test_xiaox_tools import bridge_setup as bridge_setup
from tests.test_application.test_xiaox_tools import trusted_actor as trusted_actor


def _waiting_write(state):
    state.store.update(
        state.run.run_id,
        lambda run, _metadata: run.metadata.update(ai_cost_budget_units=10),
    )
    return _invoke(
        state.bridge,
        state.grant.mcp_token,
        "execute_action",
        {
            "call_id": "original-write",
            "tool_id": "customers",
            "action": "create",
            "params": {"unit_name": "handoff-fixture"},
        },
    )


@pytest.mark.parametrize("change", ["params", "node_id", "depends_on", "extra_node"])
def test_unknown_receipt_still_requires_original_operation_binding(bridge_setup, change):
    state = bridge_setup
    receipt = _waiting_write(state)
    child = state.store.repository.get(receipt["run_id"])
    node = child.metadata["plan"]["nodes"][0]
    if change == "params":
        node["params"] = child.steps[0].params = {"unit_name": "different-operation"}
    elif change == "node_id":
        child.steps[0].node_id = "different-node"
    elif change == "depends_on":
        child.steps[0].depends_on = ["unbound-prerequisite"]
    else:
        child.metadata["plan"]["nodes"].append(copy.deepcopy(node))
    child.metadata.update(non_retryable=True, recovery={"state": "manual_reconciliation_required"})
    state.store.repository.save(child)
    before = state.store.get(state.run.run_id).run.to_dict()

    with pytest.raises(XiaoxBindingError) as error:
        state.store.receipt_snapshot(state.run.run_id)

    assert error.value.code == "evidence_mismatch"
    assert state.store.get(state.run.run_id).run.to_dict() == before
    assert state.store.repository.get(child.run_id).to_dict() == child.to_dict()


@pytest.mark.parametrize("record_status", ["running", "failed"])
def test_cancelled_write_with_missing_effect_ack_keeps_original_reservation(
    bridge_setup, record_status
):
    state = bridge_setup
    receipt = _waiting_write(state)
    child = state.store.repository.get(receipt["run_id"])
    # A persisted dispatched attempt plus a cancellation is not a no-effect
    # receipt, even when an older snapshot lacks explicit reconciliation flags.
    step = child.steps[0]
    step.status = record_status
    child.tool_calls.append(
        ToolCall(
            step.step_id,
            step.node_id,
            step.tool_id,
            step.action,
            params=copy.deepcopy(step.params),
            status=record_status,
            output={},
            metadata={"verification_contract": {"read_only": False}},
        )
    )
    child.status = "cancelled"
    state.store.repository.save(child)
    state.store.close(state.run.run_id, "interrupted")
    before = state.store.get(state.run.run_id)
    snapshot = state.store.receipt_snapshot(state.run.run_id)[0]

    assert snapshot["receipt"]["status"] == "unknown"
    assert snapshot["receipt"]["reconciliation_required"] is True
    assert snapshot["receipt"]["retryable"] is False
    current = state.store.get(state.run.run_id)
    assert current.run.metadata["reserved_cost_units"] == before.run.metadata["reserved_cost_units"]
    assert snapshot["reservation_state"] == "held"
    assert current.run.metadata["non_retryable"] is True
    assert current.run.metadata["recovery"]["state"] == "manual_reconciliation_required"
    assert current.metadata["generation"] == before.metadata["generation"]
    assert current.metadata["revoked"] is True
    assert current.metadata["coordinator_active"] is False
    assert current.metadata["token_hashes"] == {}
    assert state.store.repository.get(child.run_id).to_dict() == child.to_dict()


def test_cancellation_before_dispatch_can_settle_without_claiming_an_effect(bridge_setup):
    state = bridge_setup
    receipt = _waiting_write(state)
    child = state.store.repository.get(receipt["run_id"])
    state.bridge.orchestrator._mark_controlled(child, "cancel", requested_by=child.user_id)
    state.store.repository.save(child)

    snapshot = state.store.receipt_snapshot(state.run.run_id)[0]

    assert snapshot["receipt"]["status"] == "cancelled"
    assert snapshot["receipt"]["tool_calls"] == []
    assert snapshot["receipt"]["reconciliation_required"] is False
    assert snapshot["reservation_state"] == "settled"
    assert state.store.get(state.run.run_id).run.metadata["reserved_cost_units"] == 0


def test_revoked_coordinator_can_record_original_late_fact_without_regaining_authority(
    bridge_setup, monkeypatch
):
    state = bridge_setup
    dispatched = []

    def read(tool, action, params):
        dispatched.append((tool, action, params))
        return official_customers_output(state.actor, params["keyword"])

    monkeypatch.setattr(
        "app.application.facades.tools_facade.execute_registered_workflow_tool", read
    )
    receipt = _invoke(
        state.bridge,
        state.grant.mcp_token,
        "execute_action",
        {
            "call_id": "original-read",
            "tool_id": "customers",
            "action": "query",
            "params": {"keyword": "lookup"},
        },
    )
    assert receipt["verified"] is True
    # The tool response adds current SDK feedback; late-fact recovery preserves
    # the original SQL operation receipt, not that ephemeral presentation.
    original_receipt = copy.deepcopy(
        state.store.get(state.run.run_id).metadata["calls"]["original-read"]["receipt"]
    )
    assert receipt == {**original_receipt, "feedback": receipt["feedback"]}
    receipt = original_receipt
    child = state.store.repository.get(receipt["run_id"]).to_dict()

    def lost_ack(run, metadata):
        call = metadata["calls"]["original-read"]
        call.update(state="running", reservation_units=10, reservation_state="held")
        call["receipt"] = {**receipt, "status": "running", "verified": False, "success": False}
        run.metadata["reserved_cost_units"] = 10

    state.store.update(state.run.run_id, lost_ack)
    state.store.close(state.run.run_id, "interrupted")
    before = state.store.get(state.run.run_id)
    snapshot = state.store.receipt_snapshot(state.run.run_id)[0]
    current = state.store.get(state.run.run_id)

    assert snapshot["receipt"] == receipt
    assert snapshot["reservation_state"] == "settled"
    assert current.run.metadata["reserved_cost_units"] == 0
    assert current.metadata["generation"] == before.metadata["generation"]
    assert current.metadata["revoked"] and not current.metadata["coordinator_active"]
    assert current.metadata["token_hashes"] == {}
    assert current.run.status == before.run.status
    assert state.store.receipt_snapshot(state.run.run_id)[0] == snapshot
    with pytest.raises(XiaoxBindingError):
        state.bridge.invoke(state.grant.mcp_token, "task_evidence", {"call_id": "original-read"})
    assert len(dispatched) == 1
    assert state.store.repository.get(receipt["run_id"]).to_dict() == child

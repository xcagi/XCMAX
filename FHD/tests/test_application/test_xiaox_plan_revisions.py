"""Original MCP -> SQL CAS -> original dispatcher -> LangGraph revision contracts."""

from __future__ import annotations

import copy
from types import SimpleNamespace

import pytest

from app.application.agent_orchestrator.orchestrator import AgentOrchestrator
from app.application.agent_orchestrator.run_models import active_plan_steps
from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
from app.infrastructure.xiaox.binding import XiaoxBindingError, XiaoxBindingStore
from app.infrastructure.xiaox.tools import XiaoxToolBridge
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.test_application.test_xiaox_tools import _invoke
from tests.test_application.test_xiaox_tools import bridge_setup as bridge_setup


def _failed_native_child(setup, monkeypatch):
    dispatched = []

    def dispatch(tool, action, params):
        keyword = params.get("keyword", "")
        dispatched.append(keyword)
        if keyword == "unavailable":
            return {
                "success": False,
                "error_code": "business_rule",
                "message": "source unavailable",
                "execution": {"outcome": "not_executed", "committed": False, "effect": "none"},
            }
        return {"success": True, "data": [{"unit_name": keyword}]}

    monkeypatch.setattr(
        "app.application.facades.tools_facade.execute_registered_workflow_tool", dispatch
    )
    notifications = []
    monkeypatch.setattr(
        "app.application.agent_orchestrator.task_dispatcher.get_agent_task_dispatcher",
        lambda: SimpleNamespace(notify=lambda: notifications.append(True)),
    )
    result = _invoke(
        setup.bridge,
        setup.grant.mcp_token,
        "execute_action",
        {
            "tool_id": "customers",
            "action": "query",
            "params": {"keyword": "unavailable"},
            "call_id": "original",
        },
    )
    assert result["status"] == "failed", result
    context = setup.bridge.invoke(
        setup.grant.mcp_token, "task_recovery_context", {"call_id": "original"}
    )
    spec = setup.bridge.invoke(
        setup.grant.mcp_token,
        "capability_describe",
        {
            "tool_id": "customers",
            "action": "query",
        },
    )["capability"]
    child = setup.store.repository.get(result["run_id"])
    contract = child.metadata["plan"]["metadata"]["node_contracts"]["action"]
    revision = {
        "base_version": 0,
        "goal_digest": context["recovery"]["goal_digest"],
        "reason": "Use two independently verifiable available queries for the remaining goal",
        "replacements": {"action": ["lookup", "refine"]},
        "output_sources": {"action": "refine"},
        "nodes": [
            {
                "node_id": name,
                "tool_id": "customers",
                "action": "query",
                "params": {"keyword": "{{lookup.data[0].unit_name}}" if name == "refine" else name},
                "risk": spec["risk"],
                "idempotent": spec["idempotent"],
                "depends_on": ["lookup"] if name == "refine" else [],
            }
            for name in ("lookup", "refine")
        ],
        "contracts": {name: copy.deepcopy(contract) for name in ("lookup", "refine")},
    }
    return (
        child,
        {
            "call_id": "original",
            "attempt_id": "alternative-1",
            "revision": revision,
            "schema_digests": dict.fromkeys(("lookup", "refine"), spec["schema_digest"]),
        },
        dispatched,
        notifications,
    )


def test_native_failure_is_replaced_under_original_run_and_reopened_sql(bridge_setup, monkeypatch):
    setup = bridge_setup
    child, args, dispatched, notifications = _failed_native_child(setup, monkeypatch)
    original_call = child.tool_calls[0].to_dict()
    result = setup.bridge.invoke(setup.grant.mcp_token, "revise_task_plan", args)
    assert result["revision_committed"] is True and result["verified"] is False
    assert result["run_id"] == child.run_id
    assert result["receipt"]["status"] == "queued"
    assert dispatched == ["unavailable"] and notifications == [True]
    fresh = SQLAlchemyAgentRunRepository(session_factory=setup.actor.factory, auto_create=False)
    restored = fresh.get(child.run_id)
    assert restored.metadata["runtime_context"]["parent_run_id"] == setup.run.run_id
    assert restored.tool_calls[0].to_dict() == original_call
    assert [step.node_id for step in active_plan_steps(restored)] == ["lookup", "refine"]
    assert restored.metadata["plan_revision"]["version"] == 1
    # Execute via the original public dispatch boundary after storage reopen.
    continued = AgentOrchestrator(
        repository=fresh, tool_executor=setup.bridge.orchestrator._tool_executor
    ).execute_dispatched_run(child.run_id)
    assert continued.status == "completed", continued.to_dict()
    assert dispatched == ["unavailable", "lookup", "lookup"]
    bridge = XiaoxToolBridge(XiaoxBindingStore(fresh), AgentOrchestrator(repository=fresh))
    receipt = bridge.invoke(setup.grant.mcp_token, "task_evidence", {"call_id": "original"})
    assert receipt["success"] is receipt["verified"] is True
    assert receipt["plan_revision"]["version"] == 1
    assert len(receipt["tool_calls"]) == 3
    assert fresh.get(child.run_id).tool_calls[0].to_dict() == original_call
    # Lost submission ACK returns the same revision; there is no third query.
    replay = bridge.invoke(setup.grant.mcp_token, "revise_task_plan", args)
    assert replay["replayed"] is True and replay["plan_version"] == 1
    assert dispatched == ["unavailable", "lookup", "lookup"]
    # Child verification never completes the original parent's business goal.
    assert fresh.get(setup.run.run_id).status == "running"


@pytest.mark.parametrize(
    "tamper,code",
    [
        ("schema", "schema_changed"),
        ("goal", "goal_changed"),
        ("authority", "identity_override"),
        ("output", "incompatible_output"),
    ],
)
def test_rejected_alternatives_do_not_execute_or_reset_attempts(
    bridge_setup, monkeypatch, tamper, code
):
    setup = bridge_setup
    child, args, dispatched, notifications = _failed_native_child(setup, monkeypatch)
    if tamper == "schema":
        args["schema_digests"]["lookup"] = "0" * 64
    elif tamper == "goal":
        args["revision"]["goal_digest"] = "0" * 64
    elif tamper == "authority":
        args["revision"]["nodes"][0]["params"]["tenant_id"] = 999
    else:
        args["revision"]["contracts"]["refine"]["output_schema"] = {"type": "string"}
    with pytest.raises(XiaoxBindingError) as error:
        setup.bridge.invoke(setup.grant.mcp_token, "revise_task_plan", args)
    assert error.value.code == code
    saved = setup.store.repository.get(child.run_id)
    assert saved.metadata["plan"] == child.metadata["plan"]
    assert saved.metadata["plan_revision"]["version"] == 0
    assert len(saved.metadata["plan_revision"]["attempts"]) == 1
    assert dispatched == ["unavailable"] and notifications == []


def test_revoked_parent_cannot_publish_an_alternative(bridge_setup, monkeypatch):
    setup = bridge_setup
    child, args, dispatched, notifications = _failed_native_child(setup, monkeypatch)
    setup.store.close(setup.run.run_id, reason="cancelled")
    with pytest.raises(XiaoxBindingError):
        setup.bridge.invoke(setup.grant.mcp_token, "revise_task_plan", args)
    assert setup.store.repository.get(child.run_id).metadata.get("plan_revision") is None
    assert dispatched == ["unavailable"] and notifications == []


@pytest.mark.parametrize("estimate,accepted", [(5, True), (90, False)])
def test_revision_preserves_parent_spend_and_tightens_original_child_budget(
    bridge_setup, monkeypatch, estimate, accepted
):
    import time

    from app.application.agent_orchestrator.budget import apply_ai_budget_metadata

    setup = bridge_setup
    parent = setup.store.repository.get(setup.run.run_id)
    apply_ai_budget_metadata(parent, {"ai_cost_budget_units": 100})
    setup.store.repository.save(parent)
    child, args, dispatched, notifications = _failed_native_child(setup, monkeypatch)
    original_child_limit = child.metadata["ai_cost_budget_units"]
    parent = setup.store.repository.get(setup.run.run_id)
    original_deadline = time.time() + 300
    parent.metadata["xiaox_runtime"]["execution_deadline_at"] = original_deadline
    # Represent settled model work charged while the original decision owner
    # prepares its replacement. That spend cannot be reset with a fresh graph.
    parent.metadata["ai_cost_units_total"] += 30
    apply_ai_budget_metadata(parent)
    setup.store.repository.save(parent)
    args["revision"]["estimated_cost_units"] = estimate
    if not accepted:
        with pytest.raises(XiaoxBindingError) as error:
            setup.bridge.invoke(setup.grant.mcp_token, "revise_task_plan", args)
        assert error.value.code == "budget_exceeded"
        assert notifications == []
        assert setup.store.repository.get(child.run_id).metadata["plan_revision"]["version"] == 0
    else:
        result = setup.bridge.invoke(setup.grant.mcp_token, "revise_task_plan", args)
        assert result["revision_committed"] is True
        revised = setup.store.repository.get(child.run_id)
        current = setup.store.repository.get(setup.run.run_id)
        reservation = current.metadata["xiaox_runtime"]["calls"]["original"]["reservation_units"]
        assert revised.metadata["ai_cost_budget_remaining_units"] == reservation
        assert revised.metadata["ai_cost_budget_units"] == original_child_limit - 30
        assert current.metadata["ai_cost_units_total"] == parent.metadata["ai_cost_units_total"]
        assert current.metadata["ai_cost_budget_units"] == 100
        assert current.metadata["xiaox_runtime"]["execution_deadline_at"] == original_deadline
    assert dispatched == ["unavailable"]


def test_replacement_nodes_retain_original_approval_obligations(bridge_setup, monkeypatch):
    from app.application.agent_orchestrator.business_action_ledger import canonical_hash

    setup = bridge_setup
    child, args, dispatched, _notifications = _failed_native_child(setup, monkeypatch)
    child.metadata["plan"]["metadata"]["approval_required_node_ids"] = ["action"]
    child.metadata["plan_sha256"] = canonical_hash(child.metadata["plan"])
    setup.store.repository.save(child)
    result = setup.bridge.invoke(setup.grant.mcp_token, "revise_task_plan", args)
    assert result["revision_committed"] is True
    setup.bridge.orchestrator.execute_dispatched_run(child.run_id)
    receipt = setup.bridge.invoke(setup.grant.mcp_token, "task_evidence", {"call_id": "original"})
    assert receipt["status"] == "waiting_user" and receipt["pending_approval"] is True
    assert receipt["verified"] is False
    assert dispatched == ["unavailable"]
    assert {step.risk for step in active_plan_steps(setup.store.repository.get(child.run_id))} == {
        "high"
    }

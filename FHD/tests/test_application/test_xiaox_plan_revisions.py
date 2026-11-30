"""Original MCP -> SQL CAS -> original dispatcher -> LangGraph revision contracts."""

from __future__ import annotations

import copy
import time
from types import SimpleNamespace

import pytest

from app.application.agent_orchestrator.orchestrator import AgentOrchestrator
from app.application.agent_orchestrator.run_models import active_plan_steps
from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
from app.infrastructure.xiaox.binding import XiaoxBindingError, XiaoxBindingStore
from app.infrastructure.xiaox.tools import XiaoxToolBridge
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.fixtures.xiaox_goal_review import goal, response, review
from tests.fixtures.xiaox_goal_review import verifier as verifier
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
                "params": {"keyword": name},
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
    assert dispatched == ["unavailable", "lookup", "refine"]
    bridge = XiaoxToolBridge(XiaoxBindingStore(fresh), AgentOrchestrator(repository=fresh))
    receipt = bridge.invoke(setup.grant.mcp_token, "task_evidence", {"call_id": "original"})
    assert receipt["success"] is receipt["verified"] is True
    assert receipt["plan_revision"]["version"] == 1
    assert len(receipt["tool_calls"]) == 3
    assert fresh.get(child.run_id).tool_calls[0].to_dict() == original_call
    # Lost submission ACK returns the same revision; there is no third query.
    replay = bridge.invoke(setup.grant.mcp_token, "revise_task_plan", args)
    assert replay["replayed"] is True and replay["plan_version"] == 1
    assert dispatched == ["unavailable", "lookup", "refine"]
    # Child verification never completes the original parent's business goal.
    assert fresh.get(setup.run.run_id).status == "running"


def test_revised_success_is_usable_by_original_goal_verifier(bridge_setup, monkeypatch):
    from app.domain.task_lifecycle.agent_runtime_results import receipt_verified

    setup = bridge_setup
    child, args, _dispatched, _notifications = _failed_native_child(setup, monkeypatch)
    setup.bridge.invoke(setup.grant.mcp_token, "revise_task_plan", args)
    setup.bridge.orchestrator.execute_dispatched_run(child.run_id)
    [row] = setup.store.receipt_snapshot(setup.run.run_id)
    assert row["receipt"]["verified"] is True
    assert receipt_verified(row), "superseded failure must not poison the active verified graph"
    assert len(setup.store.repository.get(child.run_id).tool_calls) == 3


def test_recursive_replacement_reuses_settled_prefix_and_original_parent(bridge_setup, monkeypatch):
    from app.domain.task_lifecycle.agent_runtime_results import receipt_verified

    setup = bridge_setup
    child, args, dispatched, _notifications = _failed_native_child(setup, monkeypatch)

    def dispatch(tool, action, params):
        keyword = params["keyword"]
        dispatched.append(keyword)
        if keyword == "refine":
            return {
                "success": False,
                "error_code": "business_rule",
                "execution": {"outcome": "not_executed", "committed": False, "effect": "none"},
            }
        return {"success": True, "data": [{"unit_name": keyword}]}

    monkeypatch.setattr(
        "app.application.facades.tools_facade.execute_registered_workflow_tool", dispatch
    )
    setup.bridge.invoke(setup.grant.mcp_token, "revise_task_plan", args)
    first = setup.bridge.orchestrator.execute_dispatched_run(child.run_id)
    assert first.status == "failed"
    frozen = next(call.to_dict() for call in first.tool_calls if call.node_id == "lookup")
    context = setup.bridge.invoke(
        setup.grant.mcp_token, "task_recovery_context", {"call_id": "original"}
    )
    assert context["recovery"]["base_version"] == 1
    # This fixture's read result has a checked output contract, not independent
    # business readback. It is retained without claiming stronger evidence.
    assert frozen["metadata"]["verification"]["status"] == "not_required"
    assert context["recovery"]["verified_results"] == []
    next_args = copy.deepcopy(args)
    next_args["attempt_id"] = "alternative-2"
    proposal = next_args["revision"]
    proposal.update(
        base_version=1, replacements={"refine": ["finish"]}, output_sources={"refine": "finish"}
    )
    proposal["nodes"] = [
        {**proposal["nodes"][1], "node_id": "finish", "params": {"keyword": "finish"}}
    ]
    proposal["contracts"] = {"finish": proposal["contracts"]["refine"]}
    next_args["schema_digests"] = {"finish": args["schema_digests"]["refine"]}
    setup.bridge.invoke(setup.grant.mcp_token, "revise_task_plan", next_args)
    fresh = SQLAlchemyAgentRunRepository(session_factory=setup.actor.factory, auto_create=False)
    resumed = AgentOrchestrator(
        repository=fresh, tool_executor=setup.bridge.orchestrator._tool_executor
    ).execute_dispatched_run(child.run_id)
    assert resumed.status == "completed", resumed.error
    assert dispatched == ["unavailable", "lookup", "refine", "finish"]
    assert next(call.to_dict() for call in resumed.tool_calls if call.node_id == "lookup") == frozen
    assert resumed.metadata["plan_revision"]["version"] == 2
    assert len(resumed.metadata["plan_revision"]["attempts"]) == 2
    [row] = setup.store.receipt_snapshot(setup.run.run_id)
    assert receipt_verified(row)
    assert fresh.get(setup.run.run_id).status == "running"


@pytest.mark.parametrize("goal_status", ["satisfied", "unmet"])
def test_original_goal_review_still_decides_after_revised_graph_completes(
    bridge_setup, monkeypatch, request, goal_status
):
    setup = bridge_setup
    original_deadline = time.time() + 60
    setup.store.update(
        setup.run.run_id,
        lambda _run, metadata: metadata.update(
            deadline_at=original_deadline, execution_deadline_at=original_deadline
        ),
    )
    child, args, _dispatched, _notifications = _failed_native_child(setup, monkeypatch)
    setup.bridge.invoke(setup.grant.mcp_token, "revise_task_plan", args)
    setup.bridge.orchestrator.execute_dispatched_run(child.run_id)
    rows = setup.store.receipt_snapshot(setup.run.run_id)
    assert rows[0]["receipt"]["verified"] is True
    original = setup.store.repository.get(setup.run.run_id)
    assert original.status == "running"
    assert original.metadata["xiaox_runtime"]["deadline_at"] == original_deadline
    # Only the model transport is controlled. The independent goal verifier and
    # its deterministic source/receipt checks consume the real reopened ledger.
    independent = request.getfixturevalue("verifier")
    independent.run.__dict__.update(copy.deepcopy(original.__dict__))
    independent.rows = rows
    independent.output = "已按原目标读取替代来源，等待独立目标验收。"
    independent.replies = [
        response(
            review(
                goal(
                    original.message,
                    kind="read",
                    status=goal_status,
                    evidence_ids=[child.run_id] if goal_status == "satisfied" else [],
                )
            )
        )
    ]
    report = independent.verify()
    assert report["accepted"] is (goal_status == "satisfied"), {
        key: report.get(key) for key in ("status", "error_code", "feedback", "errors")
    }
    status, classified = independent.classify(report)
    assert (status == "completed") is (goal_status == "satisfied")
    assert classified["business_completed"] is (goal_status == "satisfied")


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


@pytest.mark.parametrize("attempt_id", [1, True, ["alternative"], {"attempt": "alternative"}])
def test_revision_attempt_identity_cannot_be_coerced_into_a_new_request(
    bridge_setup, monkeypatch, attempt_id
):
    setup = bridge_setup
    child, args, dispatched, notifications = _failed_native_child(setup, monkeypatch)
    args["attempt_id"] = attempt_id
    with pytest.raises(XiaoxBindingError) as error:
        setup.bridge.invoke(setup.grant.mcp_token, "revise_task_plan", args)
    assert error.value.code == "revision_attempt_invalid"
    saved = setup.store.repository.get(child.run_id)
    assert saved.metadata["plan"] == child.metadata["plan"]
    assert saved.metadata.get("plan_revision") == child.metadata.get("plan_revision")
    assert dispatched == ["unavailable"] and notifications == []


def test_revoked_parent_cannot_publish_an_alternative(bridge_setup, monkeypatch):
    setup = bridge_setup
    child, args, dispatched, notifications = _failed_native_child(setup, monkeypatch)
    setup.store.close(setup.run.run_id, reason="cancelled")
    with pytest.raises(XiaoxBindingError):
        setup.bridge.invoke(setup.grant.mcp_token, "revise_task_plan", args)
    assert setup.store.repository.get(child.run_id).metadata.get("plan_revision") is None
    assert dispatched == ["unavailable"] and notifications == []

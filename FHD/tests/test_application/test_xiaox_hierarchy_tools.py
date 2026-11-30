"""MCP and SQL hierarchy boundaries, without real-model acceptance claims."""

from __future__ import annotations

import copy

import pytest
from jsonschema import Draft202012Validator

from app.infrastructure.xiaox.binding import XiaoxBindingError
from app.infrastructure.xiaox.tools import XiaoxToolBridge, mcp_tool_definitions
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.test_application.test_xiaox_tools import bridge_setup as bridge_setup


def _proposal(setup, **node_fields):
    row = setup.bridge.invoke(
        setup.grant.mcp_token, "capability_describe", {"tool_id": "customers", "action": "query"}
    )["capability"]
    return {
        "expected_version": 0,
        "reason": "One capability resolves the goal",
        "strategy": "direct",
        "nodes": [
            {
                "node_id": "inspect",
                "goal": "Inspect customer records",
                "kind": "atomic",
                "covers": ["original"],
                "capability": {key: row[key] for key in ("tool_id", "action", "schema_digest")},
                **node_fields,
            }
        ],
    }


def test_live_scope_before_plan_commit(bridge_setup):
    setup = bridge_setup
    valid = _proposal(setup)
    for field, value, code in [
        ("schema_digest", "0" * 64, "schema_changed"),
        ("tool_id", "unregistered", "permission_denied"),
    ]:
        invalid = copy.deepcopy(valid)
        invalid["nodes"][0]["capability"][field] = value
        with pytest.raises(XiaoxBindingError) as error:
            setup.bridge.invoke(setup.grant.mcp_token, "task_plan_revise", invalid)
        assert error.value.code == code
    assert "runtime_hierarchy" not in setup.store.get(setup.run.run_id).run.metadata
    result = setup.bridge.invoke(setup.grant.mcp_token, "task_plan_revise", valid)
    assert result["success"] and not result["verified"] and result["planning_only"]
    assert result["hierarchy"]["version"] == 1 and not result["hierarchy"]["completed"]


def test_unbound_action_cannot_bypass_plan(bridge_setup):
    setup = bridge_setup
    proposal = _proposal(setup)
    setup.bridge.invoke(setup.grant.mcp_token, "task_plan_revise", proposal)
    args = {**proposal["nodes"][0]["capability"], "call_id": "bypass", "params": {}}
    with pytest.raises(XiaoxBindingError):
        setup.bridge.invoke(setup.grant.mcp_token, "execute_action", args)
    assert setup.store.get(setup.run.run_id).metadata["calls"] == {}
    assert len(setup.store.repository.list_recent()) == 1


def test_scoped_paging_does_not_dispatch(bridge_setup, monkeypatch):
    setup = bridge_setup
    proposal = _proposal(setup)
    template = proposal["nodes"][0]
    proposal["nodes"] = [
        {**template, "node_id": f"q{i}", "goal": f"Inspect condition {i}"} for i in range(5)
    ]
    setup.bridge.invoke(setup.grant.mcp_token, "task_plan_revise", proposal)
    calls = []
    monkeypatch.setattr(setup.bridge.orchestrator, "execute_dispatched_run", calls.append)
    seen, offset, digests = set(), 0, set()
    while offset is not None:
        page = setup.bridge.invoke(
            setup.grant.mcp_token, "task_plan_read", {"offset": offset, "limit": 2}
        )["hierarchy"]
        seen.update(page["nodes"])
        digests.add(page["digest"])
        offset = page["next_offset"]
    assert seen == {"root", *(f"q{i}" for i in range(5))}
    assert len(digests) == 1 and calls == []
    for args in ({"run_id": "another-owner"}, {"limit": True}):
        with pytest.raises(XiaoxBindingError):
            setup.bridge.invoke(setup.grant.mcp_token, "task_plan_read", args)


def test_context_narrowing_retains_authority(bridge_setup):
    setup = bridge_setup

    def populate(run, _metadata):
        run.metadata["runtime_context"].update(
            task_facts={"customer": "needed"},
            knowledge_context={"other": "private"},
            chat_approval_mode="manual",
        )

    setup.store.update(setup.run.run_id, populate)
    proposal = _proposal(setup, context_keys=["task_facts"])
    setup.bridge.invoke(setup.grant.mcp_token, "task_plan_revise", proposal)
    current = setup.store.get(setup.run.run_id)
    call, created = setup.store.claim_call(
        setup.run.run_id,
        "bound",
        **proposal["nodes"][0]["capability"],
        params={},
        read_only=True,
        generation=current.metadata["generation"],
        goal_node_id="inspect",
    )
    context = XiaoxToolBridge._child_context(current, call)
    assert created and context["task_facts"] == {"customer": "needed"}
    assert "knowledge_context" not in context
    for key in ("tenant_id", "user_id", "_actor_authorization", "chat_approval_mode"):
        assert context[key] == current.context[key]
    assert context["goal_node_id"] == "inspect"
    assert context["hierarchy_parent_node_id"] == "root" and context["hierarchy_plan_version"] == 1


@pytest.mark.parametrize(
    "name", ["execute_employee", "execute_excel_read", "execute_excel_structure"]
)
def test_alias_keeps_goal_identity_out_of_business_params(bridge_setup, monkeypatch, name):
    setup, captured = bridge_setup, []

    def execute(_binding, args):
        captured.append(args)
        return {"success": False, "verified": False, "status": "not_started"}

    monkeypatch.setattr(setup.bridge, "_execute", execute)
    setup.bridge.invoke(
        setup.grant.mcp_token,
        name,
        {"call_id": "a", "schema_digest": "f" * 64, "goal_node_id": "inspect", "input": {}},
    )
    assert captured[0]["goal_node_id"] == "inspect" and "goal_node_id" not in captured[0]["params"]


def test_strict_schema_allows_one_node_and_rejects_authority_flags():
    tools = {tool.name: tool for tool in mcp_tool_definitions([("customers", "query")])}
    validator = Draft202012Validator(tools["task_plan_revise"].input_schema)
    proposal = {
        "expected_version": 0,
        "reason": "Refine one goal",
        "nodes": [
            {
                "node_id": "discover",
                "goal": "Check requirements",
                "kind": "composite",
                "covers": ["original"],
            }
        ],
    }
    assert not list(validator.iter_errors(proposal))
    assert list(validator.iter_errors({**proposal, "approved": True}))
    assert "goal_node_id" in tools["execute_action"].input_schema["properties"]


def test_strategy_advice_keeps_failure_unverified_and_scope_private(bridge_setup):
    from app.infrastructure.xiaox.hierarchy_tools import _hierarchy_strategy_history

    setup = bridge_setup
    setup.bridge.invoke(setup.grant.mcp_token, "task_plan_revise", _proposal(setup))
    prior = setup.store.repository.get(setup.run.run_id)
    prior.status = "failed"
    setup.store.repository.save(prior)
    current = copy.deepcopy(setup.store.get(setup.run.run_id))
    current.run.run_id = "current-task"
    history = _hierarchy_strategy_history(setup.bridge, current)
    assert len(history) == 1 and history[0]["outcome"] == "unverified"
    assert "original_goal" not in history[0] and "nodes" not in history[0]
    current.run.metadata["runtime_context"]["tenant_id"] = "other-tenant"
    assert _hierarchy_strategy_history(setup.bridge, current) == []

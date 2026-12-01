"""MCP and SQL hierarchy boundaries, without real-model acceptance claims."""

from __future__ import annotations

import copy
import time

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


def test_original_obligations_are_read_back_before_declaring_local_acceptance(bridge_setup):
    setup = bridge_setup
    before = setup.store.get(setup.run.run_id).run
    original = copy.deepcopy(before.metadata["runtime_goal_contract"]["obligations"]["goals"])
    read = setup.bridge.invoke(setup.grant.mcp_token, "task_plan_read", {})
    assert read["original_obligations"] == original
    assert read["original_obligations_status"] == "frozen"
    assert all(row["acceptance"] and row["source_id"] for row in read["original_obligations"])
    proposal = _proposal(setup)
    proposal["requirements"] = [
        {"requirement_id": row["goal_id"], "source": row["source"]} for row in original
    ]
    proposal["nodes"][0]["covers"] = [row["goal_id"] for row in original]
    setup.bridge.invoke(setup.grant.mcp_token, "task_plan_revise", proposal)
    after = setup.store.get(setup.run.run_id).run
    decision = after.metadata["replanning_decisions"][-1]
    assert decision["local_contract"]["status"] == "available"
    assert decision["local_contract"]["goal_ids"] == sorted(row["goal_id"] for row in original)
    assert after.metadata["xiaox_runtime"]["calls"] == {}
    assert not after.metadata.get("replanning_local_outcomes")
    assert after.metadata["runtime_goal_contract"] == before.metadata["runtime_goal_contract"]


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


def test_unverified_plan_history_cannot_bypass_original_run_scope(bridge_setup):
    from app.infrastructure.xiaox.hierarchy_tools import _hierarchy_strategy_history

    setup = bridge_setup
    setup.bridge.invoke(setup.grant.mcp_token, "task_plan_revise", _proposal(setup))
    history, status = _hierarchy_strategy_history(setup.bridge, setup.store.get(setup.run.run_id))
    assert history == [] and status["count"] == 0
    prior = setup.store.repository.get(setup.run.run_id)
    prior.status = "failed"
    setup.store.repository.save(prior)
    current = copy.deepcopy(setup.store.get(setup.run.run_id))
    current.run.run_id = "current-task"
    with pytest.raises(XiaoxBindingError) as error:
        _hierarchy_strategy_history(setup.bridge, current)
    assert error.value.code == "binding_missing"


def test_native_history_reports_readback_failure_without_publishing_untrusted_advice(
    bridge_setup, monkeypatch
):
    setup = bridge_setup
    setup.bridge.invoke(setup.grant.mcp_token, "task_plan_revise", _proposal(setup))
    setup.store.update(
        setup.run.run_id, lambda _run, metadata: metadata.update(deadline_at=time.time() + 10)
    )
    monkeypatch.setattr(setup.bridge, "visible_actions", lambda *_: [])

    def unavailable(**_):
        raise TypeError("private evidence must stay in original SQL")

    monkeypatch.setattr("app.application.neuro_learning.recall_replanning_experiences", unavailable)
    result = setup.bridge.invoke(setup.grant.mcp_token, "task_plan_read", {})
    assert result["strategy_history"] == []
    assert result["strategy_history_recall"] == {
        "status": "BLOCKED",
        "reason": "TypeError",
        "count": 0,
    }


def test_native_history_current_action_change_withholds_the_old_scope(bridge_setup, monkeypatch):
    from types import SimpleNamespace

    from app.infrastructure.xiaox.hierarchy_tools import _hierarchy_strategy_history

    setup = bridge_setup
    setup.store.update(
        setup.run.run_id, lambda _run, metadata: metadata.update(deadline_at=time.time() + 10)
    )
    current = setup.store.get(setup.run.run_id)
    calls = []

    def actions(*_):
        calls.append(True)
        return [SimpleNamespace(tool_id="customers", action="query")] if len(calls) == 1 else []

    monkeypatch.setattr(setup.bridge, "visible_actions", actions)
    monkeypatch.setattr(
        "app.application.neuro_learning.recall_replanning_experiences",
        lambda **_: [{"source_event_id": "withheld"}],
    )
    history, status = _hierarchy_strategy_history(setup.bridge, current)
    assert history == [] and status["reason"] == "current_action_scope_changed"


def test_native_plan_reads_pin_approved_critic_and_honor_revocation(bridge_setup, monkeypatch):
    from app.domain.task_lifecycle.replanning import FEATURE_SCHEMA, STRATEGIES

    setup, seen = bridge_setup, []
    active = "original"
    revoked = False

    def predict(features, *, scope, policy_version=None):
        seen.append((scope, policy_version))
        assert len(features) == 16
        if revoked:
            return None
        version = policy_version or active
        return {
            "purpose": "replanning",
            "feature_schema": FEATURE_SCHEMA,
            "policy_version": version,
            "weights_sha256": "a" * 64 if version == "original" else "b" * 64,
            "outcome_predictions": dict.fromkeys(STRATEGIES, 0.5),
            "behavior_probability": None,
            "evidence_level": "MODEL_ASSERTION",
        }

    monkeypatch.setattr("app.neuro_bus.routing.policy_nn.predict_replanning_outcomes", predict)
    first = setup.bridge.invoke(setup.grant.mcp_token, "task_plan_read", {})["strategy_advice"]
    assert first["status"] == "ADVISORY" and first["permission_granted"] is False
    active = "replacement"
    again = setup.bridge.invoke(setup.grant.mcp_token, "task_plan_read", {})["strategy_advice"]
    assert again["policy_version"] == first["policy_version"] == "original"
    assert again["pin_sha256"] == first["pin_sha256"]
    revoked = True
    blocked = setup.bridge.invoke(setup.grant.mcp_token, "task_plan_read", {})["strategy_advice"]
    assert blocked["status"] == "BLOCKED" and "outcome_predictions" not in blocked
    assert len({scope for scope, _ in seen}) == 1
    assert setup.store.get(setup.run.run_id).metadata["calls"] == {}


def test_absent_critic_stays_disabled_for_inflight_plan(bridge_setup, monkeypatch):
    setup = bridge_setup
    monkeypatch.setattr(
        "app.neuro_bus.routing.policy_nn.predict_replanning_outcomes",
        lambda *_args, **_kwargs: None,
    )
    first = setup.bridge.invoke(setup.grant.mcp_token, "task_plan_read", {})["strategy_advice"]
    assert first["status"] == "UNAVAILABLE"

    def unexpected(*_args, **_kwargs):
        raise AssertionError("a rollout must not change the in-flight absence pin")

    monkeypatch.setattr("app.neuro_bus.routing.policy_nn.predict_replanning_outcomes", unexpected)
    assert (
        setup.bridge.invoke(setup.grant.mcp_token, "task_plan_read", {})["strategy_advice"] == first
    )


@pytest.mark.parametrize("approved", [True, False])
def test_first_direct_revision_pins_critic_before_original_decision(
    bridge_setup, monkeypatch, approved
):
    from app.domain.task_lifecycle.replanning import (
        CRITIC_KEY,
        DECISIONS_KEY,
        FEATURE_SCHEMA,
        STRATEGIES,
    )

    setup = bridge_setup
    identity = {
        "purpose": "replanning",
        "feature_schema": FEATURE_SCHEMA,
        "policy_version": "original",
        "weights_sha256": "a" * 64,
    }

    def predict(_features, *, scope, policy_version=None):
        assert scope and policy_version in {None, "original"}
        return (
            {
                **identity,
                "outcome_predictions": dict.fromkeys(STRATEGIES, 0.5),
                "behavior_probability": None,
                "evidence_level": "MODEL_ASSERTION",
            }
            if approved
            else None
        )

    monkeypatch.setattr("app.neuro_bus.routing.policy_nn.predict_replanning_outcomes", predict)
    result = setup.bridge.invoke(setup.grant.mcp_token, "task_plan_revise", _proposal(setup))
    run = setup.store.get(setup.run.run_id).run
    pin, decision = run.metadata[CRITIC_KEY], run.metadata[DECISIONS_KEY][0]
    assert pin["identity"] == (identity if approved else None)
    assert decision["critic_pin_sha256"] == pin["sha256"]
    pin_ordinal = next(
        index
        for index, event in enumerate(run.events, 1)
        if event.event_type == "runtime.replanning_critic.pinned"
    )
    assert pin_ordinal < decision["event_sequence"]
    assert result["strategy_advice"]["status"] == ("ADVISORY" if approved else "UNAVAILABLE")

    def revoked(*_args, **_kwargs):
        if not approved:
            raise AssertionError("a previously absent critic must not adopt a new rollout")
        return None

    monkeypatch.setattr("app.neuro_bus.routing.policy_nn.predict_replanning_outcomes", revoked)
    later = setup.bridge.invoke(setup.grant.mcp_token, "task_plan_read", {})["strategy_advice"]
    assert later["status"] == ("BLOCKED" if approved else "UNAVAILABLE")
    assert setup.store.get(setup.run.run_id).run.metadata[CRITIC_KEY] == pin

"""Explicit no-effect repair preserves failed evidence and original task scope."""

from __future__ import annotations

import copy

import pytest

from app.domain.task_lifecycle.hierarchy import (
    HierarchyError,
    HierarchyRevision,
    hierarchy_repair_sources,
    hierarchy_snapshot,
    revise_hierarchy,
    validate_hierarchy_call,
)

GOAL = "Create the original customer and independently inspect its saved record."
CAPABILITY = {"tool_id": "customers", "action": "create", "schema_digest": "a" * 64}


def node(identity, **fields):
    return {
        "node_id": identity,
        "goal": f"Complete original responsibility {identity}",
        "kind": "atomic",
        "covers": ["original"],
        "capability": CAPABILITY,
        **fields,
    }


def revise(previous, nodes, calls=None, **fields):
    return revise_hierarchy(
        previous,
        {
            "expected_version": previous["version"] if previous else 0,
            "reason": "Repair only after the original bound failure proves no effect.",
            "nodes": nodes,
            **fields,
        },
        original_goal=GOAL,
        calls=calls or {},
        allowed_actions=["customers.create", "customers.query"],
        budget_units=50,
    )


def original(**source_fields):
    return revise(
        None,
        [
            node(
                "write",
                budget_units=30,
                allowed_actions=["customers.create"],
                context_keys=["task_facts"],
                exclusive_resources=["customer-record"],
                **source_fields,
            ),
            node("readback", depends_on=["write"], budget_units=20),
        ],
    )


def failed_call(identity="write", version=1):
    return {
        "goal_node_id": identity,
        "hierarchy_plan_version": version,
        "hierarchy_parent_node_id": "root",
        "fingerprint": f"original-parameters-{identity}",
        "tool_id": "customers",
        "action": "create",
        "child_task_id": f"task_{identity}",
        "child_run_id": f"run_{identity}",
        "state": "failed",
        "accounted_cost_units": 10,
        "reservation_units": 0,
        "reservation_state": "settled",
        "receipt": {
            "success": False,
            "verified": False,
            "status": "failed",
            "task_id": f"task_{identity}",
            "run_id": f"run_{identity}",
            "definitive_failure": True,
            "execution": {"outcome": "not_executed", "committed": False, "effect": "none"},
        },
    }


def success_call(identity, version=2):
    call = failed_call(identity, version)
    call["state"] = "completed"
    call["receipt"] = {
        "success": True,
        "verified": True,
        "status": "completed",
        "task_id": call["child_task_id"],
        "run_id": call["child_run_id"],
    }
    return call


def siblings(plan):
    return [
        {key: value for key, value in row.items() if key != "parent_node_id"}
        for row in plan["nodes"].values()
        if row.get("parent_node_id") == "root"
    ]


def repair(plan, calls, *, source="write", target="repair", **target_fields):
    return revise(
        plan,
        [*siblings(plan), node(target, **target_fields)],
        calls,
        replacements={source: target},
    )


def rejects(code, operation):
    with pytest.raises(HierarchyError) as error:
        operation()
    assert error.value.code == code


def test_v1_proposal_omits_empty_extension_and_old_nodes_remain_byte_equivalent():
    previous = original()
    proposal = copy.deepcopy(previous["revisions"][0]["proposal"])
    assert "replacements" not in proposal
    assert HierarchyRevision.model_validate(proposal).model_dump(mode="json") == proposal
    assert (
        HierarchyRevision.model_validate({**proposal, "replacements": {}}).model_dump(mode="json")
        == proposal
    )
    assert "replacements" not in previous
    calls = {"original_call": failed_call()}
    before = copy.deepcopy((previous, calls))
    current = repair(previous, calls)
    assert (previous, calls) == before
    assert all(current["nodes"][key] == value for key, value in previous["nodes"].items())
    assert current["requirements"] == previous["requirements"]
    assert current["original_goal_digest"] == previous["original_goal_digest"]
    assert current["revisions"][:-1] == previous["revisions"]


def test_repair_redirects_dependencies_without_changing_failed_source_fact():
    calls = {"original_call": failed_call()}
    current = repair(original(), calls)
    assert current["replacements"] == {"write": "repair"}
    assert current["execution_dependencies"]["readback"] == ["repair"]
    snapshot = hierarchy_snapshot(current, calls)
    assert snapshot["nodes"]["write"]["state"] == "failed"
    assert snapshot["nodes"]["write"]["replacement_node_id"] == "repair"
    assert snapshot["nodes"]["write"]["resolved_node_id"] == "repair"
    assert snapshot["nodes"]["write"]["effective_state"] == "pending"
    assert snapshot["nodes"]["repair"]["repair_sources"] == ["write"]
    assert snapshot["ready_node_ids"] == ["repair"]
    assert snapshot["active_leaf_node_ids"] == ["readback", "repair"]
    assert snapshot["completed"] is False
    assert snapshot["original_goal_verification_required"] is True
    rejects(
        "hierarchy_replaced_node",
        lambda: validate_hierarchy_call(current, calls, node_id="write", **CAPABILITY),
    )
    rejects(
        "hierarchy_dependency_pending",
        lambda: validate_hierarchy_call(current, calls, node_id="readback", **CAPABILITY),
    )


def test_verified_replacement_unlocks_consumer_but_never_forges_old_success():
    calls = {"original_call": failed_call()}
    current = repair(original(), calls)
    calls["repair_call"] = success_call("repair")
    snapshot = hierarchy_snapshot(current, calls)
    assert snapshot["ready_node_ids"] == ["readback"]
    assert snapshot["nodes"]["write"]["state"] == "failed"
    assert snapshot["nodes"]["write"]["effective_state"] == "verified"
    validate_hierarchy_call(current, calls, node_id="readback", **CAPABILITY)
    calls["consumer_call"] = success_call("readback")
    final = hierarchy_snapshot(current, calls)
    assert final["status"] == "verified" and final["all_business_verified"] is True
    assert final["original_goal_verification_required"] is True
    assert final["nodes"]["write"]["state"] == "failed"
    assert final["nodes"]["write"]["call_ids"] == ["original_call"]


def test_same_goal_and_resource_are_one_active_responsibility_with_original_budget():
    previous = original()
    calls = {"original_call": failed_call()}
    current = repair(previous, calls, goal=previous["nodes"]["write"]["goal"])
    target = current["nodes"]["repair"]
    for field in (
        "covers",
        "budget_units",
        "allowed_actions",
        "context_keys",
        "exclusive_resources",
    ):
        assert target[field] == previous["nodes"]["write"][field]
    resolved = validate_hierarchy_call(current, calls, node_id="repair", **CAPABILITY)
    assert resolved["repair_sources"] == ["write"]
    assert resolved["budget_scope_limits"] == {"repair": 30, "write": 30, "root": 50}
    assert current["nodes"]["write"]["budget_units"] == 30
    assert current["nodes"]["root"]["budget_units"] == 50


def test_replacement_chain_keeps_every_original_budget_scope_and_failure():
    calls = {"original_call": failed_call()}
    first = repair(original(), calls)
    calls["first_repair_call"] = failed_call("repair", 2)
    final = repair(first, calls, source="repair", target="second_repair")
    assert final["replacements"] == {"write": "repair", "repair": "second_repair"}
    assert hierarchy_repair_sources(final, "second_repair") == ["write", "repair"]
    resolved = validate_hierarchy_call(final, calls, node_id="second_repair", **CAPABILITY)
    assert resolved["budget_scope_limits"] == {
        "second_repair": 30,
        "write": 30,
        "repair": 30,
        "root": 50,
    }
    snapshot = hierarchy_snapshot(final, calls)
    assert snapshot["execution_dependencies"]["readback"] == ["second_repair"]
    assert snapshot["ready_node_ids"] == ["second_repair"]
    assert snapshot["nodes"]["write"]["state"] == snapshot["nodes"]["repair"]["state"] == "failed"
    assert snapshot["nodes"]["write"]["resolved_node_id"] == "second_repair"


@pytest.mark.parametrize(
    "change",
    [
        {"state": "running"},
        {"state": "unknown"},
        {"state": "completed"},
        {"state": "cancelled"},
        {"fingerprint": ""},
        {"hierarchy_plan_version": True},
        {"hierarchy_plan_version": 99},
        {"child_task_id": "foreign"},
        {"child_run_id": "foreign"},
        {"tool_id": "other"},
    ],
)
def test_uncertain_active_successful_or_unbound_call_is_not_replaceable(change):
    calls = {"original_call": {**failed_call(), **change}}
    rejects("hierarchy_replacement_unsafe", lambda: repair(original(), calls))


@pytest.mark.parametrize(
    "change",
    [
        {"definitive_failure": False},
        {"definitive_failure": 1},
        {"success": True},
        {"verified": True},
        {"status": "unknown"},
        {"reconciliation_required": True},
        {"outcome_unknown": True},
        {"execution": {}},
        {"execution": {"outcome": "not_executed", "committed": True}},
        {"execution": {"outcome": "not_executed", "committed": False, "effect": "written"}},
        {"artifacts": [{"artifact_id": "effect-already-created"}]},
        {"run_id": "another-run"},
    ],
)
def test_no_effect_proof_must_be_definitive_consistent_and_bound(change):
    call = failed_call()
    call["receipt"].update(change)
    rejects("hierarchy_replacement_unsafe", lambda: repair(original(), {"original_call": call}))


def test_missing_or_conflicting_alias_evidence_cannot_authorize_repair():
    previous, first = original(), failed_call()
    rejects("hierarchy_replacement_unsafe", lambda: repair(previous, {}))
    other = copy.deepcopy(first)
    other["fingerprint"] = "another-operation"
    rejects("hierarchy_replacement_unsafe", lambda: repair(previous, {"a": first, "b": other}))
    current = repair(previous, {"a": first, "b": copy.deepcopy(first)})
    assert (
        hierarchy_snapshot(current, {"a": first, "b": first})["nodes"]["write"]["state"] == "failed"
    )


@pytest.mark.parametrize(
    "change,code",
    [
        (
            {"allowed_actions": ["customers.create", "customers.query"]},
            "hierarchy_permission_expansion",
        ),
        ({"context_keys": ["task_facts", "private_memory"]}, "hierarchy_permission_expansion"),
        ({"budget_units": 31}, "hierarchy_budget_exceeded"),
        ({"kind": "composite", "capability": None}, "hierarchy_replacement_invalid"),
        ({"covers": ["another-requirement"]}, "hierarchy_replacement_invalid"),
    ],
)
def test_repair_cannot_expand_scope_or_drop_original_responsibility(change, code):
    rejects(code, lambda: repair(original(), {"original_call": failed_call()}, **change))


def test_original_source_cannot_be_deleted_or_reinterpreted_and_target_must_be_new():
    previous, calls = original(), {"original_call": failed_call()}
    changed = siblings(previous)
    changed[0]["goal"] = "A different meaning for the original failed call"
    rejects(
        "hierarchy_started_node",
        lambda: revise(
            previous, [*changed, node("repair")], calls, replacements={"write": "repair"}
        ),
    )
    rejects(
        "hierarchy_replacement_invalid",
        lambda: revise(previous, [node("repair")], calls, replacements={"write": "repair"}),
    )
    rejects(
        "hierarchy_replacement_invalid",
        lambda: revise(previous, siblings(previous), calls, replacements={"write": "readback"}),
    )
    current = repair(previous, calls)
    rejects(
        "hierarchy_replacement_invalid",
        lambda: repair(current, calls, source="write", target="different_repair"),
    )


def test_an_issued_consumer_cannot_reinterpret_its_original_dependency():
    calls = {"original_call": failed_call(), "consumer_call": success_call("readback", 1)}
    rejects("hierarchy_started_node", lambda: repair(original(), calls))


def test_source_unknown_after_repair_fails_closed_in_snapshot_and_new_admission():
    calls = {"original_call": failed_call()}
    current = repair(original(), calls)
    calls["original_call"]["receipt"]["reconciliation_required"] = True
    rejects("hierarchy_replacement_unsafe", lambda: hierarchy_snapshot(current, calls))
    rejects(
        "hierarchy_replacement_unsafe",
        lambda: validate_hierarchy_call(current, calls, node_id="repair", **CAPABILITY),
    )


def test_persisted_replacement_cycle_is_rejected_before_snapshot_resolution():
    calls = {"original_call": failed_call()}
    current = repair(original(), calls)
    current["replacements"]["repair"] = "write"
    rejects("hierarchy_replacement_cycle", lambda: hierarchy_snapshot(current, calls))


def test_repair_inherits_original_dependency_before_dispatch():
    previous = revise(
        None,
        [node("observe"), node("write", depends_on=["observe"], budget_units=30)],
    )
    calls = {"original_call": failed_call(), "observation": success_call("observe", 1)}
    current = repair(previous, calls)
    assert current["nodes"]["repair"]["depends_on"] == ["observe"]
    assert current["execution_dependencies"]["repair"] == ["observe"]
    validate_hierarchy_call(current, calls, node_id="repair", **CAPABILITY)

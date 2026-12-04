from __future__ import annotations

import copy

import pytest

from app.domain.task_lifecycle.hierarchy import (
    MAX_DEPTH,
    MAX_REVISIONS,
    HierarchyError,
    HierarchyRevision,
    hierarchy_identity,
    hierarchy_snapshot,
    hierarchy_view,
    revise_hierarchy,
    validate_hierarchy_call,
)

GOAL = "Inspect inventory and prepare the customer report."
CAPABILITY = {"tool_id": "inventory", "action": "read", "schema_digest": "a" * 64}


def node(identity, *, kind="atomic", **extra):
    return {
        "node_id": identity,
        "goal": f"Complete subgoal {identity}",
        "kind": kind,
        "covers": ["original"],
        **({"capability": CAPABILITY} if kind == "atomic" else {}),
        **extra,
    }


def revise(nodes, previous=None, *, parent="root", calls=None, **extra):
    return revise_hierarchy(
        previous,
        {
            "expected_version": previous["version"] if previous else 0,
            "parent_node_id": parent,
            "reason": "Observed current capabilities and requirements.",
            "nodes": nodes,
            **extra,
        },
        original_goal=GOAL,
        calls=calls or {},
    )


def receipt(identity, version=1, **extra):
    task_id, run_id = f"task_{identity}", f"run_{identity}"
    return {
        "goal_node_id": identity,
        "hierarchy_plan_version": version,
        "tool_id": "inventory",
        "action": "read",
        "child_task_id": task_id,
        "child_run_id": run_id,
        "fingerprint": identity,
        "state": "completed",
        "receipt": {
            "status": "completed",
            "success": True,
            "verified": True,
            "task_id": task_id,
            "run_id": run_id,
        },
        **extra,
    }


def assert_error(code, callback):
    with pytest.raises(HierarchyError) as error:
        callback()
    assert error.value.code == code


@pytest.mark.parametrize("count", [1, 2])
def test_model_may_choose_fewer_than_three_children(count):
    plan = revise([node(f"n{i}") for i in range(count)])
    assert len(plan["nodes"]) == count + 1
    assert plan["quality"]["independent_semantic_coverage"] == "unverified"
    assert hierarchy_snapshot(plan, {})["completed"] is False


def test_single_atomic_resolution_can_keep_parent_goal_without_recursive_loop():
    plan = revise([node("direct", goal=GOAL)])
    assert plan["nodes"]["direct"]["kind"] == "atomic"
    assert_error(
        "hierarchy_duplicate_goal", lambda: revise([node("repeat", kind="composite", goal=GOAL)])
    )


@pytest.mark.parametrize(
    "change",
    [
        {"expected_version": True},
        {"expected_version": "0"},
        {"approved": True},
        {"nodes": [{**node("a"), "status": "completed"}]},
        {"nodes": [{**node("a"), "permissions": ["*"]}]},
        {"nodes": [{**node("a"), "budget_units": True}]},
        {"nodes": [{**node("a"), "capability": {**CAPABILITY, "schema_digest": "fake"}}]},
    ],
)
def test_strict_model_contract_rejects_authority_and_status_injection(change):
    values = {"nodes": [node("a")], **change}
    assert_error("hierarchy_invalid", lambda: revise(**values))


def test_three_level_local_refinement_keeps_other_branch_and_original_requirements():
    plan = revise([node("a", kind="composite"), node("b")])
    second = revise([node("a1", kind="composite")], plan, parent="a")
    third = revise([node("leaf")], second, parent="a1")
    assert third["version"] == 3
    assert third["quality"]["maximum_depth"] == 3
    assert third["nodes"]["b"] == plan["nodes"]["b"]
    assert third["original_goal_digest"] == plan["original_goal_digest"]
    assert third["revisions"][:2] == second["revisions"]
    assert len(plan["nodes"]) == 3  # Pure proposals do not mutate the previous SQL snapshot.


def test_empty_patch_cannot_discard_parent_obligation():
    assert_error("hierarchy_coverage_gap", lambda: revise([]))


def test_only_unstarted_branch_can_be_replaced_and_history_keeps_old_proposal():
    plan = revise([node("a"), node("b", kind="composite")])
    changed = revise([node("a"), node("c")], plan, calls={"a": receipt("a")})
    assert "b" not in changed["nodes"]
    assert changed["revisions"][0]["proposal"]["nodes"][1]["node_id"] == "b"
    assert changed["nodes"]["a"] == plan["nodes"]["a"]


@pytest.mark.parametrize("state", ["claimed", "unknown", "completed", "failed", "cancelled"])
def test_claimed_business_node_and_ancestors_are_never_rewritten(state):
    plan = revise([node("parent", kind="composite")])
    plan = revise([node("leaf")], plan, parent="parent")
    calls = {"c": receipt("leaf", 2, state=state)}
    assert_error(
        "hierarchy_started_node",
        lambda: revise([node("replacement")], plan, parent="parent", calls=calls),
    )
    assert_error(
        "hierarchy_started_node",
        lambda: revise(
            [node("parent", kind="composite", goal="A reinterpreted goal")], plan, calls=calls
        ),
    )


def test_stale_version_and_changed_original_goal_cannot_commit():
    plan = revise([node("a")])
    assert_error(
        "hierarchy_version_conflict",
        lambda: revise([node("b")], plan, expected_version=0),
    )
    assert_error(
        "hierarchy_goal_changed",
        lambda: revise_hierarchy(
            plan,
            {"expected_version": 1, "reason": "new objective", "nodes": [node("b")]},
            original_goal="Different objective",
            calls={},
        ),
    )


def test_repeated_plan_with_new_rationale_is_not_progress():
    plan = revise([node("a")])
    assert_error("hierarchy_no_progress", lambda: revise([node("a")], plan, reason="Try it again."))


def test_depth_limit_keeps_original_unexecuted_tree_intact():
    plan = None
    parent = "root"
    for depth in range(1, MAX_DEPTH + 1):
        identity = f"level{depth}"
        plan = revise([node(identity, kind="composite")], plan, parent=parent)
        parent = identity
    assert_error("hierarchy_depth_limit", lambda: revise([node("too_deep")], plan, parent=parent))
    assert plan["quality"]["maximum_depth"] == MAX_DEPTH
    assert not hierarchy_snapshot(plan, {})["completed"]


def test_global_tree_limit_applies_across_all_branches():
    plan = revise([node(f"p{i}", kind="composite") for i in range(4)])
    for i in range(4):
        plan = revise([node(f"n{i}_{j}") for j in range(31)], plan, parent=f"p{i}")
    assert plan["quality"]["node_count"] == 128
    assert_error(
        "hierarchy_node_limit",
        lambda: revise([node(f"n0_{j}") for j in range(32)], plan, parent="p0"),
    )


def test_revision_limit_is_a_block_not_success():
    plan = revise([node("n0")])
    for version in range(1, MAX_REVISIONS):
        plan = revise([node(f"n{version}")], plan)
    assert_error("hierarchy_revision_limit", lambda: revise([node("too_many")], plan))
    assert not hierarchy_snapshot(plan, {})["completed"]


@pytest.mark.parametrize("dependency", ["a", "root", "missing"])
def test_invalid_leaf_dependencies_rejected(dependency):
    assert_error(
        "hierarchy_dependency_invalid", lambda: revise([node("a", depends_on=[dependency])])
    )


def test_parent_tree_and_execution_graph_are_distinct_with_recursive_dependencies():
    plan = revise([node("a", kind="composite"), node("b", depends_on=["a"])])
    plan = revise([node("a1"), node("a2", depends_on=["a1"])], plan, parent="a")
    assert plan["nodes"]["b"]["parent_node_id"] == "root"
    assert plan["execution_dependencies"]["b"] == ["a1", "a2"]
    assert_error(
        "hierarchy_dependency_pending",
        lambda: validate_hierarchy_call(plan, {}, node_id="b", **CAPABILITY),
    )
    calls = {"a1": receipt("a1", 2), "a2": receipt("a2", 2)}
    assert validate_hierarchy_call(plan, calls, node_id="b", **CAPABILITY)["node_id"] == "b"


@pytest.mark.parametrize("state", ["claimed", "completed"])
def test_refining_composite_prerequisite_cannot_rewrite_started_leaf_dependencies(state):
    plan = revise([node("a", kind="composite"), node("b", depends_on=["a"])])
    plan = revise([node("a1")], plan, parent="a")
    calls = {"a1": receipt("a1", 2)}
    expanded = revise([node("a1"), node("a2")], plan, parent="a", calls=calls)
    assert expanded["execution_dependencies"]["b"] == ["a1", "a2"]
    calls["b"] = receipt("b", 2, state=state)
    assert_error(
        "hierarchy_started_node",
        lambda: revise([node("a1"), node("a2")], plan, parent="a", calls=calls),
    )
    assert plan["execution_dependencies"]["b"] == ["a1"] and "a2" not in plan["nodes"]


def test_composite_dependency_expansion_detects_cross_branch_cycle():
    plan = revise([node("a", kind="composite"), node("b", depends_on=["a"])])
    assert_error(
        "hierarchy_dependency_cycle",
        lambda: revise([node("a1", depends_on=["b"])], plan, parent="a"),
    )


def test_node_cannot_move_between_parents_or_become_its_own_child():
    plan = revise([node("a", kind="composite"), node("b")])
    for child in [node("a"), node("b"), node("root")]:
        assert_error("hierarchy_identity_conflict", lambda: revise([child], plan, parent="a"))


@pytest.mark.parametrize("second_goal", ["Complete subgoal a", " COMPLETE SUBGOAL  A "])
def test_exact_and_normalized_redundant_goals_are_rejected(second_goal):
    assert_error(
        "hierarchy_duplicate_goal", lambda: revise([node("a"), node("b", goal=second_goal)])
    )


def test_model_declared_resource_conflict_requires_execution_order():
    nodes = [
        node("a", exclusive_resources=["inventory"]),
        node("b", exclusive_resources=["inventory"]),
    ]
    assert_error("hierarchy_resource_conflict", lambda: revise(nodes))
    nodes[1]["depends_on"] = ["a"]
    assert revise(nodes)["execution_dependencies"]["b"] == ["a"]


def test_quote_bound_frozen_requirements_and_full_declared_coverage():
    requirements = [
        {"requirement_id": "inventory", "source": "Inspect inventory"},
        {"requirement_id": "report", "source": "prepare the customer report"},
    ]
    assert_error(
        "hierarchy_coverage_gap",
        lambda: revise([node("a", covers=["inventory"])], requirements=requirements),
    )
    plan = revise(
        [node("a", covers=["inventory"]), node("b", covers=["report"])], requirements=requirements
    )
    assert plan["requirements_status"] == "model_proposed_not_independently_verified"
    assert_error(
        "hierarchy_requirement_changed",
        lambda: revise([node("c", covers=["inventory"])], plan, requirements=requirements[:1]),
    )
    assert_error(
        "hierarchy_requirement_invalid",
        lambda: revise(
            [node("a")], requirements=[{"requirement_id": "original", "source": "invented"}]
        ),
    )


def test_parent_permission_and_budget_are_upper_bounds_not_new_authority():
    proposal = {"expected_version": 0, "reason": "known scope", "nodes": [node("a")]}
    plan = revise_hierarchy(
        None,
        proposal,
        original_goal=GOAL,
        calls={},
        allowed_actions=["inventory.read"],
        budget_units=9,
    )
    permitted = validate_hierarchy_call(plan, {}, node_id="a", **CAPABILITY)
    assert permitted["allowed_actions"] == ["inventory.read"]
    assert permitted["budget_units"] == 9
    proposal["nodes"] = [node("a", allowed_actions=["inventory.read", "inventory.write"])]
    assert_error(
        "hierarchy_permission_expansion",
        lambda: revise_hierarchy(
            None, proposal, original_goal=GOAL, calls={}, allowed_actions=["inventory.read"]
        ),
    )
    proposal["nodes"] = [node("a", budget_units=5), node("b", budget_units=5)]
    assert_error(
        "hierarchy_budget_exceeded",
        lambda: revise_hierarchy(None, proposal, original_goal=GOAL, calls={}, budget_units=9),
    )


def test_context_scope_cannot_grow_below_parent_and_blocked_parent_stops_child():
    plan = revise(
        [node("a", kind="composite", context_keys=["upload"], blocked_on="missing source")]
    )
    assert_error(
        "hierarchy_permission_expansion",
        lambda: revise([node("a1", context_keys=["upload", "secrets"])], plan, parent="a"),
    )
    plan = revise([node("a1", context_keys=["upload"])], plan, parent="a")
    assert_error(
        "hierarchy_precondition_missing",
        lambda: validate_hierarchy_call(plan, {}, node_id="a1", **CAPABILITY),
    )
    assert not hierarchy_snapshot(plan, {"c": receipt("a1", 2)})["completed"]


def test_atomic_task_needs_real_capability_or_explicit_unmet_condition():
    assert_error("hierarchy_capability_required", lambda: revise([node("a", capability=None)]))
    plan = revise([node("a", capability=None, blocked_on="Need a licensed capability")])
    assert hierarchy_snapshot(plan, {})["nodes"]["a"]["state"] == "blocked"


def test_three_level_completion_requires_every_original_receipt_then_original_goal_review():
    plan = revise([node("a", kind="composite"), node("b")])
    plan = revise([node("a1", kind="composite")], plan, parent="a")
    plan = revise([node("leaf")], plan, parent="a1")
    calls = {"b": receipt("b"), "leaf": receipt("leaf", 3)}
    snapshot = hierarchy_snapshot(plan, calls)
    assert snapshot["completed"] and snapshot["all_business_verified"]
    assert snapshot["nodes"]["a1"]["state"] == "verified"
    assert snapshot["original_goal_verification_required"] is True
    assert not hierarchy_snapshot(plan, {"leaf": calls["leaf"]})["completed"]


@pytest.mark.parametrize(
    "change",
    [
        {"state": "unknown"},
        {"state": "failed"},
        {"state": "claimed"},
        {"state": "verified"},
        {"hierarchy_plan_version": None},
        {"hierarchy_plan_version": 99},
        {"action": "write"},
        {"child_run_id": "unrelated"},
        {"receipt": {"status": "completed", "success": True, "verified": True}},
    ],
)
def test_self_report_unknown_misbound_or_unversioned_receipts_never_complete(change):
    plan = revise([node("a")])
    assert not hierarchy_snapshot(plan, {"c": receipt("a", **change)})["completed"]


def test_matching_aliases_dedupe_but_disagreeing_observations_block():
    plan = revise([node("a")])
    calls = {"c": receipt("a"), "alias": receipt("a")}
    assert hierarchy_snapshot(plan, calls)["completed"]
    calls["alias"]["receipt"]["verified"] = False
    assert not hierarchy_snapshot(plan, calls)["completed"]


def test_completion_digest_changes_with_exact_mapping_or_evidence():
    plan = revise([node("a")])
    calls = {"c": receipt("a")}
    original = hierarchy_identity(plan, calls)
    changed = copy.deepcopy(calls)
    changed["c"]["receipt"]["verified"] = False
    assert hierarchy_identity(plan, changed) != original
    changed = copy.deepcopy(calls)
    changed["c"]["child_task_id"] = "different"
    assert hierarchy_identity(plan, changed) != original


def test_receipt_from_foreign_goal_and_tampered_dependency_snapshot_fail_closed():
    plan = revise([node("a"), node("b", depends_on=["a"])])
    assert_error(
        "hierarchy_evidence_mismatch", lambda: hierarchy_snapshot(plan, {"c": receipt("foreign")})
    )
    plan["execution_dependencies"]["b"] = []
    assert_error("hierarchy_dependency_invalid", lambda: hierarchy_snapshot(plan, {}))


def test_public_schema_no_longer_imposes_three_child_minimum_and_inactive_read_has_limits():
    schema = HierarchyRevision.model_json_schema()
    assert schema["additionalProperties"] is False
    assert schema["properties"]["nodes"].get("minItems", 0) < 3
    snapshot = hierarchy_snapshot(None, {})
    assert snapshot["version"] == 0 and snapshot["nodes"] == {}
    assert snapshot["limits"]["max_depth"] == MAX_DEPTH
    assert snapshot["completed"] is False


def alternative(identity="roll", **changes):
    return {
        "candidate_id": identity,
        "strategy": "rolling",
        "estimated_cost_units": 5,
        "risk": "low",
        "expected_success": 0.9,
        "expected_benefit": 12.0,
        "rationale": "Start with the known inventory tool and refine after observation.",
        **changes,
    }


def test_model_candidate_comparison_is_recorded_as_estimate_without_selecting_for_model():
    candidates = [alternative("direct", strategy="direct", estimated_cost_units=3), alternative()]
    plan = revise(
        [node("a"), node("b")],
        alternatives=candidates,
        selected_candidate_id="roll",
        estimated_direct_cost_units=3,
        estimated_decomposition_cost_units=5,
        benefit_reason="Independent verification reduces business risk.",
    )
    snapshot = hierarchy_snapshot(plan, {})
    assert snapshot["decision"]["selected_candidate_id"] == "roll"
    assert snapshot["decision"]["estimate_status"] == "model_estimates_not_measured"
    assert snapshot["decision"]["alternatives"] == candidates
    assert plan["revisions"][0]["proposal"]["alternatives"] == candidates
    assert snapshot["requirements"][0]["source"] == GOAL


@pytest.mark.parametrize(
    "change",
    [
        {"expected_success": 1.1},
        {"expected_success": -0.1},
        {"expected_success": float("nan")},
        {"expected_benefit": float("inf")},
        {"expected_benefit": -1.0},
        {"estimated_cost_units": True},
    ],
)
def test_invalid_estimates_do_not_enter_durable_plan(change):
    assert_error(
        "hierarchy_invalid",
        lambda: revise(
            [node("a")], alternatives=[alternative(**change)], selected_candidate_id="roll"
        ),
    )


@pytest.mark.parametrize(
    "comparison",
    [
        {"alternatives": [alternative()], "selected_candidate_id": "unknown"},
        {"alternatives": [alternative()]},
        {"selected_candidate_id": "roll"},
        {"alternatives": [alternative(), alternative()], "selected_candidate_id": "roll"},
        {"alternatives": [alternative(strategy="direct")], "selected_candidate_id": "roll"},
    ],
)
def test_candidate_selection_must_reference_unique_matching_proposal(comparison):
    assert_error("hierarchy_candidate_invalid", lambda: revise([node("a")], **comparison))


def test_paginated_model_views_reconstruct_original_tree_and_keep_full_evidence_identity():
    plan = revise([node("a", kind="composite"), node("b", kind="composite")])
    plan = revise([node(f"a{i}") for i in range(10)], plan, parent="a")
    plan = revise([node(f"b{i}") for i in range(10)], plan, parent="b")
    snapshot = hierarchy_snapshot(plan, {})
    reconstructed = {}
    offset = 0
    while offset is not None:
        page = hierarchy_view(snapshot, offset=offset, limit=3)
        assert page["digest"] == snapshot["digest"]
        assert page["completed"] is False
        assert page["truncated"] is True
        assert page["selected_root"]["node_id"] == "root"
        reconstructed.update(page["nodes"])
        offset = page["next_offset"]
    assert reconstructed == snapshot["nodes"]
    subtree = hierarchy_view(snapshot, node_id="a", limit=32)
    assert set(subtree["nodes"]) == {"a", *(f"a{i}" for i in range(10))}
    assert subtree["selected_root"]["parent_node_id"] == "root"
    assert not subtree["truncated"]


@pytest.mark.parametrize(
    "options", [{"offset": -1}, {"offset": True}, {"limit": 0}, {"limit": 33}, {"limit": True}]
)
def test_invalid_tree_page_is_rejected(options):
    assert_error(
        "hierarchy_page_invalid", lambda: hierarchy_view(hierarchy_snapshot(None, {}), **options)
    )


def test_tree_page_cannot_select_foreign_node_and_empty_plan_stays_inactive():
    snapshot = hierarchy_snapshot(None, {})
    assert hierarchy_view(snapshot)["total_nodes"] == 0
    assert_error("hierarchy_node_missing", lambda: hierarchy_view(snapshot, node_id="foreign"))

from __future__ import annotations

import copy
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
from app.domain.task_lifecycle.hierarchy import hierarchy_snapshot
from app.infrastructure.xiaox.binding import XiaoxBindingError, XiaoxBindingStore
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.test_application.test_agent_task_admission import (
    admission_sessions as admission_sessions,
)
from tests.test_application.test_xiaox_binding import make_binding

SCHEMA = "a" * 64


@pytest.fixture
def hierarchy_actor(trusted_actor, admission_sessions):
    """Keep real host authorization while testing the ledger on both SQL backends."""
    from app.db.models.permission import Permission, Role, role_permissions
    from app.db.models.tenant import Tenant
    from app.db.models.user import Session as UserSession
    from app.db.models.user import User

    actor = trusted_actor()
    # Publication locks the original account/session in the ledger transaction.
    # Copy the real fixture's complete authorization rows, including its exact
    # role grants, instead of mocking that guard or issuing another identity.
    tables = [
        User.__table__,
        UserSession.__table__,
        Tenant.__table__,
        Permission.__table__,
        Role.__table__,
        role_permissions,
    ]
    for table in tables:
        table.create(admission_sessions.kw["bind"], checkfirst=True)
    with actor.factory() as original, admission_sessions.begin() as target:
        for table in tables:
            rows = [dict(row) for row in original.execute(table.select()).mappings()]
            if rows:
                target.execute(table.insert(), rows)
    return SimpleNamespace(user_id=actor.user_id, context=actor.context, factory=admission_sessions)


def node(identity="query", **changes):
    return {
        "node_id": identity,
        "goal": f"完成目标 {identity}",
        "kind": "atomic",
        "covers": ["original"],
        "capability": {"tool_id": "sales", "action": "query", "schema_digest": SCHEMA},
        **changes,
    }


def revision(*nodes, version=0, parent="root", **changes):
    return {
        "expected_version": version,
        "parent_node_id": parent,
        "reason": "根据当前业务信息细化必要目标",
        "nodes": list(nodes),
        **changes,
    }


def claim(store, run, grant, *, call_id="model-one", goal_node_id="query", **changes):
    return store.claim_call(
        run.run_id,
        call_id,
        **{
            "tool_id": "sales",
            "action": "query",
            "params": {"period": "2026-11"},
            "read_only": True,
            "generation": grant.binding.metadata["generation"],
            "goal_node_id": goal_node_id,
            "schema_digest": SCHEMA,
            **changes,
        },
    )


def revise(store, run, grant, proposal):
    return store.revise_hierarchy(
        run.run_id, proposal, generation=grant.binding.metadata["generation"]
    )


def test_one_child_plan_and_lost_response_replay_survive_sql_reopen(hierarchy_actor):
    actor = hierarchy_actor
    store, run, grant = make_binding(actor)
    proposal = revision(node())
    first = revise(store, run, grant, proposal)
    plan = first.run.metadata["runtime_hierarchy"]
    assert plan["version"] == 1
    assert plan["owner_run_id"] == plan["root_run_id"] == run.run_id
    assert plan["goal_contract_digest"] == first.run.metadata["runtime_goal_digest"]
    assert set(plan["nodes"]) == {"root", "query"}
    reopened = XiaoxBindingStore(SQLAlchemyAgentRunRepository(session_factory=actor.factory))
    replay = revise(reopened, run, grant, proposal)
    assert replay.run.to_dict() == first.run.to_dict()
    assert len([e for e in replay.run.events if e.event_type == "runtime.hierarchy.revised"]) == 1


def test_local_refinement_preserves_other_branches_and_original_versions(hierarchy_actor):
    store, run, grant = make_binding(hierarchy_actor)
    root = revision(
        node("research", kind="composite", capability=None),
        node("report", depends_on=["research"]),
    )
    first = revise(store, run, grant, root).run.metadata["runtime_hierarchy"]
    second = revise(
        store,
        run,
        grant,
        revision(node("facts", kind="composite", capability=None), version=1, parent="research"),
    ).run.metadata["runtime_hierarchy"]
    third = revise(
        store, run, grant, revision(node("query"), version=2, parent="facts")
    ).run.metadata["runtime_hierarchy"]
    assert third["nodes"]["query"]["parent_node_id"] == "facts"
    assert third["nodes"]["facts"]["parent_node_id"] == "research"
    assert third["nodes"]["report"] == first["nodes"]["report"]
    assert third["execution_dependencies"]["report"] == ["query"]
    assert third["revisions"][:2] == second["revisions"]
    assert third["quality"]["maximum_depth"] == 3
    view = hierarchy_snapshot(third, {})
    assert view["all_business_verified"] is False


def test_two_concurrent_revisions_cannot_overwrite_each_other(hierarchy_actor):
    store, run, grant = make_binding(hierarchy_actor)

    def submit(identity):
        try:
            return revise(store, run, grant, revision(node(identity))).run.metadata[
                "runtime_hierarchy"
            ]
        except XiaoxBindingError as error:
            return error.code

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(submit, ("one", "two")))
    assert sum(isinstance(result, dict) for result in outcomes) == 1
    assert "hierarchy_version_conflict" in outcomes
    saved = store.get(run.run_id).run.metadata["runtime_hierarchy"]
    assert saved["version"] == len(saved["revisions"]) == 1
    assert saved == next(result for result in outcomes if isinstance(result, dict))


def test_stale_full_run_save_cannot_remove_plan_calls_or_budget_reservation(hierarchy_actor):
    store, run, grant = make_binding(hierarchy_actor)
    store.update(run.run_id, lambda run, _metadata: run.metadata.update(ai_cost_budget_units=10))
    stale = store.repository.get(run.run_id)
    committed = revise(store, run, grant, revision(node(budget_units=3)))
    original, created = claim(store, run, grant, cost_units=2)
    assert created and original["reservation_units"] == 3
    stale.metadata["display_note"] = "delayed display refresh"
    stale.metadata["reserved_cost_units"] = 0
    store.repository.save(stale)
    current = store.get(run.run_id)
    assert current.run.metadata["runtime_hierarchy"] == committed.run.metadata["runtime_hierarchy"]
    assert current.metadata["calls"]["model-one"] == original
    assert current.run.metadata["reserved_cost_units"] == 3


@pytest.mark.parametrize("change", ["remove", "rewrite", "new_version"])
def test_raw_cas_cannot_forge_hierarchy_revision(hierarchy_actor, change):
    store, run, grant = make_binding(hierarchy_actor)
    before = revise(store, run, grant, revision(node())).run.to_dict()

    def mutate(parent, _metadata):
        if change == "remove":
            parent.metadata.pop("runtime_hierarchy")
        elif change == "rewrite":
            parent.metadata["runtime_hierarchy"]["nodes"]["query"]["goal"] = "changed"
        else:
            parent.metadata["runtime_hierarchy"]["version"] += 1

    with pytest.raises(ValueError, match="hierarchy revision"):
        store.update(run.run_id, mutate)
    assert store.get(run.run_id).run.to_dict() == before


def test_issued_goal_cannot_change_and_alias_does_not_execute_read_again(hierarchy_actor):
    store, run, grant = make_binding(hierarchy_actor)
    revise(store, run, grant, revision(node()))
    original, created = claim(store, run, grant)
    assert created
    alias, created = claim(store, run, grant, call_id="new-sdk-id")
    assert created is False and alias == original
    assert original["hierarchy_plan_version"] == 1
    assert original["hierarchy_parent_node_id"] == "root"
    with pytest.raises(XiaoxBindingError) as error:
        claim(store, run, grant, call_id="different", params={"period": "2026-12"})
    assert error.value.code == "hierarchy_call_conflict"
    with pytest.raises(XiaoxBindingError) as error:
        revise(store, run, grant, revision(node(goal="删除原业务后重新解释"), version=1))
    assert error.value.code == "hierarchy_started_node"
    with pytest.raises(ValueError, match="issued hierarchy"):
        store.update(
            run.run_id, lambda _run, metadata: metadata["calls"]["model-one"].pop("goal_node_id")
        )


@pytest.mark.parametrize(
    "new_node,new_schema", [("", SCHEMA), ("another", SCHEMA), ("query", "b" * 64)]
)
def test_replay_cannot_change_original_goal_or_schema(hierarchy_actor, new_node, new_schema):
    store, run, grant = make_binding(hierarchy_actor)
    revise(store, run, grant, revision(node()))
    claim(store, run, grant)
    with pytest.raises(XiaoxBindingError):
        claim(store, run, grant, goal_node_id=new_node, schema_digest=new_schema)
    assert len(store.get(run.run_id).metadata["calls"]) == 1


def test_unverified_dependency_cannot_be_skipped_or_forged_by_success_flags(hierarchy_actor):
    store, run, grant = make_binding(hierarchy_actor)
    revise(store, run, grant, revision(node(), node("report", depends_on=["query"])))
    first, _ = claim(store, run, grant)
    with pytest.raises(XiaoxBindingError) as error:
        claim(store, run, grant, call_id="second", goal_node_id="report")
    assert error.value.code == "hierarchy_dependency_pending"
    with pytest.raises(XiaoxBindingError) as error:
        store.record_call(
            run.run_id,
            "model-one",
            receipt={
                "run_id": "",
                "task_id": first["child_task_id"],
                "status": "completed",
                "success": True,
                "verified": True,
            },
        )
    assert error.value.code == "evidence_mismatch"
    assert store.get(run.run_id).metadata["calls"]["model-one"]["state"] == "claimed"


def test_dependency_rechecks_sql_even_when_stored_projection_claims_success(hierarchy_actor):
    store, run, grant = make_binding(hierarchy_actor)
    revise(store, run, grant, revision(node(), node("report", depends_on=["query"])))
    first, _ = claim(store, run, grant)

    def corrupt_projection(_run, metadata):
        metadata["calls"]["model-one"].update(
            state="completed",
            receipt={
                "status": "completed",
                "success": True,
                "verified": True,
                "task_id": first["child_task_id"],
                "run_id": "missing-child",
            },
        )

    store.update(run.run_id, corrupt_projection)
    with pytest.raises(XiaoxBindingError) as error:
        claim(store, run, grant, call_id="second", goal_node_id="report")
    assert error.value.code == "hierarchy_dependency_pending"


def test_leaf_budget_caps_existing_root_reservation_and_keeps_global_concurrency(hierarchy_actor):
    store, run, grant = make_binding(hierarchy_actor)
    store.update(run.run_id, lambda run, _metadata: run.metadata.update(ai_cost_budget_units=10))
    revise(store, run, grant, revision(node(budget_units=3), node("report", budget_units=2)))
    with pytest.raises(XiaoxBindingError) as error:
        claim(store, run, grant, cost_units=4)
    assert error.value.code == "budget_exceeded"
    first, _ = claim(store, run, grant, cost_units=2)
    assert first["budget_units"] == first["reservation_units"] == 3
    with pytest.raises(XiaoxBindingError) as error:
        claim(store, run, grant, call_id="second", goal_node_id="report", cost_units=1)
    assert error.value.code == "call_in_progress"
    assert store.get(run.run_id).run.metadata["reserved_cost_units"] == 3


def test_explicit_slices_share_hierarchy_budget_and_survive_sql_reopen(hierarchy_actor):
    store, run, grant = make_binding(hierarchy_actor)
    store.update(run.run_id, lambda parent, _: parent.metadata.update(ai_cost_budget_units=20))
    revise(
        store,
        run,
        grant,
        revision(node("group", kind="composite", capability=None, budget_units=8)),
    )
    revise(store, run, grant, revision(node(), node("report"), parent="group", version=1))
    first, created = claim(store, run, grant, cost_units=1, budget_units=2)
    assert created
    second, created = claim(
        store,
        run,
        grant,
        call_id="report-call",
        goal_node_id="report",
        cost_units=1,
        budget_units=3,
    )
    assert created and second["child_task_id"] != first["child_task_id"]
    reopened = XiaoxBindingStore(
        SQLAlchemyAgentRunRepository(session_factory=hierarchy_actor.factory)
    ).get(run.run_id)
    assert reopened.run.metadata["reserved_cost_units"] == 5
    assert reopened.run.metadata.get("ai_cost_units_total", 0) == 0
    assert reopened.metadata["calls"]["model-one"] == first
    assert reopened.metadata["calls"]["report-call"] == second
    for call, units in ((first, 2), (second, 3)):
        assert call["budget_units"] == call["reservation_units"] == units
        assert call["hierarchy_parent_node_id"] == "group"
        assert call["hierarchy_plan_version"] == 2


def test_explicit_slice_cannot_exceed_leaf_budget_even_when_tool_cost_fits(hierarchy_actor):
    store, run, grant = make_binding(hierarchy_actor)
    store.update(run.run_id, lambda parent, _: parent.metadata.update(ai_cost_budget_units=20))
    revise(store, run, grant, revision(node(budget_units=3)))
    before = store.get(run.run_id).run.to_dict()
    with pytest.raises(XiaoxBindingError) as error:
        claim(store, run, grant, cost_units=1, budget_units=4)
    assert error.value.code == "budget_exceeded"
    assert store.get(run.run_id).run.to_dict() == before


def test_explicit_slice_cannot_spend_ancestor_budget_reserved_by_another_leaf(hierarchy_actor):
    store, run, grant = make_binding(hierarchy_actor)
    store.update(run.run_id, lambda parent, _: parent.metadata.update(ai_cost_budget_units=20))
    revise(
        store,
        run,
        grant,
        revision(node("group", kind="composite", capability=None, budget_units=5)),
    )
    revise(store, run, grant, revision(node(), node("report"), parent="group", version=1))
    claim(store, run, grant, cost_units=1, budget_units=3)
    before = store.get(run.run_id).run.to_dict()
    with pytest.raises(XiaoxBindingError) as error:
        claim(
            store,
            run,
            grant,
            call_id="report-call",
            goal_node_id="report",
            cost_units=1,
            budget_units=3,
        )
    assert error.value.code == "budget_exceeded"
    assert store.get(run.run_id).run.to_dict() == before


@pytest.mark.parametrize("call_id", ["model-one", "new-sdk-id"])
def test_issued_goal_explicit_slice_cannot_change_after_sql_reopen(hierarchy_actor, call_id):
    store, run, grant = make_binding(hierarchy_actor)
    store.update(run.run_id, lambda parent, _: parent.metadata.update(ai_cost_budget_units=20))
    revise(store, run, grant, revision(node(budget_units=5)))
    original, _ = claim(store, run, grant, cost_units=1, budget_units=3)
    reopened = XiaoxBindingStore(
        SQLAlchemyAgentRunRepository(session_factory=hierarchy_actor.factory)
    )
    before = reopened.get(run.run_id).run.to_dict()
    with pytest.raises(XiaoxBindingError) as error:
        claim(reopened, run, grant, call_id=call_id, cost_units=1, budget_units=4)
    assert error.value.code == "call_conflict"
    assert reopened.get(run.run_id).run.to_dict() == before
    replay, created = claim(reopened, run, grant, call_id=call_id, cost_units=1, budget_units=3)
    assert not created and replay == original
    assert reopened.get(run.run_id).run.metadata["reserved_cost_units"] == 3


def test_fresh_validator_rejects_refinement_without_committing_any_version(hierarchy_actor):
    store, run, grant = make_binding(hierarchy_actor)
    before = store.get(run.run_id).run.to_dict()

    def deny(binding, plan):
        assert binding.run_id == run.run_id and plan["version"] == 1
        raise XiaoxBindingError("permission_denied", "已撤销能力")

    with pytest.raises(XiaoxBindingError) as error:
        store.revise_hierarchy(
            run.run_id,
            revision(node()),
            generation=grant.binding.metadata["generation"],
            validator=deny,
        )
    assert error.value.code == "permission_denied"
    assert store.get(run.run_id).run.to_dict() == before


def test_plan_read_after_tool_stop_is_readonly_but_revision_remains_blocked(hierarchy_actor):
    store, run, grant = make_binding(hierarchy_actor)
    revise(store, run, grant, revision(node()))
    store.update(
        run.run_id,
        lambda _run, metadata: metadata.update(
            tool_invocation_count=1024, tool_call_limit={"reason": "tool_call_budget_exhausted"}
        ),
    )
    before = copy.deepcopy(store.get(run.run_id).metadata)
    store.admit_tool_invocation(
        run.run_id, "task_plan_read", {}, generation=grant.binding.metadata["generation"]
    )
    assert store.get(run.run_id).metadata == before
    with pytest.raises(XiaoxBindingError) as error:
        store.admit_tool_invocation(
            run.run_id,
            "task_plan_revise",
            revision(node("other"), version=1),
            generation=grant.binding.metadata["generation"],
        )
    assert error.value.code == "tool_call_budget_exhausted"


def test_employee_descendant_cannot_create_a_second_root_hierarchy(hierarchy_actor):
    actor = hierarchy_actor
    store, root, root_grant = make_binding(actor)
    revise(store, root, root_grant, revision(node()))
    child_store, child, child_grant = make_binding(
        actor, parent_run_id=root.run_id, root_run_id=root.run_id
    )
    with pytest.raises(XiaoxBindingError) as error:
        revise(child_store, child, child_grant, revision(node("subtree")))
    assert error.value.code == "hierarchy_owned_by_ancestor"
    assert "runtime_hierarchy" not in child_store.get(child.run_id).run.metadata
    assert store.get(root.run_id).run.metadata["runtime_hierarchy_owner_run_id"] == root.run_id


def test_descendant_without_declared_root_cannot_publish_or_claim_root(hierarchy_actor):
    store, root, _root_grant = make_binding(hierarchy_actor)
    child_store, child, child_grant = make_binding(hierarchy_actor, parent_run_id=root.run_id)
    before_root = store.get(root.run_id).run.to_dict()
    before_child = child_store.get(child.run_id).run.to_dict()
    with pytest.raises(XiaoxBindingError) as error:
        revise(child_store, child, child_grant, revision(node("subtree")))
    assert error.value.code == "owner_changed"
    assert store.get(root.run_id).run.to_dict() == before_root
    assert child_store.get(child.run_id).run.to_dict() == before_child
    assert "runtime_hierarchy_owner_run_id" not in store.get(root.run_id).run.metadata
    assert "runtime_hierarchy" not in child_store.get(child.run_id).run.metadata


def test_nested_plan_ownership_is_atomic_and_not_reusable_by_sibling(hierarchy_actor):
    actor = hierarchy_actor
    store, root, root_grant = make_binding(actor)
    before = store.repository.get(root.run_id)
    child_store, child, child_grant = make_binding(
        actor, parent_run_id=root.run_id, root_run_id=root.run_id
    )
    with pytest.raises(XiaoxBindingError):
        revise(child_store, child, child_grant, revision(node("one"), node("one")))
    assert store.get(root.run_id).run.metadata.get("runtime_hierarchy_owner_run_id") is None
    revise(child_store, child, child_grant, revision(node("subtree")))
    assert store.get(root.run_id).run.metadata["runtime_hierarchy_owner_run_id"] == child.run_id
    store.repository.save(before)
    assert store.get(root.run_id).run.metadata["runtime_hierarchy_owner_run_id"] == child.run_id
    with pytest.raises(XiaoxBindingError) as error:
        revise(store, root, root_grant, revision(node("competing")))
    assert error.value.code == "hierarchy_owned_by_ancestor"
    sibling_store, sibling, sibling_grant = make_binding(
        actor, parent_run_id=root.run_id, root_run_id=root.run_id
    )
    with pytest.raises(XiaoxBindingError) as error:
        revise(sibling_store, sibling, sibling_grant, revision(node("another")))
    assert error.value.code == "hierarchy_owned_by_ancestor"


def test_concurrent_descendant_plans_share_the_original_root_fence(hierarchy_actor):
    actor = hierarchy_actor
    store, root, _root_grant = make_binding(actor)
    children = [
        make_binding(actor, parent_run_id=root.run_id, root_run_id=root.run_id) for _ in range(2)
    ]

    def submit(args):
        try:
            revise(*args, revision(node()))
            return args[1].run_id
        except XiaoxBindingError as error:
            return error.code

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(submit, children))
    owner = store.get(root.run_id).run.metadata["runtime_hierarchy_owner_run_id"]
    assert results.count(owner) == 1
    # PostgreSQL's existing SKIP LOCKED guard may withhold busy ancestor
    # authority before the winner commits; it must never publish a second tree.
    assert next(result for result in results if result != owner) in {
        "hierarchy_owned_by_ancestor",
        "owner_changed",
    }
    assert sum("runtime_hierarchy" in s.get(r.run_id).run.metadata for s, r, _g in children) == 1
    loser = next(child for child in children if child[1].run_id != owner)
    with pytest.raises(XiaoxBindingError) as error:
        revise(*loser, revision(node()))
    assert error.value.code == "hierarchy_owned_by_ancestor"


def test_composite_budget_subtracts_original_cost_once_across_call_aliases(hierarchy_actor):
    store, run, grant = make_binding(hierarchy_actor)
    store.update(run.run_id, lambda run, _metadata: run.metadata.update(ai_cost_budget_units=20))
    revise(
        store,
        run,
        grant,
        revision(node("group", kind="composite", capability=None, budget_units=5)),
    )
    revise(store, run, grant, revision(node(), node("report"), parent="group", version=1))
    claim(store, run, grant, cost_units=4)
    claim(store, run, grant, call_id="same-physical-call", cost_units=4)

    def settled_cost(parent, metadata):
        # Arithmetic fixture for a rejected operation's already settled ledger
        # amount; no success or verification evidence is fabricated.
        for row in metadata["calls"].values():
            row.update(state="failed", accounted_cost_units=4, reservation_units=0)
        parent.metadata.update(ai_cost_units_total=4, reserved_cost_units=0)

    store.update(run.run_id, settled_cost)
    with pytest.raises(XiaoxBindingError) as error:
        claim(store, run, grant, goal_node_id="report", call_id="next", cost_units=2)
    assert error.value.code == "budget_exceeded"
    next_call, created = claim(
        store, run, grant, goal_node_id="report", call_id="next", cost_units=1
    )
    assert created and next_call["reservation_units"] == next_call["budget_units"] == 1

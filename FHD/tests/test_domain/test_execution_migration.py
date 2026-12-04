from __future__ import annotations

import copy

import pytest

from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest
from app.domain.task_lifecycle.execution_migration import (
    MigrationError,
    assert_dispatch_unfrozen,
    plan_migration_id,
    prepare_plan_migration,
    validate_plan_migration,
)
from app.domain.task_lifecycle.hierarchy import HierarchyRevision, revise_hierarchy

GOAL = "Inspect inventory and prepare the original customer report."
RUN = "run_migration_original"
CAPABILITY = {"tool_id": "inventory", "action": "read", "schema_digest": "c" * 64}


def node(identity, **extra):
    return {
        "node_id": identity,
        "goal": f"Complete subgoal {identity}",
        "kind": "atomic",
        "covers": ["original"],
        "capability": CAPABILITY,
        **extra,
    }


def revision(nodes, previous=None, **extra):
    proposal = {
        "expected_version": previous["version"] if previous else 0,
        "reason": "Use newly confirmed observations.",
        "nodes": nodes,
        **extra,
    }
    plan = revise_hierarchy(previous, proposal, original_goal=GOAL, calls={})
    return proposal, plan


def prepare(previous=None, *, calls=None, generation=3, constraints=None):
    proposal, plan = revision(
        [node("a", goal="Inspect the current inventory."), node("b"), node("c", depends_on=["a"])],
        previous,
    )
    return prepare_plan_migration(
        run_id=RUN,
        proposal=proposal,
        previous_plan=previous,
        next_plan=plan,
        generation=generation,
        calls=calls or {},
        identity_digest="a" * 64,
        goal_digest="b" * 64,
        constraints=constraints,
    )


def original():
    return revision([node("a"), node("b"), node("c", depends_on=["a"])])[1]


def call():
    return {
        "fingerprint": "fingerprint-1",
        "tool_id": "inventory",
        "action": "read",
        "params": {"record": "sensitive-business-value", "token": "credential-not-copied"},
        "child_task_id": "task_original",
        "child_run_id": "",
        "goal_node_id": "b",
        "hierarchy_plan_version": 1,
        "read_only": True,
        "generation": 2,
        "state": "claimed",
        "receipt": {},
        "reservation_units": 20,
    }


def assert_error(code, fn):
    with pytest.raises(MigrationError) as error:
        fn()
    assert error.value.code == code


def test_id_is_stable_after_normalization_but_separates_original_intents():
    proposal, _ = revision([node("a")])
    normalized = HierarchyRevision.model_validate(proposal).model_dump(mode="json")
    identity = plan_migration_id(RUN, proposal)
    assert identity == plan_migration_id(RUN, normalized)
    assert identity != plan_migration_id("run_other", proposal)
    assert identity != plan_migration_id(RUN, {**proposal, "reason": "A distinct revision."})


def test_initial_contract_preserves_none_digest_and_freezes_unbound_new_work():
    entry = prepare()
    assert entry["source_plan_version"] == 0
    assert entry["source_plan_digest"] == canonical_digest(None)
    assert entry["node_mapping"] == {}
    assert entry["inherited_node_ids"] == []
    assert entry["freeze_unbound"] is True
    assert_error(
        "migration_in_progress",
        lambda: assert_dispatch_unfrozen({entry["migration_id"]: entry}, ""),
    )


def test_local_revision_freezes_changed_evidence_and_consumers_but_keeps_sibling():
    entry = prepare(original())
    assert entry["affected_node_ids"] == ["a", "c", "root"]
    assert entry["inherited_node_ids"] == ["b"]
    assert entry["node_mapping"] == {"a": "a", "b": "b", "c": "c", "root": "root"}
    migrations = {entry["migration_id"]: entry}
    assert_dispatch_unfrozen(migrations, "b")
    for identity in ("a", "c"):
        assert_error(
            "migration_in_progress", lambda: assert_dispatch_unfrozen(migrations, identity)
        )


def test_removed_nodes_and_added_nodes_keep_explicit_original_mapping():
    previous = revision([node("a"), node("b")])[1]
    proposal, target = revision([node("replacement"), node("b")], previous)
    entry = prepare_plan_migration(
        run_id=RUN,
        proposal=proposal,
        previous_plan=previous,
        next_plan=target,
        generation=3,
        calls={},
        identity_digest="a" * 64,
        goal_digest="b" * 64,
    )
    assert entry["node_mapping"]["a"] is None
    assert "replacement" in entry["affected_node_ids"]
    assert entry["inherited_node_ids"] == ["b"]


def test_changed_composite_scope_freezes_descendants_without_freezing_siblings():
    parent = node("group", kind="composite", capability=None)
    first = revision([parent, node("b")])[1]
    previous = revision([node("leaf")], first, parent_node_id="group")[1]
    proposal, target = revision([{**parent, "budget_units": 40}, node("b")], previous)
    entry = prepare_plan_migration(
        run_id=RUN,
        proposal=proposal,
        previous_plan=previous,
        next_plan=target,
        generation=3,
        calls={},
        identity_digest="a" * 64,
        goal_digest="b" * 64,
    )
    assert entry["affected_node_ids"] == ["group", "leaf", "root"]
    assert entry["inherited_node_ids"] == ["b"]


def test_receipt_updates_do_not_change_original_operation_identity_or_copy_secrets():
    previous = original()
    before = call()
    settled = {
        **before,
        "child_run_id": "run_child",
        "state": "completed",
        "receipt": {"success": True, "output": "private-output-not-copied"},
        "reservation_units": 0,
        "accounted_cost_units": 20,
    }
    first = prepare(previous, calls={"call_original": before})
    second = prepare(previous, calls={"call_original": settled})
    assert first["call_identity_digests"] == second["call_identity_digests"]
    assert first["contract_digest"] == second["contract_digest"]
    assert all(
        value not in str(first)
        for value in (
            "sensitive-business-value",
            "credential-not-copied",
            "private-output-not-copied",
        )
    )
    changed = prepare(
        previous, calls={"call_original": {**before, "params": {"record": "different"}}}
    )
    assert changed["call_identity_digests"] != first["call_identity_digests"]


def test_contract_binds_source_generation_and_constraints_but_keeps_same_request_id():
    first = prepare(original(), constraints={"budget": 100, "reserved": 20})
    second = prepare(original(), generation=4, constraints={"budget": 100, "reserved": 20})
    changed = prepare(original(), constraints={"budget": 100, "reserved": 30})
    assert first["migration_id"] == second["migration_id"] == changed["migration_id"]
    assert (
        len({first["contract_digest"], second["contract_digest"], changed["contract_digest"]}) == 3
    )
    assert "constraints" not in first


@pytest.mark.parametrize(
    "phase", ["prepared", "waiting", "committed", "aborted", "blocked", "completed"]
)
def test_phase_fields_do_not_rewrite_original_immutable_contract(phase):
    entry = prepare(original())
    updated = {
        **entry,
        "state": phase,
        "reason_code": "source_rechecked",
        "created_at": "2026-11-30T08:00:00+00:00",
        "updated_at": "2026-11-30T09:00:00+00:00",
        "committed_generation": 5,
    }
    validate_plan_migration(updated)
    assert updated["generation"] == 3
    if phase in {"prepared", "waiting"}:
        assert_error(
            "migration_in_progress",
            lambda: assert_dispatch_unfrozen({entry["migration_id"]: updated}, "a"),
        )
    else:
        assert_dispatch_unfrozen({entry["migration_id"]: updated}, "a")


@pytest.mark.parametrize(
    "change",
    [
        {"version": True},
        {"generation": True},
        {"source_plan_version": True},
        {"target_plan_version": "2"},
        {"freeze_unbound": 0},
        {"committed_generation": True},
        {"committed_generation": None},
        {"reason_code": None},
        {"state": "running"},
        {"created_at": "not-a-time"},
        {"updated_at": "2026-11-30T08:00:00"},
        {"unexpected": "value"},
        {"identity_digest": "forged"},
        {"goal_digest": "e" * 64},
        {"run_id": "run_foreign"},
        {"affected_node_ids": []},
        {"inherited_node_ids": ["b", "b"]},
        {"inherited_node_ids": ["a"]},
        {"node_mapping": {"a": "b"}},
        {"call_identity_digests": {"call_original": "bad"}},
        {"source_plan_digest": "f" * 64},
        {"target_plan_digest": "f" * 64},
        {"constraints_digest": "f" * 64},
        {"proposal_digest": "f" * 64},
    ],
)
def test_corrupt_protocol_identity_and_immutable_manifest_are_rejected(change):
    entry = {**prepare(original()), **change}
    assert_error("migration_invalid", lambda: validate_plan_migration(entry))


def test_changed_proposal_and_wrong_dictionary_key_are_rejected():
    entry = prepare(original())
    altered = copy.deepcopy(entry)
    altered["proposal"]["reason"] = "Unrecorded new plan."
    assert_error("migration_invalid", lambda: validate_plan_migration(altered))
    assert_error(
        "migration_invalid", lambda: assert_dispatch_unfrozen({"another-request": entry}, "b")
    )


def test_prepare_does_not_mutate_source_plan_proposal_calls_or_constraints():
    previous = original()
    calls = {"call_original": call()}
    constraints = {"control": {"state": "running"}, "checkpoint": {"thread_id": "original"}}
    snapshot = copy.deepcopy((previous, calls, constraints))
    entry = prepare(previous, calls=calls, constraints=constraints)
    assert (previous, calls, constraints) == snapshot
    entry["proposal"]["nodes"][0]["goal"] = "Caller mutation."
    assert (previous, calls, constraints) == snapshot


@pytest.mark.parametrize(
    "change",
    [
        {"generation": False},
        {"identity_digest": "invalid"},
        {"goal_digest": "invalid"},
        {"constraints": []},
        {"calls": {"call": {"fingerprint": "missing-associations"}}},
    ],
)
def test_prepare_rejects_invalid_source_envelope(change):
    proposal, target = revision([node("a")])
    params = {
        "run_id": RUN,
        "proposal": proposal,
        "previous_plan": None,
        "next_plan": target,
        "generation": 3,
        "calls": {},
        "identity_digest": "a" * 64,
        "goal_digest": "b" * 64,
        **change,
    }
    assert_error("migration_invalid", lambda: prepare_plan_migration(**params))


def test_prepare_rejects_stale_plan_version_and_foreign_owner():
    proposal, target = revision([node("a")])
    params = {
        "run_id": RUN,
        "proposal": proposal,
        "previous_plan": None,
        "next_plan": target,
        "generation": 3,
        "calls": {},
        "identity_digest": "a" * 64,
        "goal_digest": "b" * 64,
    }
    assert_error(
        "migration_version_conflict",
        lambda: prepare_plan_migration(
            **{
                **params,
                "next_plan": {**target, "version": 2},
            }
        ),
    )
    assert_error(
        "migration_invalid",
        lambda: prepare_plan_migration(
            **{
                **params,
                "next_plan": {**target, "owner_run_id": "foreign_run"},
            }
        ),
    )


@pytest.mark.parametrize("run_id", [True, "", "run original", "run\x00original", "r" * 513])
def test_request_identity_rejects_invalid_original_run_references(run_id):
    proposal, _ = revision([node("a")])
    assert_error("migration_invalid", lambda: plan_migration_id(run_id, proposal))


@pytest.mark.parametrize(
    "change",
    [
        {"child_task_id": "foreign task"},
        {"tool_id": "tool\nname"},
        {"goal_node_id": False},
        {"goal_node_id": "invalid/node"},
        {"hierarchy_parent_node_id": ["root"]},
        {"read_only": 1},
        {"isolated_artifact": "false"},
        {"hierarchy_plan_version": True},
    ],
)
def test_prepare_rejects_invalid_original_call_references_and_effect_flags(change):
    assert_error(
        "migration_invalid",
        lambda: prepare(original(), calls={"call_original": {**call(), **change}}),
    )


def test_prepare_rejects_malformed_node_identity_as_contract_error():
    previous = original()
    proposal, target = revision(
        [node("a", goal="Inspect the updated record."), node("b"), node("c", depends_on=["a"])],
        previous,
    )
    previous["nodes"][0] = {"node_id": 0}
    assert_error(
        "migration_invalid",
        lambda: prepare_plan_migration(
            run_id=RUN,
            proposal=proposal,
            previous_plan=previous,
            next_plan=target,
            generation=3,
            calls={},
            identity_digest="a" * 64,
            goal_digest="b" * 64,
        ),
    )

"""Recover original plan handoffs through the existing SQL and authorization paths."""

from __future__ import annotations

import asyncio
import copy
from types import SimpleNamespace

import pytest

from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
from app.infrastructure.xiaox.binding import XiaoxBindingError, XiaoxBindingStore
from app.infrastructure.xiaox.plan_migrations import (
    commit_plan_revision,
    prepare_plan_revision,
)
from tests.fixtures.xiaox_runtime import setup_runtime as setup_runtime
from tests.test_application.test_xiaox_binding import make_binding
from tests.test_application.test_xiaox_hierarchy_binding import (
    admission_sessions as admission_sessions,
)
from tests.test_application.test_xiaox_hierarchy_binding import claim, node, revise, revision
from tests.test_application.test_xiaox_hierarchy_binding import hierarchy_actor as hierarchy_actor
from tests.test_application.test_xiaox_hierarchy_binding import trusted_actor as trusted_actor
from tests.test_application.test_xiaox_hierarchy_tools import _proposal as _bridge_proposal
from tests.test_application.test_xiaox_tools import bridge_setup as bridge_setup


def _record(binding, version=1):
    matches = [
        row
        for row in binding.run.metadata["runtime_migrations"].values()
        if row["target_plan_version"] == version
    ]
    assert len(matches) == 1
    return matches[0]


def _reopen(actor):
    return XiaoxBindingStore(SQLAlchemyAgentRunRepository(session_factory=actor.factory))


def _events(binding):
    return [
        event.to_dict()
        for event in binding.run.events
        if event.event_type.startswith("runtime.migration.")
    ]


def test_prepared_handoff_survives_reopen_without_activating_or_dispatching(hierarchy_actor):
    store, run, grant = make_binding(hierarchy_actor)
    generation = grant.binding.metadata["generation"]
    proposal = revision(node())
    prepared = prepare_plan_revision(store, run.run_id, proposal, generation=generation)
    contract = copy.deepcopy(_record(prepared))

    assert contract["state"] == "prepared"
    assert "runtime_hierarchy" not in prepared.run.metadata
    assert prepared.metadata["calls"] == {}
    with pytest.raises(XiaoxBindingError) as error:
        claim(store, run, grant, goal_node_id="")
    assert error.value.code == "migration_in_progress"

    reopened = _reopen(hierarchy_actor)
    replay = prepare_plan_revision(reopened, run.run_id, proposal, generation=generation)
    assert replay.run.to_dict() == prepared.run.to_dict()
    committed = commit_plan_revision(reopened, run.run_id, proposal, generation=generation)

    assert _record(committed)["migration_id"] == contract["migration_id"]
    assert _record(committed)["contract_digest"] == contract["contract_digest"]
    assert _record(committed)["state"] == "committed"
    assert committed.run.metadata["runtime_hierarchy"]["version"] == 1
    assert committed.metadata["calls"] == {}
    assert len(reopened.repository.list_recent()) == 1
    assert [event["event_type"] for event in _events(committed)] == [
        "runtime.migration.prepared",
        "runtime.migration.committed",
    ]


def test_lost_commit_ack_replays_original_revision_without_another_write(
    hierarchy_actor, monkeypatch
):
    store, run, grant = make_binding(hierarchy_actor)
    generation = grant.binding.metadata["generation"]
    proposal = revision(node())
    prepare_plan_revision(store, run.run_id, proposal, generation=generation)
    original_update = store.update

    def lose_ack(*args, **kwargs):
        original_update(*args, **kwargs)
        raise TimeoutError("lost response after original SQL commit")

    with monkeypatch.context() as patch:
        patch.setattr(store, "update", lose_ack)
        with pytest.raises(TimeoutError, match="after original SQL commit"):
            commit_plan_revision(store, run.run_id, proposal, generation=generation)
    before = store.get(run.run_id)
    assert _record(before)["state"] == "committed"

    replay = revise(_reopen(hierarchy_actor), run, grant, proposal)

    assert replay.run.to_dict() == before.run.to_dict()
    assert len(replay.run.metadata["runtime_hierarchy"]["revisions"]) == 1
    assert len(_events(replay)) == 2


def test_only_new_grant_can_adopt_the_original_prepared_handoff(hierarchy_actor):
    store, run, original_grant = make_binding(hierarchy_actor)
    original_generation = original_grant.binding.metadata["generation"]
    proposal = revision(node())
    prepared = prepare_plan_revision(store, run.run_id, proposal, generation=original_generation)
    original_contract = copy.deepcopy(_record(prepared))
    store.close(run.run_id, "interrupted", generation=original_generation)
    replacement = store.create(run.run_id)

    for operation in (prepare_plan_revision, commit_plan_revision):
        with pytest.raises(XiaoxBindingError) as error:
            operation(store, run.run_id, proposal, generation=original_generation)
        assert error.value.code == "token_invalid"
    assert _record(store.get(run.run_id)) == original_contract
    with pytest.raises(XiaoxBindingError):
        store.authenticate(original_grant.mcp_token)

    committed = commit_plan_revision(
        _reopen(hierarchy_actor),
        run.run_id,
        proposal,
        generation=replacement.binding.metadata["generation"],
    )

    assert _record(committed)["state"] == "committed"
    assert _record(committed)["generation"] == original_generation
    assert _record(committed)["committed_generation"] == replacement.binding.metadata["generation"]
    assert _record(committed)["contract_digest"] == original_contract["contract_digest"]
    assert store.authenticate(replacement.mcp_token).run_id == run.run_id


@pytest.mark.parametrize("control", ["pause", "cancel", "pause_resume"])
def test_native_control_changes_cannot_activate_a_prepared_proposal(hierarchy_actor, control):
    store, run, grant = make_binding(hierarchy_actor)
    generation = grant.binding.metadata["generation"]
    proposal = revision(node())
    prepared = prepare_plan_revision(store, run.run_id, proposal, generation=generation)
    original_contract = copy.deepcopy(_record(prepared))
    store.repository.request_task_control(
        run.run_id, "cancel" if control == "cancel" else "pause", requested_by=run.user_id
    )
    if control == "pause_resume":
        store.repository.request_task_control(run.run_id, "resume", requested_by=run.user_id)

    with pytest.raises(XiaoxBindingError) as error:
        commit_plan_revision(store, run.run_id, proposal, generation=generation)

    current = store.get(run.run_id)
    assert "runtime_hierarchy" not in current.run.metadata
    if control == "pause_resume":
        assert error.value.code == "migration_source_changed"
        assert _record(current)["state"] == "aborted"
        assert _record(current)["contract_digest"] == original_contract["contract_digest"]
    else:
        assert error.value.code == ("cancelled" if control == "cancel" else "paused")
        assert _record(current) == original_contract


def test_original_sql_session_revocation_blocks_activation(hierarchy_actor):
    from app.db.models.user import Session as UserSession

    store, run, grant = make_binding(hierarchy_actor)
    generation = grant.binding.metadata["generation"]
    proposal = revision(node())
    prepared = prepare_plan_revision(store, run.run_id, proposal, generation=generation)
    with hierarchy_actor.factory.begin() as db:
        removed = (
            db.query(UserSession)
            .filter_by(id=hierarchy_actor.context["_actor_authorization"]["session_row_id"])
            .delete()
        )
        assert removed == 1

    with pytest.raises(XiaoxBindingError) as error:
        commit_plan_revision(store, run.run_id, proposal, generation=generation)

    assert error.value.code == "owner_changed"
    assert store.get(run.run_id).run.to_dict() == prepared.run.to_dict()


def test_changed_budget_aborts_original_contract_without_activating_plan(hierarchy_actor):
    store, run, grant = make_binding(hierarchy_actor)
    generation = grant.binding.metadata["generation"]
    store.update(run.run_id, lambda run, _meta: run.metadata.update(ai_cost_budget_units=10))
    proposal = revision(node(budget_units=5))
    prepared = prepare_plan_revision(store, run.run_id, proposal, generation=generation)
    original_contract = copy.deepcopy(_record(prepared))
    store.update(run.run_id, lambda run, _meta: run.metadata.update(ai_cost_budget_units=12))

    with pytest.raises(XiaoxBindingError) as error:
        commit_plan_revision(store, run.run_id, proposal, generation=generation)

    assert error.value.code == "migration_source_changed"
    aborted = store.get(run.run_id)
    assert _record(aborted)["state"] == "aborted"
    assert _record(aborted)["reason_code"] == "migration_source_changed"
    assert _record(aborted)["contract_digest"] == original_contract["contract_digest"]
    assert "runtime_hierarchy" not in aborted.run.metadata
    assert aborted.run.metadata["ai_cost_budget_units"] == 12
    with pytest.raises(XiaoxBindingError) as replay_error:
        commit_plan_revision(store, run.run_id, proposal, generation=generation)
    assert replay_error.value.code == "migration_aborted"
    assert store.get(run.run_id).run.to_dict() == aborted.run.to_dict()


def test_replaced_generation_cannot_abort_a_new_owners_prepared_handoff(
    hierarchy_actor, monkeypatch
):
    store, run, grant = make_binding(hierarchy_actor)
    generation = grant.binding.metadata["generation"]
    store.update(run.run_id, lambda run, _meta: run.metadata.update(ai_cost_budget_units=10))
    proposal = revision(node(budget_units=5))
    prepared = prepare_plan_revision(store, run.run_id, proposal, generation=generation)
    original_contract = copy.deepcopy(_record(prepared))
    store.update(run.run_id, lambda run, _meta: run.metadata.update(ai_cost_budget_units=12))
    successor = _reopen(hierarchy_actor)
    original_update = store.update
    updates, replacements = [], []

    def handoff_before_second_update(run_id, mutation, **options):
        # The original commit has failed and released its SQL transaction.
        # A real fresh grant wins before the old worker's abort transaction.
        if updates:
            assert len(updates) == 1
            successor.close(run_id, "interrupted", generation=generation)
            replacements.append(successor.create(run_id))
        updates.append(mutation)
        return original_update(run_id, mutation, **options)

    with monkeypatch.context() as patch:
        patch.setattr(store, "update", handoff_before_second_update)
        with pytest.raises(XiaoxBindingError) as error:
            commit_plan_revision(store, run.run_id, proposal, generation=generation)

    assert error.value.code in {"token_invalid", "migration_source_changed"}
    assert len(updates) == 2 and len(replacements) == 1
    replacement = replacements[0]
    current = successor.get(run.run_id)
    assert _record(current) == original_contract
    assert _events(current) == _events(prepared)
    assert current.metadata["generation"] == replacement.binding.metadata["generation"]
    assert successor.authenticate(replacement.mcp_token).run_id == run.run_id
    with pytest.raises(XiaoxBindingError):
        successor.authenticate(grant.mcp_token)

    # The new owner may retire the outdated budget contract after its own
    # validation. The stale worker cannot perform that transition for it.
    with pytest.raises(XiaoxBindingError) as successor_error:
        commit_plan_revision(
            successor,
            run.run_id,
            proposal,
            generation=replacement.binding.metadata["generation"],
        )
    assert successor_error.value.code == "migration_source_changed"
    settled = successor.get(run.run_id)
    assert _record(settled)["state"] == "aborted"
    assert _record(settled)["contract_digest"] == original_contract["contract_digest"]
    assert "runtime_hierarchy" not in settled.run.metadata


def test_stale_display_saves_preserve_prepared_and_committed_migration_evidence(hierarchy_actor):
    store, run, grant = make_binding(hierarchy_actor)
    generation = grant.binding.metadata["generation"]
    stale = store.repository.get(run.run_id)
    proposal = revision(node())
    prepared = prepare_plan_revision(store, run.run_id, proposal, generation=generation)

    for expected in (prepared, None):
        if expected is None:
            expected = commit_plan_revision(store, run.run_id, proposal, generation=generation)
        delayed = copy.deepcopy(stale)
        delayed.metadata.update(display_note="delayed UI refresh", runtime_migrations={})
        store.repository.save(delayed)
        current = store.get(run.run_id)
        assert current.run.metadata["display_note"] == "delayed UI refresh"
        assert (
            current.run.metadata["runtime_migrations"]
            == expected.run.metadata["runtime_migrations"]
        )
        assert current.run.metadata.get("runtime_hierarchy") == expected.run.metadata.get(
            "runtime_hierarchy"
        )
        assert _events(current) == _events(expected)
        assert current.metadata["generation"] == generation


def test_prepared_plan_freezes_changed_node_but_keeps_original_call_and_receipt(hierarchy_actor):
    store, run, grant = make_binding(hierarchy_actor)
    generation = grant.binding.metadata["generation"]
    revise(store, run, grant, revision(node(), node("report")))
    original, created = claim(store, run, grant)
    assert created
    proposal = revision(node(), node("report", goal="按已核实条件生成报告"), version=1)
    prepared = prepare_plan_revision(store, run.run_id, proposal, generation=generation)
    assert "report" in _record(prepared, 2)["affected_node_ids"]
    assert "query" in _record(prepared, 2)["inherited_node_ids"]

    with pytest.raises(XiaoxBindingError) as error:
        claim(store, run, grant, call_id="changed-node", goal_node_id="report")
    assert error.value.code == "migration_in_progress"
    replay, created = claim(store, run, grant)
    assert replay == original and created is False
    snapshot = store.receipt_snapshot(run.run_id)
    assert len(snapshot) == 1
    assert snapshot[0]["receipt"]["status"] == "claimed"
    assert snapshot[0]["child_task_id"] == original["child_task_id"]
    assert snapshot[0]["receipt"]["verified"] is False

    committed = commit_plan_revision(store, run.run_id, proposal, generation=generation)
    inherited = committed.metadata["calls"]["model-one"]
    alias, created = claim(store, run, grant, call_id="sdk-replayed-call")
    assert alias == inherited and created is False
    assert inherited["child_task_id"] == original["child_task_id"]
    assert inherited["hierarchy_plan_version"] == 1
    assert _record(committed, 2)["state"] == "committed"
    assert len(store.repository.list_recent()) == 1


def test_new_original_call_identity_requires_replanning_before_commit(hierarchy_actor):
    store, run, grant = make_binding(hierarchy_actor)
    generation = grant.binding.metadata["generation"]
    revise(store, run, grant, revision(node(), node("report")))
    proposal = revision(node(), node("report", goal="按已核实条件生成报告"), version=1)
    prepared = prepare_plan_revision(store, run.run_id, proposal, generation=generation)
    original, created = claim(store, run, grant)
    assert created

    with pytest.raises(XiaoxBindingError) as error:
        commit_plan_revision(store, run.run_id, proposal, generation=generation)

    current = store.get(run.run_id)
    assert error.value.code == "migration_source_changed"
    assert _record(current, 2)["state"] == "aborted"
    assert current.run.metadata["runtime_hierarchy"] == prepared.run.metadata["runtime_hierarchy"]
    assert current.metadata["calls"]["model-one"] == original
    assert original["state"] == "claimed"


def test_commit_failure_rolls_back_plan_activation_and_migration_together(
    hierarchy_actor, monkeypatch
):
    store, run, grant = make_binding(hierarchy_actor)
    generation = grant.binding.metadata["generation"]
    proposal = revision(node())
    prepared = prepare_plan_revision(store, run.run_id, proposal, generation=generation)
    original_save = store.repository.save_if_unchanged_in_session

    def fail_after_save(*args, **kwargs):
        assert original_save(*args, **kwargs)
        raise RuntimeError("failure before original SQL transaction commits")

    with monkeypatch.context() as patch:
        patch.setattr(store.repository, "save_if_unchanged_in_session", fail_after_save)
        with pytest.raises(RuntimeError, match="before original SQL transaction commits"):
            commit_plan_revision(store, run.run_id, proposal, generation=generation)

    reopened = _reopen(hierarchy_actor)
    assert reopened.get(run.run_id).run.to_dict() == prepared.run.to_dict()
    committed = commit_plan_revision(reopened, run.run_id, proposal, generation=generation)
    assert _record(committed)["state"] == "committed"
    assert committed.run.metadata["runtime_hierarchy"]["version"] == 1
    assert len(_events(committed)) == 2


@pytest.mark.parametrize("revoke_permission", [False, True])
def test_normal_bridge_entry_recovers_pending_plan_only_with_current_permission(
    bridge_setup, revoke_permission
):
    from app.db.models.permission import Role
    from app.infrastructure.xiaox.hierarchy_tools import _validate_hierarchy_capabilities

    state = bridge_setup
    proposal = _bridge_proposal(state)
    prepared = prepare_plan_revision(
        state.store,
        state.run.run_id,
        proposal,
        generation=state.grant.binding.metadata["generation"],
        validator=lambda binding, plan: _validate_hierarchy_capabilities(
            state.bridge, binding, plan
        ),
    )
    original_contract = copy.deepcopy(_record(prepared))
    if revoke_permission:
        with state.actor.factory.begin() as db:
            role = db.query(Role).filter_by(name="user").one()
            assert "customer.view" in {permission.code for permission in role.permissions}
            role.permissions = [
                permission for permission in role.permissions if permission.code != "customer.view"
            ]
        with pytest.raises(XiaoxBindingError) as error:
            state.bridge.invoke(
                state.grant.mcp_token,
                "execute_action",
                {
                    **proposal["nodes"][0]["capability"],
                    "call_id": "after-revocation",
                    "goal_node_id": "inspect",
                    "params": {},
                },
            )
        assert error.value.code == "permission_denied"
    else:
        result = state.bridge.invoke(state.grant.mcp_token, "task_plan_read", {})
        assert result["planning_only"] is True and result["verified"] is False
        assert result["hierarchy"]["version"] == 1
        assert result["migrations"][0]["state"] == "committed"

    current = state.store.get(state.run.run_id)
    assert _record(current)["state"] == ("aborted" if revoke_permission else "committed")
    assert _record(current)["contract_digest"] == original_contract["contract_digest"]
    assert ("runtime_hierarchy" in current.run.metadata) is not revoke_permission
    assert current.metadata["calls"] == {}
    assert len(state.store.repository.list_recent()) == 1


def test_runtime_recovers_pending_handoff_before_opening_model_transport(
    trusted_actor, setup_runtime, monkeypatch
):
    from app.application.agent_runtime.xiaox_runtime import run_xiaox_agent
    from app.infrastructure.xiaox import CODEX_RUNTIME_VERSION, CODEX_SDK_VERSION
    from app.infrastructure.xiaox.tools import XiaoxToolBridge

    monkeypatch.setenv("XCAGI_PRODUCT_SKU", "enterprise")
    _, config = setup_runtime
    actor = trusted_actor(permissions=["customer.edit", "customer.view", "business_db.read"])
    route = {"provider_id": "qualified-provider", "route_identity": "route-v1"}
    pinned = {
        **route,
        "runtime": "xiaox",
        "model": config.model,
        "runtime_version": CODEX_RUNTIME_VERSION,
        "sdk_version": CODEX_SDK_VERSION,
        "completion_mode": "business",
        "max_active_seconds": float(config.turn_timeout_seconds),
    }
    from tests.fixtures.xiaox_goal_review import freeze_inventory

    store, run, grant = make_binding(actor, runtime_config=pinned, completion_mode="business")
    store.update(
        run.run_id,
        lambda current, _meta: freeze_inventory(
            current,
            [
                {
                    "goal_id": "reply",
                    "source_id": "request",
                    "source": current.message,
                    "kind": "reply",
                }
            ],
        ),
        generation=grant.binding.metadata["generation"],
    )
    bridge = XiaoxToolBridge(store)
    proposal = _bridge_proposal(SimpleNamespace(bridge=bridge, grant=grant))
    prepared = prepare_plan_revision(
        store, run.run_id, proposal, generation=grant.binding.metadata["generation"]
    )
    original_contract = copy.deepcopy(_record(prepared))
    store.close(run.run_id, "interrupted", generation=grant.binding.metadata["generation"])
    observed = []

    def stop_before_model(_config):
        current = store.get(run.run_id)
        observed.append(copy.deepcopy(_record(current)))
        assert current.run.metadata["runtime_hierarchy"]["version"] == 1
        assert not {
            k: v
            for k, v in (current.metadata.get("model_requests") or {}).items()
            if not str(k).startswith("fixture_inventory_")
        }
        raise XiaoxBindingError("fixture_transport_boundary", "stop before any model request")

    result = asyncio.run(
        run_xiaox_agent(
            run_id=run.run_id,
            task=run.message,
            system_prompt="可信员工说明",
            config=config,
            binding_store=store,
            transport_factory=stop_before_model,
            completion_mode="business",
            runtime_config=route,
            tool_bridge=bridge,
        )
    )

    assert len(observed) == 1
    assert observed[0]["state"] == "committed"
    assert observed[0]["contract_digest"] == original_contract["contract_digest"]
    assert observed[0]["committed_generation"] > original_contract["generation"]
    assert result["error_code"] in {"fixture_transport_boundary", "goal_inventory_interrupted"}
    assert result["business_completed"] is False
    current = store.get(run.run_id)
    assert _record(current) == observed[0]
    assert current.metadata["calls"] == {}
    assert not {
        k: v
        for k, v in (current.metadata.get("model_requests") or {}).items()
        if not str(k).startswith("fixture_inventory_")
    }
    assert len(store.repository.list_recent()) == 1

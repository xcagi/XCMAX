from __future__ import annotations

import copy
import json
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from app.application.agent_orchestrator.run_models import AgentRun
from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
from app.infrastructure.xiaox.binding import XiaoxBindingError, XiaoxBindingStore
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor


def make_binding(
    actor,
    *,
    runtime_config=None,
    goal_bound=True,
    completion_mode="auto",
    **context,
):
    repository = SQLAlchemyAgentRunRepository(session_factory=actor.factory)
    run = AgentRun(user_id=str(actor.user_id), message="查询并生成报告", status="running")
    run.metadata["runtime_context"] = {**actor.context, **context}
    from app.domain.task_lifecycle.agent_runtime_contract import build_goal_contract

    run.metadata["runtime_completion_mode"] = completion_mode
    if goal_bound:
        contract = build_goal_contract(run)
        run.metadata.update(runtime_goal_contract=contract, runtime_goal_digest=contract["digest"])
    repository.save(run)
    store = XiaoxBindingStore(repository)
    grant = store.create(run.run_id, runtime_config=runtime_config)
    store.update(run.run_id, lambda _run, metadata: metadata.update(deadline_at=time.time() + 60))
    return store, run, grant


def test_grants_survive_repository_reopen_and_separate_audiences(trusted_actor):
    actor = trusted_actor()
    store, run, grant = make_binding(actor)
    persisted = json.dumps(store.repository.get(run.run_id).to_dict())
    assert grant.mcp_token not in persisted
    assert grant.model_token not in persisted
    reopened = XiaoxBindingStore(SQLAlchemyAgentRunRepository(session_factory=actor.factory))
    assert reopened.authenticate(grant.mcp_token, "mcp").run_id == run.run_id
    assert reopened.authenticate(grant.model_token, "model").run_id == run.run_id
    with pytest.raises(XiaoxBindingError, match="调用通道"):
        reopened.authenticate(grant.model_token, "mcp")


@pytest.mark.parametrize("level", [1, 2])
def test_enterprise_intelligence_limits_new_business_calls(trusted_actor, level):
    store, run, grant = make_binding(trusted_actor(), execution_autonomy_level=level)
    kwargs = {
        "action": "execute",
        "params": {},
        "read_only": False,
        "generation": grant.binding.metadata["generation"],
    }
    with pytest.raises(XiaoxBindingError) as error:
        store.claim_call(run.run_id, "workflow", tool_id="xcmax_workflow", **kwargs)
    assert error.value.code == "autonomy_level_denied"
    with pytest.raises(XiaoxBindingError) as error:
        store.claim_call(run.run_id, "arbitrary-employee", tool_id="employee", **kwargs)
    assert error.value.code == "autonomy_level_denied"
    artifact, created = store.claim_call(
        run.run_id, "isolated-file", tool_id="employee", isolated_artifact=True, **kwargs
    )
    assert created and not artifact["read_only"] and artifact["isolated_artifact"]
    store.record_call(
        run.run_id,
        "isolated-file",
        child_run_id="isolated-child",
        receipt={
            "task_id": artifact["child_task_id"],
            "run_id": "isolated-child",
            "status": "completed",
        },
    )
    if level == 2:
        call, created = store.claim_call(run.run_id, "first", tool_id="customer", **kwargs)
        assert created
        replay, created = store.claim_call(run.run_id, "retry", tool_id="customer", **kwargs)
        assert not created and replay == call
        with pytest.raises(XiaoxBindingError) as error:
            store.claim_call(run.run_id, "second", tool_id="orders", **kwargs)
        assert error.value.code == "autonomy_level_denied"


def test_completed_child_artifacts_surface_on_the_parent_run(trusted_actor):
    store, run, grant = make_binding(trusted_actor())
    generation = grant.binding.metadata["generation"]
    call, _ = store.claim_call(
        run.run_id, "report", tool_id="shipment_orders", action="generate", params={},
        read_only=True, generation=generation,
    )
    child_id = "run-child-report"
    child = AgentRun(user_id=run.user_id, message="生成发货单", status="completed", run_id=child_id)
    child.metadata["runtime_context"] = {"tenant_id": run.metadata["runtime_context"]["tenant_id"]}
    from app.application.agent_orchestrator.run_models import AgentArtifact

    child.artifacts.append(AgentArtifact(
        artifact_type="file",
        name="发货单.xlsx",
        uri=f"/api/agent/runs/{child_id}/artifacts/art-1",
        metadata={"run_id": child_id, "sha256": "a" * 64},
    ))
    store.repository.save(child)
    store.record_call(
        run.run_id,
        "report",
        child_run_id=child_id,
        receipt={"task_id": call["child_task_id"], "run_id": child_id, "status": "completed"},
    )
    persisted = store.repository.get(run.run_id)
    assert [artifact.name for artifact in persisted.artifacts] == ["发货单.xlsx"]
    assert persisted.metadata["artifact_count"] == 1


def test_concurrent_coordinators_and_stale_cleanup_are_fenced(trusted_actor):
    store, run, grant = make_binding(trusted_actor())
    with pytest.raises(XiaoxBindingError) as error:
        store.create(run.run_id)
    assert error.value.code == "binding_conflict"
    generation = grant.binding.metadata["generation"]
    store.close(run.run_id, "finalizing", generation=generation, release_coordinator=False)
    with pytest.raises(XiaoxBindingError) as error:
        store.create(run.run_id)
    assert error.value.code == "binding_conflict"
    store.close(run.run_id, "waiting_user", generation=generation)
    replacement = store.create(run.run_id)
    store.close(run.run_id, "cancelled", generation=generation)
    assert store.authenticate(replacement.model_token, "model").run_id == run.run_id
    with pytest.raises(XiaoxBindingError):
        store.authenticate(grant.model_token, "model")


def test_expiry_revocation_and_runtime_changes_fail_closed(trusted_actor, monkeypatch):
    actor = trusted_actor()
    store, run, grant = make_binding(actor)
    from app.infrastructure.xiaox import binding as xiaox_binding

    monkeypatch.setattr(
        xiaox_binding.time, "time", lambda: grant.binding.metadata["expires_at"] + 1
    )
    with pytest.raises(XiaoxBindingError) as error:
        store.authenticate(grant.mcp_token)
    assert error.value.code == "token_expired"
    store.close(run.run_id)
    with pytest.raises(XiaoxBindingError):
        store.authenticate(grant.mcp_token)
    next_grant = store.create(run.run_id)
    store.close(run.run_id, generation=next_grant.binding.metadata["generation"])
    with pytest.raises(XiaoxBindingError) as error:
        store.create(run.run_id, runtime_config={"model": "another-model"})
    assert error.value.code == "runtime_changed"


def test_scope_rebuilt_for_each_request_and_reset_after_exception(trusted_actor):
    from app.infrastructure.aiopen.principal_context import current_screen_principal
    from app.infrastructure.tenant_scope import current_tenant_id, owned_tenant_scope
    from app.request_active_mod_ctx import (
        get_request_active_mod_id,
        reset_request_active_mod_id,
        set_request_active_mod_id,
    )

    store, _, grant = make_binding(trusted_actor(tenant_id=7))
    token = set_request_active_mod_id("ambient-other-mod")
    try:
        with owned_tenant_scope(999):
            with pytest.raises(RuntimeError):
                with store.scope(grant.mcp_token) as binding:
                    assert current_tenant_id() == 7
                    assert current_screen_principal().principal_id == binding.run.user_id
                    assert get_request_active_mod_id() == ""
                    raise RuntimeError("callback failed")
            assert current_tenant_id() == 999
        assert get_request_active_mod_id() == "ambient-other-mod"
    finally:
        reset_request_active_mod_id(token)


def test_disabled_actor_and_cleared_conversation_invalidate_grants(trusted_actor):
    from app.db.models import AIConversationSession
    from app.db.models.user import User
    from app.domain.shared_services.conversation_service import lock_conversation_session

    actor = trusted_actor()
    with actor.factory.begin() as db:
        lock_conversation_session(
            db, session_id="original-chat", user_id=actor.user_id, create=True
        )
    store, _, grant = make_binding(actor, conversation_id="original-chat", _conversation_revision=0)
    with actor.factory.begin() as db:
        db.query(AIConversationSession).filter_by(session_id="original-chat").update(
            {"revision": 1}
        )
    with pytest.raises(XiaoxBindingError) as error:
        store.authenticate(grant.mcp_token)
    assert error.value.code == "conversation_changed"
    other, _, other_grant = make_binding(actor)
    with actor.factory.begin() as db:
        db.get(User, actor.user_id).is_active = False
    with pytest.raises(XiaoxBindingError) as error:
        other.authenticate(other_grant.mcp_token)
    assert error.value.code == "owner_changed"


def test_effect_identity_is_server_owned_across_changed_model_call_ids(trusted_actor):
    store, run, grant = make_binding(
        trusted_actor(),
    )
    kwargs = {
        "tool_id": "customers",
        "action": "create",
        "params": {"unit_name": "fixture"},
        "read_only": False,
        "generation": grant.binding.metadata["generation"],
    }
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [
            pool.submit(store.claim_call, run.run_id, call_id, **kwargs) for call_id in ("a", "b")
        ]
        first, second = [future.result() for future in futures]
    assert first[0]["child_task_id"] == second[0]["child_task_id"]
    assert sum(created for _, created in (first, second)) == 1
    with pytest.raises(XiaoxBindingError) as error:
        store.claim_call(run.run_id, "a", **{**kwargs, "params": {"unit_name": "different"}})
    assert error.value.code == "call_conflict"


@pytest.mark.parametrize(
    "changed",
    [None, [{"tool_id": "customers", "action": "create", "params": {"unit_name": "changed"}}]],
)
def test_goal_cannot_change_after_grant_even_after_repository_reopen(trusted_actor, changed):
    actor = trusted_actor()
    store, run, grant = make_binding(
        actor,
    )
    parent = store.repository.get(run.run_id)
    if changed is None:
        parent.metadata.pop("runtime_goal_contract")
    else:
        parent.message = "已被替换的原始目标"
    store.repository.save(parent)
    reopened = XiaoxBindingStore(SQLAlchemyAgentRunRepository(session_factory=actor.factory))
    for check in (
        lambda: reopened.authenticate(grant.mcp_token),
        lambda: reopened.receipt_snapshot(run.run_id),
        lambda: reopened.create(run.run_id),
    ):
        with pytest.raises(XiaoxBindingError) as error:
            check()
        assert error.value.code == "goal_changed"


def test_missing_goal_never_claims_an_effect(trusted_actor):
    store, run, grant = make_binding(trusted_actor(), goal_bound=False)
    options = {
        "tool_id": "customers",
        "action": "create",
        "params": {"unit_name": "fixture"},
        "read_only": False,
        "generation": grant.binding.metadata["generation"],
    }
    with pytest.raises(XiaoxBindingError) as error:
        store.claim_call(run.run_id, "unfrozen-effect", **options)
    assert error.value.code == "goal_required"
    assert store.get(run.run_id).metadata["calls"] == {}


@pytest.mark.parametrize("goal_mode", [None, "reply"])
def test_missing_goal_or_reply_mode_cannot_authorize_writes(trusted_actor, goal_mode):
    store, run, grant = make_binding(
        trusted_actor(), goal_bound=goal_mode is not None, completion_mode=goal_mode or "auto"
    )
    with pytest.raises(XiaoxBindingError) as error:
        store.claim_call(
            run.run_id,
            "unexpected-write",
            tool_id="customers",
            action="create",
            params={"unit_name": "fixture"},
            read_only=False,
            generation=grant.binding.metadata["generation"],
        )
    assert error.value.code == ("goal_required" if goal_mode is None else "goal_mismatch")
    assert store.get(run.run_id).metadata["calls"] == {}


def test_pending_cancel_blocks_new_actions_even_before_run_status_changes(trusted_actor):
    store, run, grant = make_binding(trusted_actor())
    store.repository.request_task_control(run.run_id, "cancel", requested_by=run.user_id)
    with pytest.raises(XiaoxBindingError) as error:
        store.authenticate(grant.mcp_token)
    assert error.value.code == "cancelled"


def test_child_budget_shares_model_reservations_and_settles_only_once(trusted_actor):
    store, run, grant = make_binding(
        trusted_actor(),
    )

    def budget(parent, metadata):
        parent.metadata["ai_cost_budget_units"] = 10
        parent.metadata["ai_cost_units_total"] = 2
        parent.metadata["reserved_cost_units"] = 3  # Concurrent model request's reservation.

    store.update(run.run_id, budget)
    options = {
        "tool_id": "customers",
        "action": "create",
        "params": {"unit_name": "fixture"},
        "read_only": False,
        "generation": grant.binding.metadata["generation"],
        "cost_units": 2,
    }
    call, created = store.claim_call(run.run_id, "a", **options)
    assert created and call["budget_units"] == call["reservation_units"] == 5
    assert store.get(run.run_id).run.metadata["reserved_cost_units"] == 8
    with pytest.raises(XiaoxBindingError) as error:
        store.claim_call(run.run_id, "other", **{**options, "params": {"unit_name": "another"}})
    assert error.value.code == "call_in_progress"
    store.record_call(run.run_id, "a", child_run_id="fixture-budget-child")
    receipt = {
        "task_id": call["child_task_id"],
        "run_id": "fixture-budget-child",
        "status": "completed",
        "ai_cost_units_total": 4,
    }
    for call_id in ("a", "a"):
        store.record_call(run.run_id, call_id, receipt=receipt)
    alias, created = store.claim_call(run.run_id, "new-model-call-id", **options)
    assert not created and alias["accounted_cost_units"] == 4
    store.record_call(run.run_id, "new-model-call-id", receipt=receipt)
    parent = store.get(run.run_id)
    assert parent.run.metadata["ai_cost_units_total"] == 6
    assert parent.run.metadata["reserved_cost_units"] == 3
    with pytest.raises(XiaoxBindingError) as error:
        store.claim_call(
            run.run_id, "over-budget", **{**options, "params": {"unit_name": "another"}}
        )
    assert error.value.code == "budget_exceeded"


def test_unknown_child_cost_stays_reserved_and_forbids_replay(trusted_actor):
    store, run, grant = make_binding(
        trusted_actor(),
    )
    store.update(
        run.run_id, lambda parent, metadata: parent.metadata.update(ai_cost_budget_units=10)
    )
    call, _ = store.claim_call(
        run.run_id,
        "a",
        tool_id="customers",
        action="create",
        params={},
        read_only=False,
        generation=grant.binding.metadata["generation"],
        cost_units=2,
    )
    store.record_call(
        run.run_id,
        "a",
        receipt={
            "task_id": call["child_task_id"],
            "run_id": "",
            "status": "unknown",
            "ai_cost_units_total": 3,
        },
    )
    parent = store.get(run.run_id)
    assert parent.run.metadata["ai_cost_units_total"] == 3
    assert parent.run.metadata["reserved_cost_units"] == 7
    with pytest.raises(XiaoxBindingError) as error:
        store.check_current(run.run_id)
    assert error.value.code == "reconciliation_required"


def test_real_model_admission_and_child_claim_share_one_budget(
    trusted_actor, monkeypatch, tmp_path
):
    from fastapi import HTTPException

    from app.infrastructure.billing.model_reservation import reserve_model_usage
    from app.infrastructure.xiaox.model_gateway import _claim, _finish
    from app.infrastructure.xiaox.policy import ModelRoute

    monkeypatch.setenv("MODEL_USAGE_LEDGER_PATH", str(tmp_path / "model-usage.json"))
    monkeypatch.setenv("MODEL_USAGE_WALLET_BACKEND", "audit")
    route = ModelRoute(
        base_url="http://127.0.0.1:9901/v1",
        model="fixture-local",
        provider_id="local",
        upstream_vendor="fixture",
        context_window=1000,
        max_output_tokens=100,
    )
    store, run, grant = make_binding(
        trusted_actor(),
        runtime_config=route.runtime_identity(),
    )
    store.update(
        run.run_id, lambda parent, metadata: parent.metadata.update(ai_cost_budget_units=10)
    )
    _, amount = _claim(store, grant.model_token, route, "m1")
    assert store.get(run.run_id).run.metadata["reserved_cost_units"] == amount
    reserve_model_usage(
        usage_key="fixture-model-one",
        run_id=run.run_id,
        user_id=run.user_id,
        provider_id=route.provider_id,
        model=route.model,
        token_ceiling=route.context_window,
    )
    _finish(
        store,
        run.run_id,
        "m1",
        usage={"prompt_tokens": 20, "completion_tokens": 5, "total_tokens": 25},
        usage_key="fixture-model-one",
    )
    spent = store.get(run.run_id).run.metadata["ai_cost_units_total"]
    child, _ = store.claim_call(
        run.run_id,
        "child",
        tool_id="customers",
        action="create",
        params={},
        read_only=False,
        generation=grant.binding.metadata["generation"],
        cost_units=2,
    )
    assert child["budget_units"] == 10 - spent
    with pytest.raises(HTTPException) as error:
        _claim(store, grant.model_token, route, "m2")
    assert error.value.status_code == 402
    store.record_call(
        run.run_id,
        "child",
        child_run_id="fixture-budget-child",
        receipt={
            "task_id": child["child_task_id"],
            "run_id": "fixture-budget-child",
            "status": "completed",
            "ai_cost_units_total": 2,
        },
    )
    _claim(store, grant.model_token, route, "m2")
    assert store.get(run.run_id).run.metadata["ai_cost_units_total"] == spent + 2
    assert store.get(run.run_id).run.metadata["reserved_cost_units"] == amount


def test_unscoped_admin_does_not_inherit_other_tenant_context(trusted_actor):
    from app.infrastructure.tenant_scope import current_tenant_id, owned_tenant_scope

    store, _, grant = make_binding(trusted_actor(tenant_id=None, role="admin", tier="admin"))
    with store.scope(grant.mcp_token):
        assert current_tenant_id() is None
    with owned_tenant_scope(999):
        with pytest.raises(XiaoxBindingError) as error:
            with store.scope(grant.mcp_token):
                pytest.fail("ambient tenant inherited")
        assert error.value.code == "scope_conflict"


@pytest.mark.parametrize("action", ["cancel", "pause"])
def test_native_ancestor_controls_revoke_child_callback_authority(trusted_actor, action):
    actor = trusted_actor()
    repository = SQLAlchemyAgentRunRepository(session_factory=actor.factory)
    parent = AgentRun(user_id=str(actor.user_id), message="native parent", status="running")
    parent.metadata["runtime_context"] = actor.context
    repository.save(parent)
    store, _, grant = make_binding(actor, parent_run_id=parent.run_id)
    repository.request_task_control(parent.run_id, action, requested_by=parent.user_id)
    with pytest.raises(XiaoxBindingError) as error:
        store.authenticate(grant.mcp_token)
    assert error.value.code == ("cancelled" if action == "cancel" else "paused")


def test_missing_ancestor_cannot_create_a_runtime_grant(trusted_actor):
    with pytest.raises(XiaoxBindingError) as error:
        make_binding(trusted_actor(), parent_run_id="missing-native-parent")
    assert error.value.code == "owner_changed"


@pytest.mark.parametrize("prefix", ["codex_", "xiaox_"])
def test_child_identity_alias_reuses_original_reservation(trusted_actor, prefix):
    store, run, grant = make_binding(trusted_actor())
    kwargs = {
        "tool_id": "customers",
        "action": "create",
        "params": {"unit_name": "legacy"},
        "read_only": False,
        "generation": grant.binding.metadata["generation"],
        "cost_units": 5,
    }
    first, created = store.claim_call(run.run_id, "a", **kwargs)
    assert created and first["child_task_id"].startswith("codex_")

    def intermediate_build(_run, metadata):
        original = metadata["calls"]["a"]
        original["child_task_id"] = prefix + first["child_task_id"].removeprefix("codex_")

    store.update(run.run_id, intermediate_build)
    snapshot = store.get(run.run_id)
    prior = snapshot.metadata["calls"]["a"]
    duplicate, created = store.claim_call(run.run_id, "b", **kwargs)
    assert not created and duplicate == prior
    assert (
        store.get(run.run_id).run.metadata["reserved_cost_units"]
        == (snapshot.run.metadata["reserved_cost_units"])
    )


def test_split_child_identities_block_replay_without_mutation(trusted_actor):
    store, run, grant = make_binding(trusted_actor())
    kwargs = {
        "tool_id": "customers",
        "action": "create",
        "params": {"unit_name": "split"},
        "read_only": False,
        "generation": grant.binding.metadata["generation"],
    }
    first, _ = store.claim_call(run.run_id, "a", **kwargs)

    def split(_run, metadata):
        other = copy.deepcopy(first)
        other["child_task_id"] = "xiaox_" + first["child_task_id"].removeprefix("codex_")
        metadata["calls"]["b"] = other

    store.update(run.run_id, split)
    before = store.repository.get(run.run_id).to_dict()
    for call_id in ("a", "c"):
        with pytest.raises(XiaoxBindingError) as error:
            store.claim_call(run.run_id, call_id, **kwargs)
        assert error.value.code == "reconciliation_required"
        assert store.repository.get(run.run_id).to_dict() == before


@pytest.mark.parametrize("mixed", [False, True])
def test_unmigrated_binding_cannot_be_recreated_or_closed(trusted_actor, mixed):
    import hashlib
    import secrets

    actor = trusted_actor()
    repository = SQLAlchemyAgentRunRepository(session_factory=actor.factory)
    run = AgentRun(user_id=str(actor.user_id), message="旧版本在途任务", status="running")
    run.intent = "codex.runtime"
    run.metadata.update(runtime_context=dict(actor.context), runtime_type="codex")
    token = f"{run.run_id}.{secrets.token_urlsafe(32)}"
    legacy = {
        "version": 1,
        "generation": 1,
        "coordinator_active": True,
        "revoked": False,
        "expires_at": time.time() + 900,
        "token_hashes": {"mcp": hashlib.sha256(token.encode()).hexdigest()},
        "calls": {},
    }
    # The row starts in the pre-migration representation. Removing a live
    # binding from an already persisted current run is correctly forbidden.
    run.metadata["codex_runtime"] = copy.deepcopy(legacy)
    if mixed:
        run.metadata["xiaox_runtime"] = copy.deepcopy(legacy)
    repository.save(run)
    store = XiaoxBindingStore(repository)
    before = store.repository.get(run.run_id).to_dict()
    for operation in (
        lambda: store.get(run.run_id),
        lambda: store.authenticate(token),
        lambda: store.create(run.run_id),
        lambda: store.close(run.run_id),
    ):
        with pytest.raises(XiaoxBindingError) as error:
            operation()
        assert error.value.code == "runtime_migration_required"
        assert store.repository.get(run.run_id).to_dict() == before


@pytest.mark.parametrize("version", [2, True, "1", None])
def test_unsupported_saved_binding_cannot_be_reissued_or_projected(trusted_actor, version):
    actor = trusted_actor()
    store, run, grant = make_binding(actor)
    store.update(run.run_id, lambda _run, metadata: metadata.update(version=version))
    reopened = XiaoxBindingStore(SQLAlchemyAgentRunRepository(session_factory=actor.factory))
    for check in (
        lambda: reopened.authenticate(grant.mcp_token),
        lambda: reopened.receipt_snapshot(run.run_id),
    ):
        with pytest.raises(XiaoxBindingError) as error:
            check()
        assert error.value.code == "runtime_contract_unsupported"
    # Stopping and reading original history remain available across upgrades.
    reopened.close(run.run_id, "interrupted")
    with pytest.raises(XiaoxBindingError) as error:
        reopened.create(run.run_id)
    assert error.value.code == "runtime_contract_unsupported"
    assert reopened.get(run.run_id).metadata["version"] == version


@pytest.mark.parametrize("change", ["revoke", "expire", "scope"])
def test_delegated_key_revocation_invalidates_both_runtime_audiences(
    trusted_actor, tmp_path, monkeypatch, change
):
    from app.application.aiopen import service
    from app.application.aiopen.runtime import ApiKeyRegistry, RuntimeState
    from app.domain.aiopen.principal import ScreenPrincipal

    actor = trusted_actor()
    now = [100.0]
    path = tmp_path / "keys.json"

    def registry():
        return ApiKeyRegistry(
            RuntimeState({}), lambda: "", lambda _: "fixture", lambda: now[0], lambda: path
        )

    issuer = registry()
    verifier = registry()
    monkeypatch.setattr(service, "_keys", verifier)
    issued = issuer.generate(
        principal=ScreenPrincipal.from_ids(actor.user_id, actor.context.get("tenant_id")),
        scopes=["capability.customers.list"],
        expires_at=200.0,
        execution_context=actor.context,
    )
    assert "execution_context" not in issued
    context = verifier.resolve_execution_context(issued["key"])
    assert context is not None
    assert verifier.permits_execution(context, "customers", "list")
    assert not verifier.permits_execution(context, "customers", "create")
    store, run, grant = make_binding(actor, **context)
    assert store.authenticate(grant.mcp_token, "mcp").run_id == run.run_id
    assert store.authenticate(grant.model_token, "model").run_id == run.run_id

    if change == "revoke":
        assert issuer.revoke(issued["key"])
    elif change == "expire":
        now[0] = 200.0
    else:
        entries = json.loads(path.read_text(encoding="utf-8"))
        entries[issued["key"]]["scopes"] = ["capability.customers.create"]
        path.write_text(json.dumps(entries), encoding="utf-8")

    assert not verifier.execution_context_current(context)
    for token, audience in ((grant.mcp_token, "mcp"), (grant.model_token, "model")):
        with pytest.raises(XiaoxBindingError) as error:
            store.authenticate(token, audience)
        assert error.value.code == "owner_changed"
    store.close(run.run_id, "waiting_user")
    with pytest.raises(XiaoxBindingError) as error:
        store.create(run.run_id)
    assert error.value.code == "owner_changed"


def _binding_with_observed_time(actor, *, legacy=False):
    """Use the original host callbacks; these records contain no business verdict."""
    from app.application.agent_orchestrator.budget import record_runtime_time
    from app.application.agent_runtime.verification_budget import initialize_verification_budget

    store, run, grant = make_binding(
        actor, runtime_config={} if legacy else {"max_active_seconds": 40.0}
    )

    def observed(parent, metadata):
        # An original pre-interval binding first persisted its scalar budget;
        # do not delete a newer time ledger to manufacture that historical shape.
        metadata["runtime_config"].setdefault("max_active_seconds", 40.0)
        initialize_verification_budget(
            parent, metadata, context_window=32000, max_model_calls=24, total_seconds=40.0
        )
        if legacy:
            # This is the pre-upgrade representation written by the original
            # runtime; its accumulated use must survive the first new fold.
            metadata["active_seconds"] = 7.0
        else:
            record_runtime_time(metadata, 100.0, 107.0)

    store.update(run.run_id, observed)
    return store, run, grant


@pytest.mark.parametrize("save_kind", ["save", "save_if_unchanged"])
@pytest.mark.parametrize(
    "damage",
    [
        "usage",
        "history",
        "limit",
        "verification",
        "ancestry",
        "active_start_deleted",
        "active_start_advanced",
        "deadline",
        "execution_deadline",
    ],
)
def test_original_time_authority_cannot_be_refilled_by_ordinary_sql_save(
    trusted_actor, save_kind, damage
):
    store, run, _grant = _binding_with_observed_time(trusted_actor())
    started = time.time() - 1.0
    store.update(
        run.run_id,
        lambda _run, metadata: metadata.update(
            active_started_at=started,
            deadline_at=started + 33.0,
            execution_deadline_at=started + 23.0,
        ),
    )
    original = store.repository.get(run.run_id)
    changed = copy.deepcopy(original)
    metadata = changed.metadata["xiaox_runtime"]
    if damage == "usage":
        metadata["active_seconds"] = 0.0
    elif damage == "history":
        metadata.pop("active_budget")
    elif damage == "limit":
        metadata["runtime_config"]["max_active_seconds"] = 80.0
    elif damage == "verification":
        metadata["verification_budget"]["seconds"] = 0.0
    elif damage == "ancestry":
        changed.metadata["runtime_context"]["root_run_id"] = "unrelated-original-task"
    elif damage == "active_start_deleted":
        metadata.pop("active_started_at")
    elif damage == "active_start_advanced":
        metadata["active_started_at"] = started + 1.0
    elif damage == "deadline":
        metadata["deadline_at"] += 100.0
    else:
        metadata["execution_deadline_at"] += 100.0
    with pytest.raises(ValueError):
        if save_kind == "save":
            store.repository.save(changed)
        else:
            store.repository.save_if_unchanged(changed, original)
    assert store.repository.get(run.run_id).to_dict() == original.to_dict()


@pytest.mark.parametrize(
    "damage", ["usage", "removed_usage", "verification", "removed_verification", "removed_limit"]
)
def test_pre_upgrade_time_and_review_reserve_cannot_be_reset_before_first_fold(
    trusted_actor, damage
):
    from app.application.agent_orchestrator.budget import fold_runtime_time, runtime_time_remaining

    store, run, _grant = _binding_with_observed_time(trusted_actor(), legacy=True)
    original = store.repository.get(run.run_id)
    assert "active_budget" not in original.metadata["xiaox_runtime"]
    changed = copy.deepcopy(original)
    metadata = changed.metadata["xiaox_runtime"]
    if damage == "usage":
        metadata["active_seconds"] = 0.0
    elif damage == "removed_usage":
        metadata.pop("active_seconds")
    elif damage == "verification":
        metadata["verification_budget"]["seconds"] = 0.0
    elif damage == "removed_verification":
        metadata.pop("verification_budget")
    else:
        metadata["runtime_config"].pop("max_active_seconds")
    with pytest.raises(ValueError):
        store.repository.save(changed)
    assert store.repository.get(run.run_id).to_dict() == original.to_dict()

    # A read with no new activity preserves the historical snapshot. An explicit
    # host fold can migrate the representation, never the balance.
    assert store.reconcile_active_time(run.run_id).run.to_dict() == original.to_dict()
    binding = store.update(
        run.run_id,
        lambda parent, metadata: fold_runtime_time(store.repository, parent, metadata),
    )
    assert binding.metadata["active_seconds"] == 7.0
    assert binding.metadata["active_budget"]["initial_seconds"] == 7.0
    assert runtime_time_remaining(binding.run, binding.metadata) == 23.0
    assert runtime_time_remaining(binding.run, binding.metadata, verification=True) == 33.0


def test_explicit_zero_time_limit_does_not_disable_original_admission(trusted_actor):
    store, run, grant = _binding_with_observed_time(trusted_actor())
    narrowed = store.repository.get(run.run_id)
    narrowed.metadata["xiaox_runtime"]["runtime_config"]["max_active_seconds"] = 0.0
    store.repository.save(narrowed)
    before = store.repository.get(run.run_id)
    with pytest.raises(XiaoxBindingError) as error:
        store.check_current(run.run_id, generation=grant.binding.metadata["generation"])
    assert error.value.code == "runtime_budget_exhausted"
    assert store.repository.get(run.run_id).metadata["xiaox_runtime"]["active_seconds"] == 7.0
    assert store.repository.get(run.run_id).metadata["xiaox_runtime"]["calls"] == {}
    assert before.metadata["xiaox_runtime"]["verification_budget"]["seconds"] == 10.0


def _original_timed_call(trusted_actor, monkeypatch, tmp_path):
    from app.application.agent_orchestrator.budget import prepare_child_time, time_budget_write
    from tests.test_application.test_task_dispatcher import _admit_deferred_timed_child
    from tests.test_application.test_xiaox_plan_revisions import _time_budget_bridge

    setup = _time_budget_bridge(trusted_actor, monkeypatch, tmp_path)
    child = _admit_deferred_timed_child(setup, monkeypatch)
    with time_budget_write(child.run_id):
        prepare_child_time(setup.store.repository, child)
        setup.store.repository.save(child)
    assert child.metadata["execution"]["active_time"]["segments"] == []
    return setup, child


@pytest.mark.parametrize("save_kind", ["save", "save_if_unchanged"])
@pytest.mark.parametrize("change", ["delete_call", "child_run", "child_task", "child_source"])
def test_original_time_child_binding_cannot_be_removed_or_reassigned_by_sql_save(
    trusted_actor, monkeypatch, tmp_path, save_kind, change
):
    setup, child = _original_timed_call(trusted_actor, monkeypatch, tmp_path)
    repository = setup.store.repository
    original = repository.get(child.run_id if change == "child_source" else setup.run.run_id)
    changed = copy.deepcopy(original)
    if change == "child_source":
        changed.metadata["runtime_context"]["source"] = "agent"
    else:
        calls = changed.metadata["xiaox_runtime"]["calls"]
        if change == "delete_call":
            calls.pop("deferred-read")
        elif change == "child_run":
            calls["deferred-read"]["child_run_id"] = "another-original-run"
        else:
            calls["deferred-read"]["child_task_id"] = "another-original-task"
        assert (
            changed.metadata["xiaox_runtime"]["active_budget"]
            == (original.metadata["xiaox_runtime"]["active_budget"])
        )
    with pytest.raises(ValueError):
        if save_kind == "save":
            repository.save(changed)
        else:
            repository.save_if_unchanged(changed, original)
    assert repository.get(original.run_id).to_dict() == original.to_dict()


def test_original_time_call_binding_allows_receipt_progress_and_next_admission(
    trusted_actor, monkeypatch, tmp_path
):
    from tests.test_application.test_task_dispatcher import _admit_deferred_timed_child

    setup, child = _original_timed_call(trusted_actor, monkeypatch, tmp_path)
    store = setup.store
    first = store.receipt_snapshot(setup.run.run_id)[0]
    assert first["child_run_id"] == child.run_id
    cancelled = setup.bridge.orchestrator.cancel_run(child.run_id, requested_by=setup.run.user_id)
    assert cancelled.status == "cancelled"
    progress = store.receipt_snapshot(setup.run.run_id)[0]
    assert progress["state"] == "cancelled"
    assert progress["receipt"]["child_updated_at"] == store.repository.get(child.run_id).updated_at
    assert progress["child_task_id"] == first["child_task_id"]
    assert progress["child_run_id"] == first["child_run_id"]
    later = _admit_deferred_timed_child(setup, monkeypatch, call_id="next-admission")
    assert later.run_id != child.run_id
    binding = store.reconcile_active_time(setup.run.run_id)
    assert set(binding.metadata["calls"]) == {"deferred-read", "next-admission"}
    assert binding.metadata["calls"]["deferred-read"]["child_run_id"] == child.run_id
    assert binding.metadata["calls"]["next-admission"]["child_run_id"] == later.run_id
    assert binding.metadata["active_seconds"] == 0.0
    assert binding.metadata["active_reserved_seconds"] == 0.0


@pytest.mark.parametrize("save_kind", ["save", "save_if_unchanged"])
@pytest.mark.parametrize("archive", ["move", "mixed", "foreign", "empty", "null", "marker"])
def test_historical_time_and_calls_remain_quarantined_across_sql_saves(
    trusted_actor, save_kind, archive
):
    from app.application.agent_orchestrator.budget import time_budget_write

    store, run, grant = _binding_with_observed_time(trusted_actor())
    store.claim_call(
        run.run_id,
        "original",
        tool_id="customers",
        action="list",
        params={},
        read_only=True,
        generation=grant.binding.metadata["generation"],
    )
    original = store.repository.get(run.run_id)

    def persist(candidate, expected):
        if save_kind == "save":
            store.repository.save(candidate)
        else:
            assert store.repository.save_if_unchanged(candidate, expected)

    # Namespace changes cannot discard the original call even before quarantine.
    damaged = copy.deepcopy(original)
    damaged.metadata["codex_runtime"] = damaged.metadata.pop("xiaox_runtime")
    damaged.metadata["codex_runtime"]["calls"].clear()
    with pytest.raises(ValueError):
        persist(damaged, original)
    assert store.repository.get(run.run_id).to_dict() == original.to_dict()

    saved = copy.deepcopy(original)
    if archive == "marker":
        saved.intent = "codex.runtime"
        saved.metadata.update(runtime_type="codex", _codex_history=[])
        saved.final_output["codex_result"] = {"original": "receipt"}
    else:
        saved.metadata["codex_runtime"] = copy.deepcopy(saved.metadata["xiaox_runtime"])
        if archive == "move":
            saved.metadata.pop("xiaox_runtime")
        elif archive == "foreign":
            saved.metadata["codex_runtime"] = {"calls": {"old": {"state": "unknown"}}}
        elif archive == "empty":
            saved.metadata["codex_runtime"] = {}
        elif archive == "null":
            saved.metadata["codex_runtime"] = None
    persist(saved, original)
    saved = store.repository.get(run.run_id)
    ledger_key = "xiaox_runtime" if "xiaox_runtime" in saved.metadata else "codex_runtime"
    assert saved.metadata[ledger_key] == original.metadata["xiaox_runtime"]
    assert saved.metadata[ledger_key]["active_seconds"] == 7.0

    # Unrelated metadata may advance without altering either original ledger.
    saved.metadata["archive_note"] = "awaiting reconciliation"
    persist(saved, store.repository.get(run.run_id))
    before = store.repository.get(run.run_id)
    for damage in ("erase", "usage", "calls", "child", "alias", "activate"):
        changed = copy.deepcopy(before)
        if damage == "erase":
            changed.metadata.pop(ledger_key)
        elif damage == "usage":
            changed.metadata[ledger_key]["active_seconds"] = 0.0
        elif damage == "calls":
            changed.metadata[ledger_key]["calls"].clear()
        elif damage == "child":
            changed.metadata[ledger_key]["calls"]["original"]["child_task_id"] = "another-task"
        elif damage == "alias":
            changed.metadata["codex_runtime"] = {"replacement": True}
        else:
            changed.metadata.pop("codex_runtime", None)
            changed.metadata.pop("_codex_history", None)
            changed.final_output.pop("codex_result", None)
            changed.intent = "xiaox.runtime"
            changed.metadata["runtime_type"] = "xiaox"
            changed.metadata["xiaox_runtime"] = copy.deepcopy(original.metadata["xiaox_runtime"])
        with pytest.raises(ValueError):
            persist(changed, before)
        assert store.repository.get(run.run_id).to_dict() == before.to_dict()
    # A host time transaction also cannot authorize a protocol migration.
    with time_budget_write(run.run_id), pytest.raises(ValueError):
        persist(changed, before)
    assert store.repository.get(run.run_id).to_dict() == before.to_dict()
    for operation in (
        lambda: store.get(run.run_id),
        lambda: store.authenticate(grant.mcp_token),
        lambda: store.create(run.run_id),
        lambda: store.close(run.run_id),
    ):
        with pytest.raises(XiaoxBindingError) as error:
            operation()
        assert error.value.code == "runtime_migration_required"
        assert store.repository.get(run.run_id).to_dict() == before.to_dict()

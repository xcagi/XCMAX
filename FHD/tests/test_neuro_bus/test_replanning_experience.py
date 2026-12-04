"""SQL source withdrawal, late labels and native revision observations.

Conditional verified-root tests isolate the grader boundary; they do not claim
that the native fixture has completed a real business task.
"""

from __future__ import annotations

import asyncio
import copy
import json
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest
from sqlalchemy import func, select

from app.application import neuro_learning as service
from app.application.agent_orchestrator.task_context import apply_task_context
from app.db.models.agent import AgentRunRecord
from app.db.models.neuro_event_log import NeuroEventLog
from app.db.models.task_lifecycle import TaskLifecycleIdempotency, TaskLifecycleRecord
from app.infrastructure import neuro_learning as storage
from app.neuro_bus.routing import learning_consumer as consumer
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.fixtures.xiaox_goal_review import verifier as verifier
from tests.fixtures.xiaox_http_runtime import dynamic_chat_runtime as dynamic_chat_runtime
from tests.fixtures.xiaox_http_runtime import fixture_goal_review
from tests.fixtures.xiaox_http_runtime import runtime_entry as runtime_entry
from tests.test_application.test_agent_task_admission import (
    admission_sessions as admission_sessions,
)
from tests.test_application.test_xiaox_binding import make_binding
from tests.test_application.test_xiaox_hierarchy_binding import hierarchy_actor as hierarchy_actor
from tests.test_application.test_xiaox_hierarchy_binding import node, revise, revision
from tests.test_neuro_bus.test_learning_sql_recovery import (
    bind_decision,
    complete_native_source,
    rows,
    save_run,
    verified_run,
)
from tests.test_neuro_bus.test_learning_sql_recovery import ledger as ledger


@pytest.fixture
def local_replanning_sources(dynamic_chat_runtime, monkeypatch, tmp_path):
    """Original admission, SQL, MCP and verifier; only external SDK/model I/O is controlled."""
    from app.application.agent_runtime import gateway
    from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest

    state = dynamic_chat_runtime
    factory = state.actor.factory
    for model in (NeuroEventLog, TaskLifecycleIdempotency, TaskLifecycleRecord):
        model.__table__.create(factory.kw["bind"], checkfirst=True)
    store = storage.LearningStore(factory)
    for module in (service, storage, consumer):
        monkeypatch.setattr(module, "get_learning_store", lambda: store)
    monkeypatch.setenv("XCAGI_ROUTING_POLICIES_DIR", str(tmp_path / "policies"))
    state.review = lambda prompt: fixture_goal_review(prompt, kind="read")
    counter = 0

    def script(binding, _text):
        obligations = binding.run.metadata["runtime_goal_contract"]["obligations"]["goals"]
        capability = state.bridge.invoke(
            state.token, "capability_describe", {"tool_id": "products", "action": "query"}
        )["capability"]
        planned = state.bridge.invoke(
            state.token,
            "task_plan_revise",
            {
                "expected_version": 0,
                "parent_node_id": "root",
                "reason": "Use the original frozen obligation and current read capability",
                "strategy": "direct",
                "requirements": [
                    {"requirement_id": goal["goal_id"], "source": goal["source"]}
                    for goal in obligations
                ],
                "nodes": [
                    {
                        "node_id": "inspect",
                        "goal": "Read the current product query result",
                        "kind": "atomic",
                        "covers": [goal["goal_id"] for goal in obligations],
                        "capability": {
                            key: capability[key] for key in ("tool_id", "action", "schema_digest")
                        },
                    }
                ],
            },
        )
        assert planned["planning_only"] and planned["hierarchy"]["version"] == 1
        receipt = state.bridge.invoke(
            state.token,
            "execute_action",
            {
                "tool_id": "products",
                "action": "query",
                "params": {"keyword": "fixture-local-replanning"},
                "call_id": "local-query",
                "schema_digest": capability["schema_digest"],
                "goal_node_id": "inspect",
            },
        )
        assert receipt["verified"] is True, receipt
        state.receipts.append(receipt)
        return "已读取当前产品查询结果。"

    state.script = script

    def build(*, holdout: bool = False):
        nonlocal counter
        # Select request identities before admission. The host still creates and
        # binds every actual root; no stored root or evaluation gate is rewritten.
        while True:
            counter += 1
            context = {**state.actor.context, "turn_id": f"local-replanning-{counter}"}
            seed = {
                key: context.get(key)
                for key in (
                    "tenant_id",
                    "mod_id",
                    "active_mod_id",
                    "employee_id",
                    "parent_run_id",
                    "node_id",
                    "step_id",
                    "turn_id",
                )
            }
            expected_root = (
                "run_codex_" + canonical_digest({**seed, "owner": str(state.actor.user_id)})[:48]
            )
            if consumer._holdout({"extra": {"root_run_id": expected_root}}) is holdout:
                break
        result = asyncio.run(
            gateway.run_runtime_task_async(
                task="查询产品库存",
                system_prompt="依据原始目标与当前权限执行，并独立核对业务结果。",
                runtime_context=context,
                allowed_actions=["products.query"],
                completion_mode="business",
                settings=state.settings,
                _repository=state.repository,
            )
        )
        assert result.get("business_completed") is True, result
        run = state.repository.get(result["run_id"])
        assert run.run_id == run.metadata["task_context"]["root_run_id"] == expected_root
        assert run.metadata.get("replanning_local_outcomes")
        feedback = service.record_verified_run_feedback(run_id=run.run_id, user_id=run.user_id)
        rows = store.replanning_samples(feedback["scope"], limit=500)
        sample = next(row for row in rows if row["extra"]["run_id"] == run.run_id)
        assert service.verify_replanning_sources(
            scope=sample["scope"], event_ids=[sample["event_id"]], store=store
        ) == [sample]
        return sample

    return SimpleNamespace(build=build, store=store, repository=state.repository, runtime=state)


def test_original_local_outcome_writer_reaches_sql_feedback_without_routing_credit(
    local_replanning_sources,
):
    fixture = local_replanning_sources
    sample = fixture.build()
    projection = sample["extra"]["replanning_experience"]
    local = projection["local_outcome"]
    assert sample["purpose"] == "replanning" and sample["eligible"] is False
    assert sample["success"] is True and sample["reward"] is None
    assert projection["training_eligible"] is True
    assert local["status"] == "verified" and local["independent"] is True
    assert local["decision_id"] == sample["extra"]["decision_event_id"]
    assert local["action"] == sample["action"] == "direct"
    run = fixture.repository.get(sample["extra"]["run_id"])
    repeated = service.record_verified_run_feedback(run_id=run.run_id, user_id=run.user_id)
    assert repeated["replanning_inserted"] == 0
    original_result = copy.deepcopy(run.final_output)
    assert service.revoke_learning_evidence(
        identity=sample["extra"],
        event_id=sample["event_id"],
        reason="withdraw original local proof",
    )["ok"]
    assert not service.verify_replanning_sources(
        scope=sample["scope"], event_ids=[sample["event_id"]], store=fixture.store
    )
    assert fixture.repository.get(run.run_id).final_output == original_result


@pytest.mark.parametrize("missing", ["verification_model_request", "child_verification"])
def test_original_local_outcome_loses_training_authority_when_original_source_is_removed(
    local_replanning_sources,
    missing,
):
    from app.domain.task_lifecycle.replanning_outcomes import validated_local_outcome

    fixture = local_replanning_sources
    sample = fixture.build()
    run = fixture.repository.get(sample["extra"]["run_id"])
    decision = run.metadata["replanning_decisions"][0]
    assert validated_local_outcome(run, decision)["success"] is True
    observation = run.metadata["replanning_local_outcomes"][decision["decision_id"]]
    original_result = copy.deepcopy(run.final_output)
    with fixture.runtime.actor.factory.begin() as db:
        record = db.get(AgentRunRecord, run.run_id)
        raw = json.loads(record.payload_json)
        if missing == "verification_model_request":
            del raw["metadata"]["xiaox_runtime"]["model_requests"][
                observation["model_source"]["request_id"]
            ]
            record.payload_json = json.dumps(raw, ensure_ascii=False)
        else:
            # Keep the entire parent and its frozen receipt unchanged. A live
            # child source check must detect withdrawal beyond the parent hash.
            before = record.payload_json
            call = next(iter(raw["metadata"]["xiaox_runtime"]["calls"].values()))
            child = db.get(AgentRunRecord, call["child_run_id"])
            payload = json.loads(child.payload_json)
            assert payload["tool_calls"][0]["metadata"].pop("verification")
            child.payload_json = json.dumps(payload, ensure_ascii=False)
            assert record.payload_json == before
    current = fixture.repository.get(run.run_id)
    invalid = validated_local_outcome(current, current.metadata["replanning_decisions"][0])
    if missing == "verification_model_request":
        assert invalid["status"] == "unknown" and invalid["success"] is None
    else:
        assert invalid["status"] == "verified", "the pure domain cannot read another SQL run"
    assert not service.verify_replanning_sources(
        scope=sample["scope"], event_ids=[sample["event_id"]], store=fixture.store
    )
    assert current.final_output == original_result


@pytest.fixture
def native_source(hierarchy_actor, monkeypatch):
    factory = hierarchy_actor.factory
    for model in (NeuroEventLog, TaskLifecycleIdempotency, TaskLifecycleRecord):
        model.__table__.create(factory.kw["bind"], checkfirst=True)
    for module in (service, storage, consumer):
        monkeypatch.setattr(module, "get_learning_store", lambda: storage.LearningStore(factory))
    bindings, run, grant = make_binding(hierarchy_actor)

    def admit(current, _metadata):
        # The real gateway freezes task identity before any hierarchy revision.
        # make_binding exercises grants directly, so supply that host admission here.
        apply_task_context(current, current.metadata.get("runtime_context"))

    bindings.update(run.run_id, admit, generation=grant.binding.metadata["generation"])
    revised = revise(bindings, run, grant, revision(node())).run
    revised.status = "completed"
    revised.add_event("run.completed")
    bindings.repository.save(revised)
    return storage.LearningStore(factory), bindings.repository.get(run.run_id), factory


def test_native_original_decision_is_durable_unknown_context_not_processor_credit(native_source):
    store, run, _ = native_source
    first = service.record_verified_run_feedback(run_id=run.run_id, user_id=run.user_id)
    assert first["replanning_experiences"] == first["replanning_inserted"] == 1
    assert not service.record_verified_run_feedback(run_id=run.run_id, user_id=run.user_id)[
        "replanning_inserted"
    ]
    samples = store.replanning_samples(first["scope"])
    assert len(samples) == 1
    sample = samples[0]
    experience = sample["extra"]["replanning_experience"]
    original = run.metadata["replanning_decisions"][0]
    assert sample["features"] == original["features"]
    assert experience["decision"]["before_state_sha256"] == original["before_state_sha256"]
    assert experience["root_outcome"]["status"] == "unknown"
    assert experience["local_outcome"]["success"] is None
    assert sample["reward"] is sample["success"] is experience["behavior_probability"] is None
    assert not sample["eligible"] and not experience["training_eligible"]
    assert (
        len(service.verify_replanning_sources(scope=first["scope"], event_ids=[sample["event_id"]]))
        == 1
    )
    consumer.consume_learning_feedback(update_threshold=1)
    reopened = storage.LearningStore(store._factory).state(first["scope"])
    assert len(reopened["replanning_window"]) == 1
    assert not reopened["window"] and not reopened["holdout"] and not reopened.get("candidate")
    assert (
        consumer.consume_learning_feedback(update_threshold=1)["replanning_training"]["reason"]
        == "independent_local_action_attribution_unavailable"
    )
    assert (
        service.recall_replanning_experiences(
            user_id=run.user_id,
            tenant_id=original["tenant_id"],
            mod_id=original["mod_id"],
            allowed_actions={"sales.query"},
        )
        == []
    )


def test_conditional_verified_root_advice_remains_uncredited_scoped_and_revocable(
    native_source, monkeypatch
):
    store, run, _ = native_source
    actual = service._independent_run_outcome(run)
    monkeypatch.setattr(service, "_independent_run_outcome", lambda _: {**actual, "verified": True})
    result = service.record_verified_run_feedback(run_id=run.run_id, user_id=run.user_id)
    sample = store.replanning_samples(result["scope"])[0]
    decision = sample["extra"]["replanning_experience"]["decision"]
    identity = {key: decision[key] for key in ("user_id", "tenant_id", "mod_id")}
    kwargs = {**identity, "allowed_actions": {"sales.query"}}
    advice = service.recall_replanning_experiences(**kwargs)
    assert len(advice) == 1 and advice[0]["root_outcome"]["success"] is True
    assert advice[0]["local_outcome"]["success"] is None
    assert not advice[0]["permission_granted"] and not advice[0]["training_eligible"]
    assert not service.recall_replanning_experiences(**{**kwargs, "allowed_actions": set()})
    assert not service.recall_replanning_experiences(**{**kwargs, "tenant_id": "other"})
    assert not service.revoke_learning_evidence(
        identity={**identity, "user_id": "other"},
        event_id=sample["event_id"],
        reason="wrong source",
    )["ok"]
    assert service.revoke_learning_evidence(
        identity=identity, event_id=sample["event_id"], reason="owner withdrew evidence"
    )["inserted"]
    assert not service.revoke_learning_evidence(
        identity=identity, event_id=sample["event_id"], reason="owner withdrew evidence"
    )["inserted"]
    assert not service.recall_replanning_experiences(**kwargs)
    assert not service.verify_replanning_sources(
        scope=result["scope"], event_ids=[sample["event_id"]]
    )


def test_late_unknown_removes_old_labels_and_invalidates_candidate_lineage(ledger, monkeypatch):
    store, factory = ledger
    run = verified_run(monkeypatch)
    bind_decision(store, run)
    save_run(factory, run)
    result = service.record_verified_run_feedback(run_id=run.run_id, user_id=run.user_id)
    sample = rows(factory)[-1]
    token, state = store.claim(result["scope"])
    artifact = {
        "version": "old",
        "stage": "full",
        "source_manifest": [{"event_id": sample["event_id"]}],
    }
    state.update(
        window=[sample],
        holdout=[sample],
        shadow_window=[sample],
        monitor_window=[sample],
        active_policy=artifact,
        candidate=copy.deepcopy(artifact),
        mode="full",
        canary_ratio=1.0,
        replanning_evolution={
            "stage": "candidate_for_review",
            "source_manifest": [{"event_id": sample["event_id"]}],
            "result": {"historical_report": "preserved"},
        },
    )
    store.checkpoint(result["scope"], token, state, release=True)
    run.final_output = {"success": False, "status": "unknown"}
    run.updated_at = "2099-01-01T00:00:00+00:00"
    save_run(factory, run)
    service.record_verified_run_feedback(run_id=run.run_id, user_id=run.user_id)
    consumer.consume_learning_feedback(update_threshold=1)
    current = store.state(result["scope"])
    assert not any(current[key] for key in ("window", "holdout", "shadow_window", "monitor_window"))
    assert current["candidate"]["stage"] == "invalidated" and current["active_policy"] is None
    assert current["mode"] == "shadow" and current["outcome_counts"]["unknown"] == 1
    assert current["last_rollback"]["reason"] == "source_evidence_revoked_or_changed"
    assert current["replanning_evolution"]["stage"] == "invalidated"
    assert current["replanning_evolution"]["result"] == {"historical_report": "preserved"}


def test_rehashed_cross_tenant_projection_cannot_acquire_source_authority(ledger, monkeypatch):
    store, factory = ledger
    run = verified_run(monkeypatch)
    bind_decision(store, run)
    save_run(factory, run)
    result = service.record_verified_run_feedback(run_id=run.run_id, user_id=run.user_id)
    with factory.begin() as db:
        record = db.scalar(
            select(NeuroEventLog).where(NeuroEventLog.correlation_id == result["event_id"])
        )
        forged = json.loads(record.payload)
        forged["extra"].update(tenant_id="other-tenant", mod_id="other-mod")
        forged["scope"] = storage.scope_for(forged["extra"])
        forged["event_id"] = storage.digest(
            {key: value for key, value in forged.items() if key not in {"ts", "event_id"}}
        )
        record.payload = storage.canonical(forged)
        record.source, record.correlation_id = forged["scope"], forged["event_id"]
    rejected = store.refresh_samples(forged["scope"], [{"event_id": forged["event_id"]}])[0]
    assert not rejected["eligible"] and rejected["source_validation"]["status"] == "INVALID"


def test_revocation_survives_later_readback_and_cannot_reappear_as_new_event(ledger, monkeypatch):
    store, factory = ledger
    run = verified_run(monkeypatch)
    bind_decision(store, run)
    save_run(factory, run)
    first = service.record_verified_run_feedback(run_id=run.run_id, user_id=run.user_id)
    identity = {"user_id": run.user_id, "tenant_id": "7", "mod_id": ""}
    service.revoke_learning_evidence(
        identity=identity, event_id=first["event_id"], reason="incorrect source"
    )
    run.updated_at = "2099-01-01T00:00:00+00:00"
    run.metadata["display_note"] = "changed after withdrawal"
    save_run(factory, run)
    second = service.record_verified_run_feedback(run_id=run.run_id, user_id=run.user_id)
    assert second["event_id"] != first["event_id"]
    current = store.refresh_samples(first["scope"], [{"event_id": second["event_id"]}])[0]
    assert not current["eligible"] and current["source_validation"]["reason"] == "source_revoked"
    consumer.consume_learning_feedback(update_threshold=1)
    assert not store.state(first["scope"])["window"]
    counts = store.state(first["scope"])["outcome_counts"]
    assert counts["unknown"] == counts["withdrawn_evidence"] == counts["window_tasks"] == 1
    assert counts["verified_success"] == 0


def test_sql_root_pin_is_shared_by_retries_and_not_redrawn_by_release(ledger, monkeypatch):
    store, factory = ledger
    run = verified_run(monkeypatch)
    run.status = "running"
    save_run(factory, run)
    identity = {
        "run_id": run.run_id,
        "user_id": run.user_id,
        "tenant_id": "7",
        "mod_id": "",
        "root_run_id": "caller-forgery",
    }
    release = {
        "mode": "canary",
        "canary_ratio": 0.5,
        "release_epoch": "one",
        "pinned_policy": {"policy_version": "v1", "weights_sha256": "a" * 64},
    }
    with ThreadPoolExecutor(max_workers=3) as pool:
        pins = list(
            pool.map(
                lambda _: service.pin_routing_release(identity=identity, release=release), range(6)
            )
        )
    assert all(pin == pins[0] for pin in pins)
    assert pins[0]["root_run_id"] == "root-original"
    assert pins[0]["assigned_to_policy"] is (pins[0]["cohort_value"] < 0.5)
    child = copy.deepcopy(run)
    child.run_id = "root-sibling"
    save_run(factory, child)
    second = service.pin_routing_release(
        identity={**identity, "run_id": child.run_id}, release={"mode": "full", "canary_ratio": 1.0}
    )
    assert second == pins[0]
    assert (
        service.pin_routing_release(identity={**identity, "user_id": "foreign"}, release=release)
        is None
    )


def test_user_assertion_has_no_business_reward(ledger):
    from app.domain.neuro.evolution.learning_feedback import FeedbackEvent, record_learning_feedback

    _, factory = ledger
    result = record_learning_feedback(
        FeedbackEvent(kind="task_outcome", success=True, confidence=1.0)
    )
    assert result["reward"] is None
    sample = rows(factory)[-1]
    assert sample["reward"] is sample["success"] is None and not sample["eligible"]
    assert sample["extra"]["reported_success"] is True


def test_ips_diagnostics_report_actual_effective_support():
    from app.neuro_bus.routing import policy_nn
    from tests.test_neuro_bus.test_learning_sql_recovery import observation

    if policy_nn.torch is None:
        pytest.skip("requires real Torch")
    torch = policy_nn.torch
    model = policy_nn.RoutingMLP()
    with torch.no_grad():
        for parameter in model.parameters():
            parameter.zero_()
    data = [observation(i, behavior_probabilities=[0.1, 0.2, 0.7]) for i in range(25)]
    data[0]["action"] = "reflex"
    report = consumer._ips_diagnostics(model, data)
    assert report["matched"] == report["effective_sample_size"] == 1
    assert report["max_weight"] == 10
    with torch.no_grad():
        next(model.parameters()).fill_(float("nan"))
    assert consumer._metric(model, data) is None


@pytest.mark.parametrize(
    "task",
    [
        {"task_id": "task-original"},
        {"task_id": "task-original", "root_run_id": " "},
        {"task_id": "task-original", "root_run_id": True},
        {"root_run_id": "root-original"},
        None,
    ],
)
def test_missing_frozen_task_identity_blocks_feedback_without_rewriting_source(
    ledger, monkeypatch, task
):
    _, factory = ledger
    run = verified_run(monkeypatch)
    run.metadata.update(runtime_type="xiaox", task_context=task)
    save_run(factory, run)
    before = storage.canonical(run.to_dict())
    result = service.record_verified_run_feedback(run_id=run.run_id, user_id=run.user_id)
    assert result == {
        "ok": False,
        "inserted": False,
        "eligible": False,
        "reason": "source_task_identity_unavailable",
    }
    assert not rows(factory)
    recovered = service.reconcile_verified_run_feedback()
    assert recovered["source_errors"] == 1 and recovered["acknowledged"] == 0
    assert service.reconcile_verified_run_feedback()["observed"] == 0
    with factory() as db:
        source = db.get(AgentRunRecord, run.run_id)
        assert source.status == "completed" and source.payload_json == before
        assert (
            db.get(TaskLifecycleIdempotency, (storage.SOURCE_MODULE, run.user_id, run.run_id))
            is None
        )


def test_missing_frozen_root_cannot_create_routing_assignment_or_decision(ledger, monkeypatch):
    from app.application.agent_orchestrator.task_models import mod_id_of_run, tenant_id_of_run
    from app.neuro_bus.routing.features import build_routing_features

    _, factory = ledger
    run = verified_run(monkeypatch)
    run.status, run.metadata["runtime_type"] = "running", "xiaox"
    run.metadata["task_context"].pop("root_run_id")
    save_run(factory, run)
    identity = {
        "run_id": run.run_id,
        "user_id": run.user_id,
        "tenant_id": tenant_id_of_run(run),
        "mod_id": mod_id_of_run(run),
        "root_run_id": "caller-root-is-not-authority",
    }
    assert (
        service.pin_routing_release(
            identity=identity,
            release={
                "mode": "canary",
                "canary_ratio": 1.0,
                "pinned_policy": {"policy_version": "approved", "weights_sha256": "a" * 64},
            },
        )
        is None
    )
    assert (
        service.record_routing_decision_for_run(
            identity=identity,
            text=run.message,
            processor="conscious",
            features=build_routing_features(run.message),
            policy={"policy_version": "approved", "behavior_probabilities": [0.0, 0.0, 1.0]},
        )
        is None
    )
    assert not rows(factory)
    with factory() as db:
        assert db.scalar(select(func.count()).select_from(TaskLifecycleRecord)) == 0


@pytest.mark.parametrize("missing", ["model_request", "model_call", "freeze_event", "receipt"])
def test_native_cached_windows_revalidate_original_inventory_and_receipts(
    ledger, verifier, missing
):
    store, factory = ledger
    run = complete_native_source(store, verifier)
    save_run(factory, run)
    learned = service.record_verified_run_feedback(run_id=run.run_id, user_id=run.user_id)
    sample = rows(factory)[-1]
    assert learned["eligible"] and service.revalidate_learning_sample(sample, store=store)
    if missing == "model_request":
        run.metadata["xiaox_runtime"]["model_requests"].pop("fixture_inventory_extract")
    elif missing == "model_call":
        run.llm_calls[:] = [
            call for call in run.llm_calls if call.call_id != "fixture_inventory_extract"
        ]
    elif missing == "freeze_event":
        run.events[:] = [
            event for event in run.events if event.event_type != "runtime.goal.inventory.frozen"
        ]
    else:
        run.metadata["xiaox_runtime"]["calls"]["call-first"]["receipt"]["verified"] = False
    save_run(factory, run)
    # Even a privileged rewrite of self-computed hashes cannot replace missing
    # original proof. No live append API grants this corrupted event eligibility.
    sample["extra"]["source_payload_sha256"] = storage.digest(run.to_dict())
    sample["event_id"] = storage.digest(
        {key: value for key, value in sample.items() if key not in {"sequence", "ts", "event_id"}}
    )
    with factory.begin() as db:
        event = db.get(NeuroEventLog, sample["sequence"])
        event.correlation_id = sample["event_id"]
        event.payload = storage.canonical(
            {key: value for key, value in sample.items() if key != "sequence"}
        )
    token, state = store.claim(learned["scope"])
    state.update(
        offset=sample["sequence"],
        evaluation_offset=sample["sequence"],
        **{key: [sample] for key in ("window", "holdout", "shadow_window", "monitor_window")},
    )
    store.checkpoint(learned["scope"], token, state, release=True)
    assert sample["extra"]["original_goal_coverage_status"] == "PASS"
    assert not service.revalidate_learning_sample(sample, store=store)
    assert not consumer.consume_learning_feedback(update_threshold=1)["updated"]
    restored = store.state(learned["scope"])
    assert all(
        not restored[key] for key in ("window", "holdout", "shadow_window", "monitor_window")
    )
    assert not restored.get("candidate")

    # Existing candidates must lose both training and evaluation authority when
    # the same original proof disappears, even after their windows were consumed.
    token, state = store.claim(learned["scope"])
    state.update(
        candidate={
            "version": "training-source",
            "stage": "shadow",
            "source_manifest": [{"event_id": sample["event_id"]}],
        },
        active_policy={
            "version": "evaluation-source",
            "evaluation_source_manifest": [{"event_id": sample["event_id"]}],
        },
        mode="full",
        canary_ratio=1.0,
    )
    store.checkpoint(learned["scope"], token, state, release=True)
    assert not consumer.consume_learning_feedback(update_threshold=1)["updated"]
    restored = store.state(learned["scope"])
    assert restored["candidate"]["version"] == "training-source"
    assert restored["candidate"]["stage"] == "invalidated"
    assert restored["candidate"]["lineage_status"] == "INVALID"
    assert restored["active_policy"] is None and restored["mode"] == "shadow"
    assert restored["last_rollback"]["version"] == "evaluation-source"

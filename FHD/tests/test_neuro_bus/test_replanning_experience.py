"""SQL source withdrawal, late labels and native revision observations.

Conditional verified-root tests isolate the grader boundary; they do not claim
that the native fixture has completed a real business task.
"""

from __future__ import annotations

import copy
import json
from concurrent.futures import ThreadPoolExecutor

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
from tests.test_application.test_agent_task_admission import (
    admission_sessions as admission_sessions,
)
from tests.test_application.test_xiaox_binding import make_binding
from tests.test_application.test_xiaox_hierarchy_binding import hierarchy_actor as hierarchy_actor
from tests.test_application.test_xiaox_hierarchy_binding import node, revise, revision
from tests.test_neuro_bus.test_learning_sql_recovery import (
    bind_decision,
    rows,
    save_run,
    verified_run,
)
from tests.test_neuro_bus.test_learning_sql_recovery import ledger as ledger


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
    run.metadata["task_context"] = task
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
    run.status = "running"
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

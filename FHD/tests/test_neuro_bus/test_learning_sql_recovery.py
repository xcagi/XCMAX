"""Durable feedback uses real SQL and original bound Agent receipts."""

from __future__ import annotations

import copy
import json
from concurrent.futures import ThreadPoolExecutor

import pytest
from sqlalchemy import create_engine, event, func, select
from sqlalchemy.orm import sessionmaker

from app.application import neuro_learning as service
from app.db.models.agent import AgentRunRecord
from app.db.models.neuro_event_log import NeuroEventLog
from app.db.models.task_lifecycle import TaskLifecycleIdempotency, TaskLifecycleRecord
from app.infrastructure import neuro_learning as storage
from app.neuro_bus.routing import learning_consumer as consumer
from tests.fixtures.xiaox_goal_review import goal, response, review
from tests.fixtures.xiaox_goal_review import verifier as verifier
from tests.test_application.test_verified_result_feedback import verified_run


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'learning.sqlite3'}", connect_args={"timeout": 20}
    )
    for model in (AgentRunRecord, NeuroEventLog, TaskLifecycleIdempotency, TaskLifecycleRecord):
        model.__table__.create(engine)
    factory = sessionmaker(engine)
    store = storage.LearningStore(factory)
    for module in (storage, service, consumer):
        monkeypatch.setattr(module, "get_learning_store", lambda: storage.LearningStore(factory))
    monkeypatch.setenv("XCAGI_ROUTING_POLICIES_DIR", str(tmp_path / "policies"))
    yield store, factory
    engine.dispose()


def save_run(factory, run):
    with factory.begin() as db:
        db.merge(
            AgentRunRecord(
                run_id=run.run_id,
                user_id=run.user_id,
                status=run.status,
                message=run.message,
                payload_json=storage.canonical(run.to_dict()),
                created_at=run.created_at,
                updated_at=run.updated_at,
            )
        )


def bind_decision(store, run, *, repository=None):
    from app.application.agent_orchestrator.task_models import mod_id_of_run, tenant_id_of_run
    from app.neuro_bus.routing.features import build_routing_features

    pending = copy.deepcopy(run)
    pending.status = "running"
    if repository is None:
        save_run(store._factory, pending)
    else:
        repository.save(pending)
    result = service.record_routing_decision_for_run(
        identity={
            "run_id": run.run_id,
            "user_id": run.user_id,
            "tenant_id": tenant_id_of_run(run),
            "mod_id": mod_id_of_run(run),
        },
        text=run.message,
        processor="conscious",
        features=build_routing_features(run.message),
        policy={"policy_version": "fixture-baseline", "behavior_probabilities": [0.0, 0.0, 1.0]},
    )
    run.metadata["routing_decision"] = {
        "event_id": result["event_id"],
        "processor": "conscious",
        "policy_version": "fixture-baseline",
    }


def rows(factory):
    with factory() as db:
        return [
            dict(json.loads(row.payload), sequence=row.id)
            for row in db.scalars(
                select(NeuroEventLog)
                .where(NeuroEventLog.event_type == storage.EVENT_TYPE)
                .order_by(NeuroEventLog.id)
            )
        ]


def observation(index=0, **extra):
    return {
        "trace_id": f"trace-{index}",
        "features": [0.1] * 16,
        "action": "conscious",
        "reward": 1.0,
        "success": True,
        "outcome": "feedback:task_outcome",
        "extra": {
            "tenant_id": "7",
            "user_id": "owner",
            "mod_id": "a",
            "task_id": f"task-{index}",
            "root_run_id": f"root-{index}",
            "behavior_probabilities": [0.0, 0.0, 1.0],
            **extra,
        },
    }


def seed_attested(store, count=160, start=0):
    for i in range(start, start + count):
        with store.transaction() as db:
            store.append(observation(i), session=db, attested=True)
    return storage.scope_for(observation()["extra"])


def test_untrusted_success_and_shadow_cannot_become_labels(ledger):
    store, factory = ledger
    raw = observation(independent=True, evidence_sha256="a" * 64)
    first = store.append(raw)
    second = storage.LearningStore(store._factory).append(raw)
    assert first["inserted"] is True and second["inserted"] is False
    assert rows(factory)[0]["eligible"] is False
    assert not store.scopes()


@pytest.mark.parametrize(
    "probabilities",
    [None, [0, 0, 0], [1, 0, 0], [0.2, 0.2, 0.2], [False, 0, 1], [0, 0, 2]],
)
def test_consumer_does_not_invent_missing_or_invalid_behavior_probabilities(ledger, probabilities):
    store, _ = ledger
    row = observation(behavior_probabilities=probabilities)
    with store.transaction() as db:
        scope = store.append(row, session=db, attested=True)["scope"]
    result = consumer.consume_learning_feedback(update_threshold=1)
    state = store.state(scope)
    assert not result["updated"]
    assert state["blocked_samples"] == 1 and not state["window"] and not state["holdout"]
    assert not state.get("candidate")


def test_false_success_reward_and_expired_samples_are_quarantined(ledger):
    store, _ = ledger
    import time

    bad = [
        dict(observation(1), success=False, reward=1.0),
        dict(observation(2), ts=time.time() - 91 * 86400),
    ]
    with store.transaction() as db:
        scope = store.append(bad[0], session=db, attested=True)["scope"]
        store.append(bad[1], session=db, attested=True)
    consumer.consume_learning_feedback(update_threshold=1)
    state = store.state(scope)
    assert state["blocked_samples"] == 2 and not state["window"] and not state["holdout"]


def test_previously_eligible_native_labels_without_full_coverage_are_quarantined(ledger):
    store, _ = ledger
    native = observation(trace_quality_status="PASS")
    with store.transaction() as db:
        scope = store.append(native, session=db, attested=True)["scope"]
    consumer.consume_learning_feedback(update_threshold=1)
    state = store.state(scope)
    assert state["blocked_samples"] == 1
    assert not state["window"] and not state["holdout"] and not state.get("candidate")


def test_comparison_uses_archived_baseline_after_live_policy_changes(monkeypatch):
    frozen = {"scope": "a" * 64, "version": "b" * 64, "sha256": "c" * 64}
    candidate = {"version": "d" * 64, "experiment": {"baseline_artifact": frozen}}
    loaded = []

    def load(scope, artifact):
        loaded.append(artifact)
        return artifact

    monkeypatch.setattr(consumer, "load_learned_policy", load)
    monkeypatch.setattr(consumer, "_metric", lambda policy, rows: [0.0] * len(rows))
    row = observation(behavior_probabilities=[0.2, 0.2, 0.6])
    row["event_id"] = storage.digest(row)
    report = consumer._evaluate("a" * 64, candidate, [row])
    assert loaded == [candidate, frozen]
    assert report["baseline_sha256"] == frozen["sha256"]


def test_parallel_repeat_commits_once(ledger):
    store, factory = ledger
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(
            pool.map(lambda _: storage.LearningStore(factory).append(observation()), range(8))
        )
    assert sum(result["inserted"] for result in results) == 1
    assert len(rows(factory)) == 1


def test_verified_feedback_reloads_owner_receipt_and_reopens(ledger, monkeypatch):
    store, factory = ledger
    run = verified_run(monkeypatch)
    bind_decision(store, run)
    save_run(factory, run)
    assert (
        service.record_verified_run_feedback(run_id=run.run_id, user_id="outsider")["reason"]
        == "source_not_found"
    )
    result = service.record_verified_run_feedback(run_id=run.run_id, user_id=run.user_id)
    assert result["eligible"] is True
    sample = rows(factory)[-1]
    assert len(sample["features"]) == 16
    assert sample["success"] is True and sample["reward"] == 1.0
    assert sample["extra"]["task_id"] == "task-original"
    assert sample["extra"]["tenant_id"] == "7"
    assert len(sample["extra"]["evidence_sha256"]) == 64
    assert not service.record_verified_run_feedback(run_id=run.run_id, user_id=run.user_id)[
        "inserted"
    ]
    assert (
        storage.LearningStore(factory).samples(result["scope"], 0)[-1]["event_id"]
        == result["event_id"]
    )
    assert run.message not in json.dumps(sample)


@pytest.mark.parametrize("status", ["failed", "unknown", "running", "timed_out"])
def test_unknown_side_effect_never_becomes_negative_label(ledger, monkeypatch, status):
    _, factory = ledger
    run = verified_run(monkeypatch)
    run.status = status
    run.tool_calls[0].status, run.tool_calls[0].error = "failed", "connection dropped"
    run.tool_calls[0].output = {"success": False, "status": "unknown"}
    save_run(factory, run)
    result = service.record_verified_run_feedback(run_id=run.run_id, user_id=run.user_id)
    assert result.get("eligible") is not True
    assert all(row["reward"] is None and row["success"] is None for row in rows(factory))


@pytest.mark.parametrize("status", ["completed", "succeeded"])
def test_changed_bound_evidence_is_not_a_positive_label(ledger, monkeypatch, status):
    _, factory = ledger
    run = verified_run(monkeypatch)
    run.status = status
    run.tool_calls[0].metadata["verification"]["checks"][0]["evidence"]["row_id"] = 99
    save_run(factory, run)
    assert not service.record_verified_run_feedback(run_id=run.run_id, user_id=run.user_id)[
        "eligible"
    ]


@pytest.mark.parametrize("status", ["completed", "succeeded"])
def test_native_trace_self_report_cannot_bypass_independent_readback(ledger, monkeypatch, status):
    from app.application.agent_orchestrator.run_trace_quality import grade_trace

    store, factory = ledger
    run = verified_run(monkeypatch)
    run.status, run.intent = status, "xiaox.runtime"
    run.metadata["trace_quality"] = {"status": "PASS", "sha256": "f" * 64}
    bind_decision(store, run)
    save_run(factory, run)
    assert grade_trace(run)["status"] != "PASS"
    result = service.record_verified_run_feedback(run_id=run.run_id, user_id=run.user_id)
    assert result["eligible"] is False
    assert rows(factory)[-1]["success"] is None


def complete_native_source(store, verifier, status="completed"):
    from app.application.agent_orchestrator.run_trace_quality import freeze_trace_rules, grade_trace

    run = verifier.run
    run.intent = "xiaox.runtime"
    bind_decision(store, run)
    freeze_trace_rules(run)
    run.add_event("run.started")
    verifier.replies = [response(review(goal(), goal("再查询second", goal_id="second")))]
    report = verifier.verify()
    run.metadata["runtime_goal_verification"] = report
    run.metadata["xiaox_runtime"]["calls"] = {row["call_id"]: row for row in verifier.rows}
    _, result = verifier.classify(report)
    run.status = status
    run.final_output["xiaox_result"] = result
    run.add_event("run.completed")
    run.metadata["trace_quality"] = grade_trace(run)
    assert run.metadata["trace_quality"]["status"] == "PASS"
    return run


@pytest.mark.parametrize("status", ["completed", "succeeded"])
def test_native_frozen_goals_bind_routing_reward_to_original_sql(ledger, verifier, status):
    from app.application.agent_orchestrator.run_trace_quality import grade_trace

    store, factory = ledger
    run = complete_native_source(store, verifier, status)
    save_run(factory, run)
    learned = service.record_verified_run_feedback(run_id=run.run_id, user_id=run.user_id)
    assert learned["eligible"] and learned["inserted"]
    sample = storage.LearningStore(factory).samples(learned["scope"], 0)[-1]
    assert sample["reward"] == 1.0 and sample["success"] is True
    assert sample["extra"]["original_goal_coverage_status"] == "PASS"
    assert sample["extra"]["trace_quality_sha256"] == grade_trace(run)["sha256"]
    assert sample["extra"]["routing_attribution"] == "verified"
    assert sample["sla_hit"] is None
    dimension = grade_trace(run)["decomposition_quality"]["dimensions"]["goal_coverage"]
    assert dimension["evidence_level"] == "INFERENCE"
    assert service.revalidate_learning_sample(sample, store=store)
    assert not service.record_verified_run_feedback(run_id=run.run_id, user_id=run.user_id)[
        "inserted"
    ]
    # Keep the old cached PASS but change its original receipt. Reopening SQL
    # must re-evaluate the actual source, never trust that cached diagnostic.
    run.metadata["xiaox_runtime"]["calls"]["call-first"]["receipt"]["verified"] = False
    save_run(factory, run)
    assert not service.record_verified_run_feedback(run_id=run.run_id, user_id=run.user_id)[
        "eligible"
    ]
    assert rows(factory)[-1]["extra"]["trace_quality_status"] == "BLOCKED"
    assert rows(factory)[-1]["success"] is None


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


def test_native_review_cannot_shorten_the_reward_goal_denominator(ledger, verifier):
    from app.application.agent_orchestrator.run_trace_quality import freeze_trace_rules

    store, factory = ledger
    run = verifier.run
    assert run.message == "查询first，再查询second"
    run.intent = "xiaox.runtime"
    bind_decision(store, run)
    freeze_trace_rules(run)
    run.add_event("run.started")
    verifier.rows = verifier.rows[:1]
    verifier.output = "已查询first。"
    verifier.replies = [response(review(goal()))]
    report = verifier.verify()
    assert report["accepted"] is False  # The review cannot omit the second frozen original ID.
    run.metadata["runtime_goal_verification"] = report
    run.metadata["xiaox_runtime"]["calls"] = {row["call_id"]: row for row in verifier.rows}
    run.final_output["xiaox_result"] = {"output": verifier.output}
    run.status = "completed"
    run.add_event("run.completed")
    save_run(factory, run)
    result = service.record_verified_run_feedback(run_id=run.run_id, user_id=run.user_id)
    assert not result["eligible"] and not result["decomposition_experience_eligible"]
    sample = rows(factory)[-1]
    assert sample["reward"] is None and sample["success"] is None
    projection = sample["extra"]["decomposition_experience"]
    assert projection["kind"] == "diagnostic"
    listed = projection["listed_goal_verification"]
    assert listed["required"] == 2 and listed["verified"] != 2
    assert listed["original_obligation_coverage"] == "BLOCKED"


@pytest.mark.parametrize("status", ["completed", "succeeded"])
def test_canonical_success_saved_by_real_repository_is_recovered_once(ledger, monkeypatch, status):
    from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository

    store, factory = ledger
    repository = SQLAlchemyAgentRunRepository(session_factory=factory)
    run = verified_run(monkeypatch)
    bind_decision(store, run, repository=repository)
    run.status = status
    committed = repository.save(run)
    assert committed.status == status
    assert service.reconcile_verified_run_feedback()["eligible"] == 1
    sample = rows(factory)[-1]
    assert sample["success"] is True and sample["reward"] == 1.0
    assert sample["extra"]["run_id"] == committed.run_id
    assert sample["extra"]["user_id"] == committed.user_id
    assert sample["extra"]["task_id"] == "task-original"
    assert sample["extra"]["tenant_id"] == "7"
    assert sample["scope"] == storage.scope_for(sample["extra"])
    assert service.reconcile_verified_run_feedback()["observed"] == 0


@pytest.mark.parametrize("status", ["unknown", "timed_out"])
def test_real_writer_uncertain_outcome_never_teaches_a_negative(ledger, monkeypatch, status):
    from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository

    store, factory = ledger
    repository = SQLAlchemyAgentRunRepository(session_factory=factory)
    run = verified_run(monkeypatch)
    bind_decision(store, run, repository=repository)
    run.status, run.error = status, "worker connection lost after an earlier verified action"
    committed = repository.save(run)
    assert committed.status == status
    if status == "unknown":
        late = copy.deepcopy(committed)
        late.status = "failed"
        assert repository.save(late).status == "unknown"
    result = service.reconcile_verified_run_feedback()
    assert result["observed"] == (1 if status == "timed_out" else 0)
    assert result["eligible"] == 0
    samples = [row for row in rows(factory) if row["outcome"] == "feedback:task_outcome"]
    assert len(samples) == (1 if status == "timed_out" else 0)
    assert all(
        row["success"] is None and row["reward"] is None and not row["eligible"] for row in samples
    )


def test_sample_and_source_ack_rollback_together(ledger, monkeypatch):
    store, factory = ledger
    run = verified_run(monkeypatch)
    bind_decision(store, run)
    save_run(factory, run)

    def fail_commit(session):
        raise OSError("database unavailable before commit")

    event.listen(factory, "before_commit", fail_commit)
    with pytest.raises(OSError):
        service.record_verified_run_feedback(run_id=run.run_id, user_id=run.user_id)
    event.remove(factory, "before_commit", fail_commit)
    assert len(rows(factory)) == 1  # The earlier routing decision is still intact.
    with factory() as db:
        assert (
            db.scalar(
                select(func.count())
                .select_from(TaskLifecycleIdempotency)
                .where(TaskLifecycleIdempotency.module == storage.SOURCE_MODULE)
            )
            == 0
        )
    assert service.reconcile_verified_run_feedback()["eligible"] == 1
    assert service.reconcile_verified_run_feedback()["observed"] == 0


def test_recovery_scans_past_already_acknowledged_terminals(ledger, monkeypatch):
    _, factory = ledger
    run = verified_run(monkeypatch)
    for i in range(7):
        current = copy.deepcopy(run)
        current.run_id = f"run-{i}"
        # Changed identity invalidates verification: records remain observations.
        save_run(factory, current)
    assert [service.reconcile_verified_run_feedback(limit=3)["observed"] for _ in range(4)] == [
        3,
        3,
        1,
        0,
    ]


def test_legacy_partial_line_rotation_and_sql_commit(ledger, tmp_path):
    _, factory = ledger
    path = tmp_path / "routing.jsonl"
    first, second = observation(1), observation(2)
    raw_first, raw_second = storage.canonical(first), storage.canonical(second)
    path.write_text(raw_first + "\n" + raw_second[:30])
    result = service.migrate_legacy_feedback(path)
    assert result["pending"] and result["offset"] == len(raw_first.encode()) + 1
    path.write_text(raw_first + "\n" + raw_second + "\n")
    assert service.migrate_legacy_feedback(path)["imported"] == 1
    assert all(not row["eligible"] for row in rows(factory))
    path.write_text(storage.canonical(observation(10000)) + "\n" + raw_second + "\n")
    result = service.migrate_legacy_feedback(path)
    assert result["resynchronized"] and result["imported"] == 1
    assert len(rows(factory)) == 3


def test_window_survives_small_batches_restart_and_training_failure(ledger, monkeypatch):
    store, factory = ledger
    scope = seed_attested(store)
    monkeypatch.setattr("app.neuro_bus.routing.online_learner.torch", None)
    result = consumer.consume_learning_feedback(window_size=200, update_threshold=3)
    assert result["scopes"][0]["reason"] == "torch_unavailable"
    before = storage.LearningStore(factory).state(scope)
    assert len(before["window"]) >= 3 and len(before["holdout"]) >= consumer.MIN_EVALUATION
    assert not before.get("active_policy")
    result = consumer.consume_learning_feedback(window_size=200, update_threshold=3)
    after = storage.LearningStore(factory).state(scope)
    assert after["offset"] == before["offset"]
    assert after["window"] == before["window"]
    assert result["backlog"] == 0
    assert not result["updated"]


def test_lease_fencing_and_tenant_windows(ledger):
    store, _ = ledger
    scope = seed_attested(store, 3)
    other = observation(9, tenant_id="8")
    with store.transaction() as db:
        other_scope = store.append(other, session=db, attested=True)["scope"]
    assert scope != other_scope
    token, state = store.claim(scope)
    assert store.claim(scope) is None
    assert store.claim(other_scope) is not None
    with pytest.raises(ValueError, match="lease changed"):
        store.checkpoint(scope, "wrong-owner", {"offset": 999})
    state["window"] = [observation()]
    store.checkpoint(scope, token, state, release=True)
    new_token, new_state = store.claim(scope)
    with pytest.raises(ValueError, match="lease changed"):
        store.checkpoint(scope, token, {"offset": 999})
    assert new_token != token and new_state["window"] == [observation()]
    assert store.state(other_scope).get("window") is None


@pytest.mark.parametrize("claimed_approval", [False, True])
def test_offline_candidate_keeps_disjoint_evidence_without_release_authority(
    ledger, monkeypatch, claimed_approval
):
    store, _ = ledger
    scope = seed_attested(store)
    seen = {}

    def train(learner, *, scope, version):
        seen["training"] = len(learner._window)
        learner.last_candidate = {
            "scope": scope,
            "version": version,
            "sha256": "a" * 64,
            "stage": "shadow",
        }
        return version

    def evaluate(scope, candidate, rows, baseline=None):
        return {
            "count": len(rows),
            "candidate": 1.0,
            "baseline": 0.0,
            "supported": True,
            "improvement_lower_bound": 0.2,
            "task_ids": [consumer._task_identity(row) for row in rows],
            "evidence_sha256": "b" * 64,
        }

    monkeypatch.setattr(consumer.OnlineLearner, "update_policy", train)
    monkeypatch.setattr(consumer, "_evaluate", evaluate)
    result = consumer.consume_learning_feedback(window_size=200, update_threshold=3)
    state = store.state(scope)
    assert result["updated"] and seen["training"] > 0
    candidate = state["candidate"]
    assert candidate["stage"] == "shadow"
    assert candidate["acceptance"] == "BLOCKED"
    assert not state.get("active_policy")
    assert not set(candidate["training_task_ids"]) & set(candidate["holdout"]["task_ids"])
    # Reprocessing old evidence cannot promote a candidate.
    consumer.consume_learning_feedback(window_size=200, update_threshold=3)
    assert not store.state(scope).get("active_policy")
    if claimed_approval:
        token, state = store.claim(scope)
        state["candidate"].update(acceptance="PASS", approved=True)
        store.checkpoint(scope, token, state, release=True)
    seed_attested(store, 30, start=1000)
    result = consumer.consume_learning_feedback(window_size=200, update_threshold=3)
    reopened = storage.LearningStore(store._factory).state(scope)
    assert consumer._improved(reopened["candidate"]["shadow"])
    assert reopened["candidate"]["stage"] == "shadow"
    assert reopened["candidate"]["acceptance"] == "BLOCKED"
    assert not reopened.get("active_policy") and not reopened.get("canary_ratio")
    assert result["scopes"][0]["reason"] == "policy_release_authorization_unavailable"


def test_training_exception_keeps_previously_acknowledged_window(ledger, monkeypatch):
    store, _ = ledger
    scope = seed_attested(store)

    def crash(*args, **kwargs):
        raise OSError("candidate artifact write failed")

    monkeypatch.setattr(consumer.OnlineLearner, "update_policy", crash)
    result = consumer.consume_learning_feedback(window_size=200, update_threshold=3)
    state = store.state(scope)
    assert result["scopes"][0]["reason"] == "consumer_error"
    assert len(state["window"]) > 3
    assert state["offset"] > 0 and state["lease_until"] == 0
    assert not state.get("active_policy")


def test_no_routing_attribution_does_not_invent_a_label(ledger, monkeypatch):
    _, factory = ledger
    run = verified_run(monkeypatch)
    save_run(factory, run)
    result = service.record_verified_run_feedback(run_id=run.run_id, user_id=run.user_id)
    sample = rows(factory)[0]
    assert result["eligible"] is False
    assert sample["action"] == "" and sample["extra"]["policy_version"] == ""
    assert sample["extra"]["routing_attribution"] == "missing_routing_decision"
    assert sample["success"] is True  # Business fact remains available independently.


def test_failed_action_without_behavior_support_never_proves_improvement():
    row = observation()
    row["success"] = False
    assert consumer._supported_propensities(row) is None
    row["extra"]["behavior_probabilities"] = [0, 0, 1]
    assert consumer._supported_propensities(row) is None
    assert not consumer._improved({"count": 1000, "candidate": 1.0, "baseline": 0.0})


def test_scope_discovery_does_not_starve_tenants_after_first_page(ledger):
    store, _ = ledger
    all_scopes = set()
    for i in range(103):
        with store.transaction() as db:
            all_scopes.add(
                store.append(observation(i, tenant_id=str(i + 1)), session=db, attested=True)[
                    "scope"
                ]
            )
    first = store.scopes(limit=100)
    assert len(first) == 100
    for scope in first:
        token, state = store.claim(scope)
        state.update(offset=store.samples(scope, 0)[-1]["sequence"], last_observed=100.0)
        store.checkpoint(scope, token, state, release=True)
    assert set(store.scopes(limit=3)) == all_scopes - set(first)


def test_parallel_legacy_importers_never_regress_checkpoint(ledger, tmp_path):
    _, factory = ledger
    path = tmp_path / "parallel.jsonl"
    path.write_text("\n".join(storage.canonical(observation(i)) for i in range(8)) + "\n")
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda _: service.migrate_legacy_feedback(path, limit=1), range(8)))
    assert sum(row["imported"] for row in results) == 8
    assert len(rows(factory)) == 8
    assert service.migrate_legacy_feedback(path)["offset"] == path.stat().st_size


def test_torch_candidate_never_mutates_live_weights(ledger):
    torch = pytest.importorskip("torch")
    # Service suites may install a torch import stub without a real NN backend.
    pytest.importorskip("torch.nn", reason="Real PyTorch NN backend is required")
    from app.neuro_bus.routing.online_learner import OnlineLearner
    from app.neuro_bus.routing.policy_nn import RoutingMLP

    baseline = RoutingMLP()
    baseline.policy_identity = {"policy_version": "fixture-v1", "weights_sha256": "a" * 64}
    before = {key: tensor.clone() for key, tensor in baseline.state_dict().items()}
    learner = OnlineLearner(update_threshold=1)
    learner.record_decision([0.1] * 16, 2, reward=1.0, success=True, propensity=1.0)
    assert learner.update_policy(scope="a" * 64, base_policy=baseline)
    assert all(torch.equal(before[key], tensor) for key, tensor in baseline.state_dict().items())
    assert learner.last_candidate["stage"] == "shadow"


def _policy_state(scope, version="v1", *, previous=None, shadow=None):
    active = {"scope": scope, "version": version, "stage": "full", "baseline_success_rate": 1.0}
    return {
        "active_policy": active,
        "previous_policy": previous,
        "candidate": shadow or copy.deepcopy(active),
        "mode": "full",
        "canary_ratio": 1.0,
        "offset": 0,
        "evaluation_offset": 0,
        "release_epoch": "epoch-current",
        "monitor_after_sequence": 0,
        "window": [],
        "holdout": [],
    }


def _failures(scope, version="v1", epoch="epoch-current", *, start=0):
    result = []
    for i in range(start, start + 20):
        row = dict(
            observation(i, policy_version=version, release_epoch=epoch), success=False, reward=0.0
        )
        row.update(event_id=storage.digest(row), scope=scope, eligible=True, sequence=i + 1)
        result.append(row)
    return result


def test_crash_after_ingestion_replays_evaluation_before_rollback(ledger, monkeypatch):
    store, factory = ledger
    scope = storage.scope_for(observation()["extra"])
    for row in _failures(scope):
        with store.transaction() as db:
            store.append(row, session=db, attested=True)
    token, _ = store.claim(scope)
    store.checkpoint(scope, token, _policy_state(scope), release=True)
    real_checkpoint = storage.LearningStore.checkpoint

    def crash_after_commit(self, scope, token, state, *, release=False):
        real_checkpoint(self, scope, token, state, release=release)
        if not release:
            raise SystemExit("worker killed after durable ingestion")

    monkeypatch.setattr(storage.LearningStore, "checkpoint", crash_after_commit)
    with pytest.raises(SystemExit):
        consumer.consume_learning_feedback(update_threshold=100)
    persisted = storage.LearningStore(factory).state(scope)
    assert persisted["offset"] == 20 and persisted["evaluation_offset"] == 0
    now = storage.time.time()
    monkeypatch.setattr(storage.time, "time", lambda: now + 400)
    monkeypatch.setattr(storage.LearningStore, "checkpoint", real_checkpoint)
    consumer.consume_learning_feedback(update_threshold=100)
    recovered = storage.LearningStore(factory).state(scope)
    assert recovered["evaluation_offset"] == 20
    assert recovered["active_policy"] is None
    assert recovered["last_rollback"]["version"] == "v1"


def test_failed_evaluation_does_not_commit_partial_policy_state(ledger, monkeypatch):
    store, _ = ledger
    scope = seed_attested(store, 5)
    token, _ = store.claim(scope)
    store.checkpoint(scope, token, _policy_state(scope), release=True)

    def fail_after_partial_change(scope, state, rows):
        state["active_policy"] = None
        raise OSError("evaluation interrupted")

    monkeypatch.setattr(consumer, "_advance_candidate", fail_after_partial_change)
    consumer.consume_learning_feedback(update_threshold=100)
    state = store.state(scope)
    assert state["active_policy"]["version"] == "v1"
    assert state["evaluation_offset"] == 0 and state["offset"] == 5


def test_new_shadow_keeps_active_monitor_and_previous_rollback_is_not_self_referential():
    scope = storage.scope_for(observation()["extra"])
    shadow = {
        "version": "v2",
        "stage": "shadow",
        "training_task_ids": [],
        "holdout": {"task_ids": []},
        "created_sequence": 0,
    }
    state = _policy_state(scope, shadow=shadow)
    consumer._advance_candidate(scope, state, _failures(scope))
    assert state["active_policy"] is None
    assert state["candidate"]["stage"] == "rejected"
    v1 = {"version": "v1", "stage": "full", "baseline_success_rate": 1.0}
    state = _policy_state(scope, "v2", previous=v1)
    consumer._advance_candidate(scope, state, _failures(scope, "v2"))
    assert state["active_policy"]["version"] == "v1" and state["previous_policy"] is None
    consumer._advance_candidate(
        scope, state, _failures(scope, "v1", state["release_epoch"], start=100)
    )
    assert state["active_policy"] is None and state["canary_ratio"] == 0


def test_late_previous_release_outcomes_do_not_advance_current_canary():
    scope = storage.scope_for(observation()["extra"])
    state = _policy_state(scope)
    state.update(mode="canary", canary_ratio=0.1)
    old = _failures(scope, epoch="previous-epoch")
    consumer._advance_active_policy(scope, state, old)
    assert state["monitor_window"] == [] and state["canary_ratio"] == 0.1


def test_stale_workers_cannot_replace_other_candidate_bytes(ledger, monkeypatch, tmp_path):
    from app.neuro_bus.routing import online_learner

    monkeypatch.setattr(
        online_learner, "save_policy_state_dict", lambda path, model: path.write_bytes(model)
    )
    with ThreadPoolExecutor(max_workers=4) as pool:
        digests = list(
            pool.map(
                lambda value: online_learner._save_candidate(value, "a" * 64),
                [b"old-worker", b"new-worker", b"old-worker", b"new-worker"],
            )
        )
    assert digests[0] == digests[2] != digests[1] == digests[3]
    directory = tmp_path / "policies" / "learned" / ("a" * 64)
    assert (directory / f"{digests[0]}.pt").read_bytes() == b"old-worker"
    assert (directory / f"{digests[1]}.pt").read_bytes() == b"new-worker"
    assert not list(directory.glob("*.pending"))


def test_bad_original_receipt_is_deferred_without_starving_good_source(ledger, monkeypatch):
    store, factory = ledger
    good = verified_run(monkeypatch)
    bind_decision(store, good)
    save_run(factory, good)
    bad = copy.deepcopy(good)
    bad.run_id = "a-malformed-source"
    save_run(factory, bad)
    with factory.begin() as db:
        record = db.get(AgentRunRecord, bad.run_id)
        payload = json.loads(record.payload_json)
        payload["final_output"]["non_finite"] = float("nan")
        record.payload_json = json.dumps(payload)
    result = service.reconcile_verified_run_feedback()
    assert result["source_errors"] == 1 and result["eligible"] == 1
    assert service.reconcile_verified_run_feedback()["observed"] == 0
    assert storage.LearningStore(factory).statistics()["blocked_source_errors"] == 1
    with factory() as db:
        assert (
            db.get(TaskLifecycleIdempotency, (storage.SOURCE_MODULE, bad.user_id, bad.run_id))
            is None
        )


def test_legacy_nonfinite_or_bad_metadata_is_quarantined_and_does_not_stop_sql(ledger, tmp_path):
    store, factory = ledger
    scope = seed_attested(store, 5)
    path = tmp_path / "malformed.jsonl"
    path.write_text('{"reward":NaN}\n{"extra":7}\n' + storage.canonical(observation(99)) + "\n")
    result = service.run_learning_tick(log_path=path, update_threshold=100)
    assert result["legacy_import"]["imported"] == 3
    assert store.state(scope)["offset"] > 0
    quarantined = [row for row in rows(factory) if row.get("outcome") == "legacy.invalid"]
    assert len(quarantined) == 2 and all(not row["eligible"] for row in quarantined)
    path.write_bytes(b"x" * (1024 * 1024 + 1))
    result = service.run_learning_tick(log_path=path, update_threshold=100)
    assert result["legacy_import"]["status"] == "blocked"
    assert result["scopes"] and result["status"] == "degraded"


def test_real_router_freezes_exact_scope_decision_and_original_features(ledger, monkeypatch):
    from app.application.agent_orchestrator.task_models import mod_id_of_run
    from app.neuro_bus.routing import policy_router

    store, factory = ledger
    run = verified_run(monkeypatch)
    run.status = "running"
    save_run(factory, run)
    identity = {
        "run_id": run.run_id,
        "user_id": run.user_id,
        "tenant_id": "7",
        "mod_id": mod_id_of_run(run),
        "intent_confidence": 0.71,
    }
    scope = storage.scope_for(identity)
    token, state = store.claim(scope)
    state.update(mode="full", canary_ratio=1.0, release_epoch="fixture-epoch")
    store.checkpoint(scope, token, state, release=True)
    monkeypatch.setattr(
        policy_router,
        "predict_with_receipt",
        lambda features, **kw: (
            2,
            0.9,
            {
                "policy_version": "fixture-version",
                "weights_sha256": "a" * 64,
                "behavior_probabilities": [0.0, 0.0, 1.0],
            },
        ),
    )
    decision = policy_router.decide_processor_with_policy(run.message, extra=identity)
    assert decision.metadata["event_id"]
    run.metadata["routing_decision"] = decision.metadata
    run.status = "completed"
    save_run(factory, run)
    assert service.record_verified_run_feedback(run_id=run.run_id, user_id=run.user_id)["eligible"]
    sample = rows(factory)[-1]
    assert sample["features"][6] == 0.71
    assert sample["extra"]["policy_version"] == "fixture-version"
    assert sample["extra"]["release_epoch"] == "fixture-epoch"


def test_router_uses_one_release_snapshot_for_ratio_and_model(ledger, monkeypatch):
    from app.neuro_bus.routing import policy_router

    store, _ = ledger
    calls = []
    release = {"mode": "full", "canary_ratio": 1.0, "active_policy": {"version": "old"}}

    def state(scope):
        calls.append(scope)
        assert len(calls) == 1
        return release

    monkeypatch.setattr(storage.LearningStore, "state", lambda self, scope: state(scope))

    def predict(features, *, scope, release):
        assert release["active_policy"]["version"] == "old"
        return 2, 0.8, {"policy_version": "old"}

    monkeypatch.setattr(policy_router, "predict_with_receipt", predict)
    assert (
        policy_router.decide_processor_with_policy("hello", extra={"user_id": "owner"}) is not None
    )
    assert len(calls) == 1


def test_completed_task_cannot_backfill_original_routing_decision(ledger, monkeypatch):
    _, factory = ledger
    run = verified_run(monkeypatch)
    save_run(factory, run)
    assert (
        service.record_routing_decision_for_run(
            identity={"run_id": run.run_id, "user_id": run.user_id, "tenant_id": "7", "mod_id": ""},
            text=run.message,
            processor="conscious",
            features=[0.1] * 16,
            policy={"policy_version": "forged-after-outcome"},
        )
        is None
    )

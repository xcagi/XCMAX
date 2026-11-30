"""OnlineLearner 单元测试 — Contextual Bandit 在线微调器。"""

from __future__ import annotations

import copy
import hashlib
import json
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from app.application import neuro_learning as service
from app.db.models.agent import AgentRunRecord
from app.db.models.neuro_event_log import NeuroEventLog
from app.infrastructure import neuro_learning as storage
from app.neuro_bus.routing import online_learner, policy_nn
from app.neuro_bus.routing.online_learner import OnlineLearner
from tests.fixtures.xiaox_goal_review import goal, response, review
from tests.fixtures.xiaox_goal_review import verifier as verifier
from tests.test_application.test_verified_result_feedback import verified_run
from tests.test_neuro_bus.test_learning_sql_recovery import ledger as ledger
from tests.test_neuro_bus.test_learning_sql_recovery import observation, rows, save_run


def test_should_explore_returns_bool():
    for epsilon, expected in ((0.0, False), (1.0, True)):
        learner = OnlineLearner(epsilon=epsilon)
        assert learner.should_explore() is expected
        assert learner.get_stats()["explore_count"] == int(expected)


@pytest.mark.parametrize(
    "override",
    [
        {"propensity": None},
        {"propensity": 0},
        {"propensity": True},
        {"propensity": float("nan")},
        {"propensity": float("inf")},
        {"reward": float("nan")},
        {"reward": float("inf")},
        {"reward": -0.01},
        {"reward": 1.01},
        {"reward": True},
        {"action": True},
        {"success": 1},
        {"reward": None, "success": None},
    ],
)
def test_invalid_or_unlogged_reward_never_enters_training_window(override):
    learner = OnlineLearner()
    sample = {
        "features": [0.1] * 16,
        "action": 2,
        "reward": 1.0,
        "success": True,
        "propensity": 1.0,
    }
    with pytest.raises(ValueError):
        learner.record_decision(**{**sample, **override})
    assert learner.get_stats()["window_size"] == 0


def test_record_decision_adds_to_window():
    """record_decision 将样本加入滑动窗口。"""
    learner = OnlineLearner()
    initial_count = learner.get_stats()["window_size"]
    learner.record_decision(
        features=[0.1] * 16, action=0, sla_hit=True, success=True, propensity=1.0
    )
    stats = learner.get_stats()
    assert stats["window_size"] == initial_count + 1


def test_should_update_threshold():
    """should_update 在样本数达到阈值时返回 True。"""
    learner = OnlineLearner(update_threshold=3)
    assert learner.should_update() is False

    learner.record_decision([0.1] * 16, action=0, sla_hit=True, success=True, propensity=1.0)
    assert learner.should_update() is False

    learner.record_decision([0.2] * 16, action=1, sla_hit=False, success=True, propensity=1.0)
    assert learner.should_update() is False

    learner.record_decision([0.3] * 16, action=2, sla_hit=True, success=False, propensity=1.0)
    assert learner.should_update() is True


def test_reward_calculation():
    """reward = success*0.9 + sla_hit*0.1。"""
    learner = OnlineLearner()
    # sla_hit=True, success=True → reward=1.0
    learner.record_decision(
        features=[0.1] * 16, action=0, sla_hit=True, success=True, propensity=1.0
    )
    sample = list(learner._window)[-1]
    assert sample[2] == 1.0  # reward

    # sla_hit=True, success=False → reward=0.1
    learner.record_decision(
        features=[0.2] * 16, action=1, sla_hit=True, success=False, propensity=1.0
    )
    sample = list(learner._window)[-1]
    assert sample[2] == 0.1

    # sla_hit=False, success=True → reward=0.9
    learner.record_decision(
        features=[0.3] * 16, action=2, sla_hit=False, success=True, propensity=1.0
    )
    sample = list(learner._window)[-1]
    assert sample[2] == 0.9

    # sla_hit=False, success=False → reward=0.0
    learner.record_decision(
        features=[0.4] * 16, action=0, sla_hit=False, success=False, propensity=1.0
    )
    sample = list(learner._window)[-1]
    assert sample[2] == 0.0


def test_window_sliding():
    """超过 window_size 时丢弃旧样本。"""
    learner = OnlineLearner(window_size=3)
    for i in range(5):
        learner.record_decision(
            features=[float(i)] * 16, action=i % 3, sla_hit=True, success=True, propensity=1.0
        )
    stats = learner.get_stats()
    assert stats["window_size"] == 3
    # 窗口应保留最后 3 条样本（i=2,3,4）
    samples = list(learner._window)
    assert samples[0][0][0] == 2.0  # features[0] of first sample = 2.0
    assert samples[1][0][0] == 3.0
    assert samples[2][0][0] == 4.0


def test_get_stats():
    """get_stats 返回完整统计字典。"""
    learner = OnlineLearner(
        window_size=100,
        epsilon=0.2,
        lr=0.01,
        update_threshold=50,
    )
    # 添加 3 条样本
    learner.record_decision(
        [0.1] * 16, action=0, sla_hit=True, success=True, propensity=1.0
    )  # reward=1.0
    learner.record_decision(
        [0.2] * 16, action=1, sla_hit=False, success=True, propensity=1.0
    )  # reward=0.9
    learner.record_decision(
        [0.3] * 16, action=2, sla_hit=True, success=False, propensity=1.0
    )  # reward=0.1

    stats = learner.get_stats()
    assert stats["window_size"] == 3
    assert stats["max_window_size"] == 100
    assert stats["avg_reward"] == (1.0 + 0.9 + 0.1) / 3
    assert stats["sla_hit_count"] == 2
    assert stats["success_count"] == 2
    assert stats["epsilon"] == 0.2
    assert stats["lr"] == 0.01
    assert stats["update_threshold"] == 50
    assert stats["explore_count"] == 0
    assert stats["total_count"] == 0
    assert stats["explore_rate"] == 0.0
    assert stats["should_update"] is False


@pytest.fixture
def policy_files(tmp_path, monkeypatch):
    monkeypatch.setenv("XCAGI_ROUTING_POLICIES_DIR", str(tmp_path))
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({"active_version": "4", "policies": [{"version": "4"}]}))
    return manifest


def test_candidate_artifacts_preserve_manifest_and_recover_orphans(policy_files, monkeypatch):
    monkeypatch.setattr(
        online_learner, "save_policy_state_dict", lambda path, model: path.write_bytes(model)
    )
    manifest = policy_files.read_bytes()
    first = online_learner._save_candidate(b"uncommitted-before-checkpoint", "a" * 64)
    # A restart reuses immutable bytes instead of allocating a global manifest version.
    assert online_learner._save_candidate(b"uncommitted-before-checkpoint", "a" * 64) == first
    next_digest = online_learner._save_candidate(b"another-candidate", "a" * 64)
    assert next_digest != first and policy_files.read_bytes() == manifest
    path = policy_files.parent / "learned" / ("a" * 64) / (first + ".pt")
    path.write_bytes(b"tampered")
    with pytest.raises(ValueError, match="hash conflict"):
        online_learner._save_candidate(b"uncommitted-before-checkpoint", "a" * 64)
    assert path.read_bytes() == b"tampered" and policy_files.read_bytes() == manifest


@pytest.mark.parametrize("damaged", ['{"broken"', "[]", '{"policies": [1]}'])
def test_corrupt_manifest_cannot_authorize_cached_policy(policy_files, monkeypatch, damaged):
    policy_files.write_text(damaged)
    monkeypatch.setattr(policy_nn, "_policy", object())
    monkeypatch.setattr(policy_nn, "torch", object())
    monkeypatch.setattr(policy_nn, "nn", object())
    assert policy_nn.get_policy() is None
    assert policy_files.read_text() == damaged


def test_accepted_manifest_hash_mismatch_never_reaches_loader(policy_files, monkeypatch):
    (policy_files.parent / "policy_v4.pt").write_bytes(b"tampered")
    policy_files.write_text(
        json.dumps(
            {
                "active_version": "4",
                "policies": [{"version": "4", "acceptance": "PASS", "sha256": "f" * 64}],
            }
        )
    )
    monkeypatch.setattr(policy_nn, "torch", object())
    monkeypatch.setattr(policy_nn, "nn", object())
    monkeypatch.setattr(policy_nn, "RoutingMLP", lambda: pytest.fail("tampered model loaded"))
    assert policy_nn.get_policy() is None


@pytest.mark.parametrize("override", [False, True])
@pytest.mark.parametrize("cached", [False, True])
@pytest.mark.parametrize(
    "release",
    [
        pytest.param({"sha256": "bound"}, id="no-acceptance"),
        pytest.param({"acceptance": "PASS"}, id="no-sha256"),
        pytest.param({"acceptance": "PASS", "sha256": ""}, id="empty-sha256"),
        pytest.param({"status": "active"}, id="active-only"),
        pytest.param({"status": "active", "acceptance": "PASS"}, id="active-unbound-pass"),
        pytest.param({"acceptance": "PASS", "sha256": "g" * 64}, id="invalid-sha256"),
        pytest.param({"acceptance": "PASS", "sha256": False}, id="nonstring-sha256"),
    ],
)
def test_incomplete_release_cannot_load_or_reuse_cached_policy(
    policy_files, monkeypatch, release, cached, override
):
    artifact = b"unapproved-fixture"
    digest = hashlib.sha256(artifact).hexdigest()
    (policy_files.parent / "policy_v4.pt").write_bytes(artifact)
    entry = {"version": "4", **release}
    if entry.get("sha256") == "bound":
        entry["sha256"] = digest
    policy_files.write_text(
        json.dumps({"active_version": "0" if override else "4", "policies": [entry]})
    )
    monkeypatch.setenv("XCAGI_ROUTING_POLICY_VERSION", "4" if override else "")
    monkeypatch.setattr(
        policy_nn,
        "_policy",
        SimpleNamespace(policy_identity={"policy_version": "4", "weights_sha256": digest})
        if cached
        else None,
    )
    monkeypatch.setattr(policy_nn, "torch", object())
    monkeypatch.setattr(policy_nn, "nn", object())
    monkeypatch.setattr(
        policy_nn, "RoutingMLP", lambda: pytest.fail("unapproved artifact reached loader")
    )
    assert policy_nn.get_policy() is None
    assert policy_nn._policy is None


def test_candidate_training_never_mutates_live_singleton_on_failure(policy_files, monkeypatch):
    class ActivePolicy:
        training = False
        policy_identity = {"policy_version": "fixture-v1", "weights_sha256": "a" * 64}

        def cpu(self):
            return self

        def train(self):
            self.training = True

        def __call__(self, _features):
            raise ValueError("controlled failure after entering train mode")

    active = ActivePolicy()
    monkeypatch.setattr(online_learner, "get_policy", lambda **_: active)
    monkeypatch.setattr(
        online_learner,
        "torch",
        SimpleNamespace(tensor=lambda data, **_: data, float32=None, long=None),
    )
    monkeypatch.setattr(online_learner, "nn", object())
    monkeypatch.setattr(online_learner, "_save_candidate", lambda *_: "d" * 64)
    learner = OnlineLearner()
    learner.record_decision([0.1] * 16, action=2, reward=0.4, propensity=1.0)
    assert learner.update_policy(scope="b" * 64, version="c" * 64) is None
    assert active.training is False
    assert json.loads(policy_files.read_text())["active_version"] == "4"


@pytest.mark.parametrize("override", [False, True])
def test_candidate_cannot_be_loaded_by_version_override(policy_files, monkeypatch, override):
    policy_files.write_text(
        json.dumps(
            {
                "active_version": "5" if not override else "4",
                "policies": [{"version": "5", "status": "candidate", "acceptance": "BLOCKED"}],
            }
        )
    )
    monkeypatch.setenv("XCAGI_ROUTING_POLICY_VERSION", "5" if override else "")
    monkeypatch.setattr(policy_nn, "torch", object())
    monkeypatch.setattr(policy_nn, "nn", object())
    monkeypatch.setattr(
        policy_nn, "RoutingMLP", lambda: pytest.fail("unapproved weights reached inference")
    )
    assert policy_nn.load_active_policy() is None


def test_cached_manifest_policy_is_denied_after_release_revocation(policy_files, monkeypatch):
    policy_files.write_text(
        json.dumps({"active_version": "4", "policies": [{"version": "4", "acceptance": "BLOCKED"}]})
    )
    monkeypatch.setattr(policy_nn, "_policy", object())
    monkeypatch.setattr(policy_nn, "torch", object())
    monkeypatch.setattr(policy_nn, "nn", object())
    assert policy_nn.get_policy() is None


def test_sql_candidate_snapshot_is_not_a_release_authorization(monkeypatch):
    monkeypatch.setattr(
        policy_nn, "load_learned_policy", lambda *_: pytest.fail("candidate reached inference")
    )
    claimed_release = {
        "mode": "full",
        "canary_ratio": 1.0,
        "active_policy": {
            "scope": "a" * 64,
            "version": "b" * 64,
            "sha256": "c" * 64,
            "stage": "full",
            "acceptance": "PASS",
            "approved": True,
        },
    }
    assert policy_nn.get_policy(scope="a" * 64, release=claimed_release) is None


@pytest.mark.parametrize("override", ["", "4"])
def test_explicitly_accepted_manifest_and_authorized_override_still_load(
    policy_files, monkeypatch, override
):
    class Model:
        def load_state_dict(self, state):
            assert state == {"weights": "fixture"}

        def eval(self):
            pass

        def to(self, device):
            assert device == "cpu"

    artifact = b"accepted-fixture"
    (policy_files.parent / "policy_v4.pt").write_bytes(artifact)
    policy_files.write_text(
        json.dumps(
            {
                "active_version": "4",
                "policies": [
                    {
                        "version": "4",
                        "acceptance": "PASS",
                        "sha256": hashlib.sha256(artifact).hexdigest(),
                    }
                ],
            }
        )
    )
    monkeypatch.setenv("XCAGI_ROUTING_POLICY_VERSION", override)
    monkeypatch.setattr(policy_nn, "_policy", None)
    monkeypatch.setattr(policy_nn, "_policy_device", "cpu")
    monkeypatch.setattr(
        policy_nn,
        "torch",
        SimpleNamespace(
            load=lambda *_args, **_kwargs: {"weights": "fixture"},
            cuda=SimpleNamespace(is_available=lambda: False),
        ),
    )
    monkeypatch.setattr(policy_nn, "nn", object())
    monkeypatch.setattr(policy_nn, "RoutingMLP", Model)
    assert isinstance(policy_nn.load_active_policy(), Model)


def test_conditional_projection_contract_does_not_grant_coverage_authority(ledger, monkeypatch):
    """Controlled grader boundary only; this test does not measure model quality."""
    store, factory = ledger
    run = verified_run(monkeypatch)
    report = {
        "protocol": "xcagi.decomposition-quality.v1",
        "status": "BLOCKED",
        "rules_sha256": "a" * 64,
        "rule_set_sha256": "b" * 64,
        "plan_sha256": "c" * 64,
        "plan_revision": 1,
        "sha256": "d" * 64,
        "rules_status": "PASS",
        "plan_history_status": "PASS",
        "dimensions": {
            key: {"status": "PASS", "evidence_level": "FACT"}
            for key in ("goal_coverage", "business_correctness")
        },
        "vetoes": dict.fromkeys(
            (
                "permission_violation",
                "false_completion",
                "duplicate_business_side_effect",
                "critical_goal_omission",
            ),
            "PASS",
        ),
    }
    monkeypatch.setattr(
        "app.application.agent_orchestrator.run_trace_quality.grade_decomposition",
        lambda _: copy.deepcopy(report),
    )
    save_run(factory, run)
    result = service.record_verified_run_feedback(run_id=run.run_id, user_id=run.user_id)
    assert not result["eligible"]  # No attributed routing action was recorded.
    assert result["decomposition_experience_eligible"]
    kwargs = {
        "identity": {"user_id": run.user_id, "tenant_id": "7", "mod_id": ""},
        "intent": run.intent,
        "available_actions": {(s.tool_id, s.action) for s in run.steps},
        "rule_set_sha256": "b" * 64,
    }
    patterns = service.recall_decomposition_experiences(**kwargs)
    assert len(patterns) == 1
    pattern = patterns[0]
    assert pattern["kind"] == "success_pattern" and pattern["status"] == "BLOCKED"
    assert pattern["training_eligible"] is False and pattern["permission_granted"] is False
    assert "params" not in json.dumps(pattern) and "description" not in json.dumps(pattern)
    assert not service.recall_decomposition_experiences(**{**kwargs, "available_actions": set()})
    assert not service.recall_decomposition_experiences(
        **{**kwargs, "identity": {**kwargs["identity"], "tenant_id": "8"}}
    )
    assert not service.recall_decomposition_experiences(**{**kwargs, "rule_set_sha256": "e" * 64})
    with factory() as db:
        entry = db.scalar(select(NeuroEventLog))
        entry_id, original = entry.id, json.loads(entry.payload)
    for foreign_scope in (False, True):
        altered = copy.deepcopy(original)
        if foreign_scope:
            altered["extra"].update(tenant_id="8", mod_id="foreign")
        else:
            altered["extra"]["decomposition_experience"]["nodes"] = []
        projection = altered["extra"]["decomposition_experience"]
        projection["projection_sha256"] = storage.digest(
            {k: v for k, v in projection.items() if k != "projection_sha256"}
        )
        altered["scope"] = storage.scope_for(altered["extra"])
        altered["event_id"] = storage.digest(
            {k: v for k, v in altered.items() if k not in {"ts", "event_id"}}
        )
        with factory.begin() as db:
            entry = db.get(NeuroEventLog, entry_id)
            entry.payload, entry.source, entry.correlation_id = (
                storage.canonical(altered),
                altered["scope"],
                altered["event_id"],
            )
        identity = (
            {**kwargs["identity"], "tenant_id": "8", "mod_id": "foreign"}
            if foreign_scope
            else kwargs["identity"]
        )
        assert not service.recall_decomposition_experiences(**{**kwargs, "identity": identity})
    with factory.begin() as db:
        entry = db.get(NeuroEventLog, entry_id)
        entry.payload, entry.source, entry.correlation_id = (
            storage.canonical(original),
            original["scope"],
            original["event_id"],
        )
        for bad in (
            "{bad-json",
            "[]",
            '{"extra": []}',
            '{"extra": {"decomposition_experience": []}}',
            storage.canonical(
                {
                    **original,
                    "extra": {
                        **original["extra"],
                        "decomposition_experience": {
                            **original["extra"]["decomposition_experience"],
                            "nodes": 7,
                        },
                    },
                }
            ),
        ):
            db.add(
                NeuroEventLog(
                    created_at=datetime.now(UTC),
                    event_type=storage.EVENT_TYPE,
                    source=original["scope"],
                    payload=bad,
                )
            )
    assert len(service.recall_decomposition_experiences(**kwargs)) == 1
    with factory.begin() as db:
        original_source = json.loads(db.get(AgentRunRecord, run.run_id).payload_json)
        for bad_kind in ("dependency", "goal_contract"):
            payload = copy.deepcopy(original_source)
            payload["run_id"] = "corrupt-source-" + bad_kind
            if bad_kind == "dependency":
                payload["steps"][0]["depends_on"] = [{"unhashable": "dependency"}]
            else:
                payload["metadata"]["runtime_goal_contract"] = {"request": []}
            db.add(
                AgentRunRecord(
                    run_id=payload["run_id"],
                    user_id=run.user_id,
                    status=run.status,
                    message=run.message,
                    payload_json=storage.canonical(payload),
                    created_at=run.created_at,
                    updated_at=run.updated_at,
                )
            )
            forged = copy.deepcopy(original)
            forged["extra"].update(
                run_id=payload["run_id"], source_payload_sha256=storage.digest(payload)
            )
            forged["event_id"] = storage.digest(
                {k: v for k, v in forged.items() if k not in {"ts", "event_id"}}
            )
            db.add(
                NeuroEventLog(
                    created_at=datetime.now(UTC),
                    event_type=storage.EVENT_TYPE,
                    source=forged["scope"],
                    correlation_id=forged["event_id"],
                    payload=storage.canonical(forged),
                )
            )
    assert len(service.recall_decomposition_experiences(**kwargs)) == 1
    with monkeypatch.context() as patch:

        def programming_error(_run):
            raise TypeError("controlled grader defect")

        patch.setattr(
            "app.application.agent_orchestrator.run_trace_quality.grade_decomposition",
            programming_error,
        )
        with pytest.raises(TypeError, match="controlled grader defect"):
            service.recall_decomposition_experiences(**kwargs)
    report["status"] = "FAIL"  # A confirmed integrity failure cannot teach success.
    assert not service.recall_decomposition_experiences(**kwargs)
    report["status"] = "BLOCKED"
    with factory.begin() as db:
        source = db.get(AgentRunRecord, run.run_id)
        payload = json.loads(source.payload_json)
        payload["final_output"] = {"success": False}
        source.payload_json = storage.canonical(payload)  # Deliberately keep the old timestamp.
    assert not service.recall_decomposition_experiences(**kwargs)


def test_untrusted_decomposition_projection_cannot_become_retrievable(ledger):
    store, factory = ledger
    raw = observation()
    raw["decomposition_experience_eligible"] = True
    raw["extra"].update(
        source="agent_run_sql_readback", decomposition_experience={"kind": "success_pattern"}
    )
    store.append(raw, decomposition_attested=True)
    assert rows(factory)[0]["decomposition_experience_eligible"] is False


@pytest.mark.parametrize("original_inventory_available", [True, False])
def test_native_public_plan_experience_revalidates_original_obligations(
    ledger, verifier, original_inventory_available
):
    from app.application.agent_orchestrator.run_trace_quality import (
        freeze_decomposition_rules,
        freeze_trace_rules,
    )
    from app.application.agent_orchestrator.trace_observation import record_sdk_event
    from app.infrastructure.xiaox.lifecycle import begin_runtime_attempt

    _, factory = ledger
    run = verifier.run
    run.intent, run.status = "xiaox.runtime", "running"
    freeze_trace_rules(run)
    rules = freeze_decomposition_rules(run)
    run.add_event("run.started")
    runtime = run.metadata["xiaox_runtime"]
    runtime.update(thread_id="thread-one", generation=1)
    begin_runtime_attempt(run, runtime, generation=1, host_attempt=1)
    record_sdk_event(
        run,
        runtime,
        {
            "method": "turn/started",
            "thread_id": "thread-one",
            "turn_id": "turn-one",
            "payload": {"turn": {"id": "turn-one", "status": "inProgress"}},
        },
        round_number=1,
    )
    record_sdk_event(
        run,
        runtime,
        {
            "method": "turn/plan/updated",
            "thread_id": "thread-one",
            "turn_id": "turn-one",
            "payload": {"plan": [{"step": "query requested records", "status": "inProgress"}]},
        },
        round_number=1,
    )
    record_sdk_event(
        run,
        runtime,
        {
            "method": "turn/completed",
            "thread_id": "thread-one",
            "turn_id": "turn-one",
            "payload": {"turn": {"id": "turn-one", "status": "completed"}},
        },
        round_number=1,
    )
    verifier.replies = [response(review(goal(), goal("再查询second", goal_id="second")))]
    run.metadata["runtime_goal_verification"] = verifier.verify()
    runtime["calls"] = {row["call_id"]: row for row in verifier.rows}
    run.final_output["xiaox_result"] = {"output": verifier.output}
    run.status = "completed"
    run.add_event("run.completed")
    if not original_inventory_available:
        runtime["model_requests"].pop("fixture_inventory_extract")
    save_run(factory, run)
    result = service.record_verified_run_feedback(run_id=run.run_id, user_id=run.user_id)
    assert result["decomposition_experience_eligible"] is original_inventory_available
    sample = rows(factory)[-1]
    assert not sample["eligible"]  # Public SDK plans do not establish routing propensity.
    assert sample["reward"] == (1.0 if original_inventory_available else None)
    found = service.recall_decomposition_experiences(
        identity={"user_id": run.user_id, "tenant_id": "7", "mod_id": ""},
        intent=run.intent,
        available_actions={("products", "query")},
        rule_set_sha256=rules["rule_set_sha256"],
    )
    assert len(found) == (1 if original_inventory_available else 0)
    pattern = sample["extra"]["decomposition_experience"]
    assert pattern["kind"] == ("success_pattern" if original_inventory_available else "diagnostic")
    assert pattern["listed_goal_verification"]["original_obligation_coverage"] == (
        "PASS" if original_inventory_available else "BLOCKED"
    )
    assert pattern["source_scope"] == "sdk_public_plan_observations_not_executable_plan_graphs"
    assert pattern["node_count"] is pattern["dependency_count"] is None
    assert pattern["nodes"] == [] and len(pattern["observed_actions"]) == 2
    assert bool(pattern["goal_contributions"]) is original_inventory_available
    assert pattern["training_eligible"] is False
    assert "query requested records" not in json.dumps(pattern)

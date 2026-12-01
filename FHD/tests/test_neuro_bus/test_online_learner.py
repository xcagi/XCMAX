"""OnlineLearner 单元测试 — Contextual Bandit 在线微调器。"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from app.neuro_bus.routing import online_learner, policy_nn
from app.neuro_bus.routing.online_learner import OnlineLearner


def test_should_explore_returns_bool():
    for epsilon, expected in ((0.0, False), (1.0, True)):
        learner = OnlineLearner(epsilon=epsilon)
        assert learner.should_explore() is expected
        assert learner.get_stats()["explore_count"] == int(expected)


def test_record_decision_adds_to_window():
    """record_decision 将样本加入滑动窗口。"""
    learner = OnlineLearner()
    initial_count = learner.get_stats()["window_size"]
    learner.record_decision(
        features=[0.1] * 16,
        action=0,
        sla_hit=True,
        success=True,
    )
    stats = learner.get_stats()
    assert stats["window_size"] == initial_count + 1


def test_should_update_threshold():
    """should_update 在样本数达到阈值时返回 True。"""
    learner = OnlineLearner(update_threshold=3)
    assert learner.should_update() is False

    learner.record_decision([0.1] * 16, action=0, sla_hit=True, success=True)
    assert learner.should_update() is False

    learner.record_decision([0.2] * 16, action=1, sla_hit=False, success=True)
    assert learner.should_update() is False

    learner.record_decision([0.3] * 16, action=2, sla_hit=True, success=False)
    assert learner.should_update() is True


def test_reward_calculation():
    """reward = sla_hit*0.6 + success*0.4。"""
    learner = OnlineLearner()
    # sla_hit=True, success=True → reward=1.0
    learner.record_decision(
        features=[0.1] * 16,
        action=0,
        sla_hit=True,
        success=True,
    )
    sample = list(learner._window)[-1]
    assert sample[2] == 1.0  # reward

    # sla_hit=True, success=False → reward=0.6
    learner.record_decision(
        features=[0.2] * 16,
        action=1,
        sla_hit=True,
        success=False,
    )
    sample = list(learner._window)[-1]
    assert sample[2] == 0.6

    # sla_hit=False, success=True → reward=0.4
    learner.record_decision(
        features=[0.3] * 16,
        action=2,
        sla_hit=False,
        success=True,
    )
    sample = list(learner._window)[-1]
    assert sample[2] == 0.4

    # sla_hit=False, success=False → reward=0.0
    learner.record_decision(
        features=[0.4] * 16,
        action=0,
        sla_hit=False,
        success=False,
    )
    sample = list(learner._window)[-1]
    assert sample[2] == 0.0


def test_window_sliding():
    """超过 window_size 时丢弃旧样本。"""
    learner = OnlineLearner(window_size=3)
    for i in range(5):
        learner.record_decision(
            features=[float(i)] * 16,
            action=i % 3,
            sla_hit=True,
            success=True,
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
    learner.record_decision([0.1] * 16, action=0, sla_hit=True, success=True)  # reward=1.0
    learner.record_decision([0.2] * 16, action=1, sla_hit=False, success=True)  # reward=0.4
    learner.record_decision([0.3] * 16, action=2, sla_hit=True, success=False)  # reward=0.6

    stats = learner.get_stats()
    assert stats["window_size"] == 3
    assert stats["max_window_size"] == 100
    assert stats["avg_reward"] == (1.0 + 0.4 + 0.6) / 3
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


def test_candidate_keeps_active_version_and_resumes_frozen_cohort_after_checkpoint_crash(
    policy_files, monkeypatch
):
    weights = policy_files.parent / "policy_v5.pt"
    learner = OnlineLearner()
    assert learner._next_version() == "5"
    weights.write_bytes(b"test-owned-candidate-weights")
    learner._update_manifest("5", weights, dataset_sha256="a" * 64)
    document = json.loads(policy_files.read_text())
    assert document["active_version"] == "4"
    assert document["policies"][-1]["acceptance"] == "BLOCKED"
    monkeypatch.setattr(
        learner, "_train_candidate", lambda *_: pytest.fail("cohort was already trained")
    )
    assert learner.update_policy(dataset_sha256="a" * 64) == "5"
    assert json.loads(policy_files.read_text()) == document
    weights.write_bytes(b"tampered")
    assert learner.update_policy(dataset_sha256="a" * 64) is None


def test_corrupt_or_duplicate_manifest_cannot_replace_current_policy(policy_files):
    weights = policy_files.parent / "policy_v4.pt"
    weights.write_bytes(b"weights")
    learner = OnlineLearner()
    original = policy_files.read_bytes()
    with pytest.raises(ValueError, match="already exists"):
        learner._update_manifest("4", weights)
    assert policy_files.read_bytes() == original
    for damaged in ('{"broken"', "[]", '{"policies": [1]}'):
        policy_files.write_text(damaged)
        with pytest.raises(ValueError):
            learner._next_version()
        with pytest.raises(ValueError):
            learner._update_manifest("5", weights)
        assert policy_files.read_text() == damaged


def test_crash_after_weights_before_manifest_does_not_permanently_block_candidates(policy_files):
    orphan = policy_files.parent / "policy_v5.pt"
    orphan.write_bytes(b"candidate-written-before-manifest-crash")
    learner = OnlineLearner()
    assert learner._next_version() == "6"
    assert orphan.read_bytes() == b"candidate-written-before-manifest-crash"
    assert json.loads(policy_files.read_text())["active_version"] == "4"


def test_candidate_training_never_mutates_live_singleton_on_failure(policy_files, monkeypatch):
    class ActivePolicy:
        training = False

        def train(self):
            self.training = True

        def __call__(self, _features):
            raise ValueError("controlled failure after entering train mode")

    active = ActivePolicy()
    monkeypatch.setattr(online_learner, "get_policy", lambda: active)
    monkeypatch.setattr(
        online_learner,
        "torch",
        SimpleNamespace(tensor=lambda data, **_: data, float32=None, long=None),
    )
    monkeypatch.setattr(online_learner, "nn", object())
    learner = OnlineLearner()
    learner.record_decision([0.1] * 16, action=2, reward=0.4)
    assert learner.update_policy(dataset_sha256="b" * 64) is None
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


@pytest.mark.parametrize("override", ["", "4"])
def test_legacy_active_and_authorized_override_still_load(policy_files, monkeypatch, override):
    class Model:
        def load_state_dict(self, state):
            assert state == {"weights": "fixture"}

        def to(self, device):
            assert device == "cpu"

    setattr(Model, "eval", lambda _self: None)

    (policy_files.parent / "policy_v4.pt").write_bytes(b"legacy-fixture")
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

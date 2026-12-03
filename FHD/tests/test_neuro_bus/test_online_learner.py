"""OnlineLearner 单元测试 — Contextual Bandit 在线微调器。"""

from __future__ import annotations

import hashlib
import json
import math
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
        propensity=0.5,
    )
    stats = learner.get_stats()
    assert stats["window_size"] == initial_count + 1


def test_should_update_threshold():
    """should_update 在样本数达到阈值时返回 True。"""
    learner = OnlineLearner(update_threshold=3)
    assert learner.should_update() is False

    learner.record_decision([0.1] * 16, action=0, sla_hit=True, success=True, propensity=0.5)
    assert learner.should_update() is False

    learner.record_decision([0.2] * 16, action=1, sla_hit=False, success=True, propensity=0.5)
    assert learner.should_update() is False

    learner.record_decision([0.3] * 16, action=2, sla_hit=True, success=False, propensity=0.5)
    assert learner.should_update() is True


def test_reward_calculation():
    """只有已核验成功的结果可以获得 SLA 奖励。"""
    learner = OnlineLearner()
    # sla_hit=True, success=True → reward=1.0
    learner.record_decision(
        features=[0.1] * 16,
        action=0,
        sla_hit=True,
        success=True,
        propensity=0.5,
    )
    sample = list(learner._window)[-1]
    assert sample[2] == 1.0  # reward

    # sla_hit=True, success=False → reward=0.0
    learner.record_decision(
        features=[0.2] * 16,
        action=1,
        sla_hit=True,
        success=False,
        propensity=0.5,
    )
    sample = list(learner._window)[-1]
    assert sample[2] == 0.0

    # sla_hit=False, success=True → reward=0.9
    learner.record_decision(
        features=[0.3] * 16,
        action=2,
        sla_hit=False,
        success=True,
        propensity=0.5,
    )
    sample = list(learner._window)[-1]
    assert sample[2] == 0.9

    # sla_hit=False, success=False → reward=0.0
    learner.record_decision(
        features=[0.4] * 16,
        action=0,
        sla_hit=False,
        success=False,
        propensity=0.5,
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
            propensity=0.5,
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
        [0.1] * 16, action=0, sla_hit=True, success=True, propensity=0.5
    )  # reward=1.0
    learner.record_decision(
        [0.2] * 16, action=1, sla_hit=False, success=True, propensity=0.5
    )  # reward=0.9
    learner.record_decision(
        [0.3] * 16, action=2, sla_hit=True, success=False, propensity=0.5
    )  # reward=0.0

    stats = learner.get_stats()
    assert stats["window_size"] == 3
    assert stats["max_window_size"] == 100
    assert stats["avg_reward"] == (1.0 + 0.9) / 3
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
    learner = OnlineLearner()
    learner.record_decision([0.1] * 16, action=2, reward=0.4, success=True, propensity=0.5)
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
    parameters = {"weights": 0.25}

    class Model:
        def __init__(self, **_kwargs):
            self.parameters = {}

        def load_state_dict(self, state):
            assert state == parameters
            self.parameters = state

        def state_dict(self):
            return self.parameters

        def train(self, mode=True):
            assert mode is False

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
            load=lambda *_args, **_kwargs: parameters,
            isfinite=lambda weight: SimpleNamespace(
                all=lambda: SimpleNamespace(item=lambda: math.isfinite(weight))
            ),
            cuda=SimpleNamespace(is_available=lambda: False),
        ),
    )
    monkeypatch.setattr(policy_nn, "nn", object())
    monkeypatch.setattr(policy_nn, "RoutingMLP", Model)
    loaded = policy_nn.load_active_policy()
    assert isinstance(loaded, Model)
    assert loaded.policy_identity == {
        "policy_version": "4",
        "weights_sha256": hashlib.sha256(artifact).hexdigest(),
    }

"""OnlineLearner 单元测试 — Contextual Bandit 在线微调器。"""

from __future__ import annotations

import copy
import hashlib
import json
from collections import OrderedDict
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
        {"success": None},
        {"success": False},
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
    """SLA is a secondary reward only after verified business success."""
    learner = OnlineLearner()
    # sla_hit=True, success=True → reward=1.0
    learner.record_decision(
        features=[0.1] * 16, action=0, sla_hit=True, success=True, propensity=1.0
    )
    sample = list(learner._window)[-1]
    assert sample[2] == 1.0  # reward

    # sla_hit=True, success=False → reward=0.0
    learner.record_decision(
        features=[0.2] * 16, action=1, sla_hit=True, success=False, propensity=1.0
    )
    sample = list(learner._window)[-1]
    assert sample[2] == 0.0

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


@pytest.fixture
def tensor_policy(policy_files, monkeypatch):
    torch = pytest.importorskip("torch")
    pytest.importorskip("torch.nn", reason="Real PyTorch tensors are required")
    model = policy_nn.RoutingMLP()
    with torch.no_grad():
        for parameter in model.parameters():
            parameter.zero_()
    model.eval()
    path = policy_files.parent / "policy_v4.pt"
    policy_nn.save_policy_state_dict(path, model)
    sha256 = hashlib.sha256(path.read_bytes()).hexdigest()
    model.policy_identity = {"policy_version": "4", "weights_sha256": sha256}
    policy_files.write_text(
        json.dumps(
            {
                "active_version": "4",
                "policies": [{"version": "4", "acceptance": "PASS", "sha256": sha256}],
            }
        )
    )
    monkeypatch.setattr(policy_nn, "_policy", None)
    monkeypatch.setattr(policy_nn, "_learned_policies", OrderedDict())
    monkeypatch.setattr(torch.cuda, "is_available", lambda: False)
    return torch, model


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
        pytest.param({"status": "revoked", "acceptance": "PASS", "sha256": "bound"}, id="revoked"),
        pytest.param(
            {"status": "rejected", "acceptance": "PASS", "sha256": "bound"}, id="rejected"
        ),
        pytest.param(
            {"stage": "rolled_back", "acceptance": "PASS", "sha256": "bound"}, id="rolled-back"
        ),
        pytest.param(
            {"stage": "invalidated", "acceptance": "PASS", "sha256": "bound"}, id="invalidated"
        ),
        pytest.param(
            {"lineage_status": "INVALID", "acceptance": "PASS", "sha256": "bound"},
            id="lineage-invalid",
        ),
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


def test_candidate_training_never_mutates_live_singleton_on_failure(
    policy_files, monkeypatch, tensor_policy
):
    torch, active = tensor_policy
    before = {key: value.clone() for key, value in active.state_dict().items()}

    def fail_training(module, _features):
        if module.training:
            raise ValueError("controlled failure after entering train mode")

    active.register_forward_pre_hook(fail_training)
    monkeypatch.setattr(online_learner, "get_policy", lambda **_: active)
    learner = OnlineLearner()
    learner.record_decision([0.1] * 16, action=2, reward=0.4, success=True, propensity=1.0)
    assert learner.update_policy(scope="b" * 64, version="c" * 64) is None
    assert active.training is False
    assert all(torch.equal(before[key], value) for key, value in active.state_dict().items())
    assert learner.last_candidate is None and learner.get_stats()["window_size"] == 1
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
    policy_files, monkeypatch, override, tensor_policy
):
    torch, baseline = tensor_policy
    monkeypatch.setenv("XCAGI_ROUTING_POLICY_VERSION", override)
    loaded = policy_nn.load_active_policy()
    assert isinstance(loaded, policy_nn.RoutingMLP)
    assert loaded.policy_identity == baseline.policy_identity
    assert all(
        torch.equal(baseline.state_dict()[key], value) for key, value in loaded.state_dict().items()
    )


@pytest.mark.parametrize("reward", [0.0, 1.0])
def test_real_tensor_training_has_failure_direction_and_roundtrips(
    policy_files, tensor_policy, reward
):
    torch, active = tensor_policy
    before = {key: value.clone() for key, value in active.state_dict().items()}
    manifest_before = policy_files.read_bytes()
    features = torch.tensor([[0.1] * 16])
    with torch.no_grad():
        original = active(features).softmax(dim=1)[0, 1].item()
    learner = OnlineLearner(update_threshold=1)
    learner.record_decision([0.1] * 16, 1, reward=reward, success=bool(reward), propensity=0.5)
    version = learner.update_policy(scope="a" * 64, version="b" * 64, base_policy=active)
    candidate = learner.last_candidate
    assert version and candidate["acceptance"] == "BLOCKED"
    loaded = policy_nn.load_learned_policy("a" * 64, candidate)
    with torch.no_grad():
        updated = loaded(features).softmax(dim=1)[0, 1].item()
    assert updated > original if reward else updated < original
    assert policy_files.read_bytes() == manifest_before
    assert all(torch.equal(before[key], value) for key, value in active.state_dict().items())
    assert not active.training and not loaded.training
    assert candidate["numerical_health"]["status"] == "PASS"
    assert candidate["experiment"]["configuration"]["torch_version"] == str(torch.__version__)
    assert learner.update_policy(scope="a" * 64, version="b" * 64, base_policy=active) == version
    assert (
        learner.last_candidate == candidate
    )  # Stable checkpoint identity and exact bytes on retry.
    assert len(list((policy_files.parent / "learned" / ("a" * 64)).glob("*.pt"))) == 2
    assert not list(policy_files.parent.rglob("*.pending"))


def test_tiny_logged_propensity_stays_logged_while_update_is_bounded(tensor_policy):
    torch, active = tensor_policy
    learner = OnlineLearner(update_threshold=1)
    learner.record_decision([0.1] * 16, 1, success=True, propensity=1e-300)
    assert learner.update_policy(scope="a" * 64, base_policy=active)
    candidate = learner.last_candidate
    assert abs(candidate["loss"]) <= 10.0
    assert candidate["numerical_health"]["minimum_logged_propensity"] == 1e-300
    assert candidate["numerical_health"]["clipped_propensity_count"] == 1
    assert candidate["numerical_health"]["gradient_norm"] > 1.0
    loaded = policy_nn.load_learned_policy("a" * 64, candidate)
    delta = torch.cat(
        [
            (parameter.detach() - old.detach()).flatten()
            for parameter, old in zip(loaded.parameters(), active.parameters(), strict=True)
        ]
    )
    assert torch.linalg.vector_norm(delta).item() <= learner.lr * 1.00001


@pytest.mark.parametrize("failure", ["feature_overflow", "gradient_nan", "updated_parameters_inf"])
def test_real_tensor_numeric_failures_keep_window_and_active_unchanged(
    tensor_policy, monkeypatch, failure
):
    torch, active = tensor_policy
    before = {key: value.clone() for key, value in active.state_dict().items()}
    if failure == "gradient_nan":
        clone = copy.deepcopy

        def poisoned_gradient(model):
            detached = clone(model)
            detached.net[-1].bias.register_hook(
                lambda gradient: torch.full_like(gradient, float("nan"))
            )
            return detached

        monkeypatch.setattr(online_learner.copy, "deepcopy", poisoned_gradient)
    elif failure == "updated_parameters_inf":
        step = torch.optim.SGD.step

        def poison_after_step(optimizer, *args, **kwargs):
            result = step(optimizer, *args, **kwargs)
            with torch.no_grad():
                optimizer.param_groups[0]["params"][0].fill_(float("inf"))
            return result

        monkeypatch.setattr(torch.optim.SGD, "step", poison_after_step)
    learner = OnlineLearner(update_threshold=1)
    learner.record_decision(
        [1e100 if failure == "feature_overflow" else 0.1] * 16,
        1,
        reward=1.0,
        success=True,
        propensity=1.0,
    )
    assert learner.update_policy(scope="a" * 64, base_policy=active) is None
    assert learner.last_error == "ValueError" and learner.last_candidate is None
    assert learner.get_stats()["window_size"] == 1
    assert all(torch.equal(before[key], value) for key, value in active.state_dict().items())


def test_cached_candidate_rechecks_live_source_revocation(tensor_policy, monkeypatch):
    _, active = tensor_policy
    learner = OnlineLearner(update_threshold=1)
    learner.record_decision([0.1] * 16, 1, reward=1.0, success=True, propensity=1.0)
    assert learner.update_policy(scope="a" * 64, base_policy=active)
    candidate = learner.last_candidate
    candidate["source_manifest"] = [{"event_id": "e" * 64}]
    candidate["training_sample_ids"] = ["e" * 64]
    candidate["evaluation_source_manifest"] = [{"event_id": "f" * 64}]
    refreshed = [
        {"event_id": "e" * 64, "source_validation": {"status": "VALID"}},
        {"event_id": "f" * 64, "source_validation": {"status": "VALID"}},
    ]
    monkeypatch.setattr(
        storage,
        "get_learning_store",
        lambda: SimpleNamespace(refresh_samples=lambda _scope, _manifest: refreshed),
    )
    assert policy_nn.load_learned_policy("a" * 64, candidate) is not None
    refreshed[1]["source_validation"]["status"] = "INVALID"
    assert policy_nn.load_learned_policy("a" * 64, candidate) is None
    refreshed[1]["source_validation"]["status"] = "VALID"
    refreshed[0]["source_validation"]["status"] = "INVALID"
    assert policy_nn.load_learned_policy("a" * 64, candidate) is None
    refreshed[0]["source_validation"]["status"] = "UNBOUND"
    assert policy_nn.load_learned_policy("a" * 64, candidate) is None
    refreshed.clear()
    assert policy_nn.load_learned_policy("a" * 64, candidate) is None


@pytest.mark.parametrize("stage", ["rejected", "revoked", "invalidated", "rolled_back"])
def test_cached_candidate_cannot_load_after_withdrawal(tensor_policy, stage):
    _, active = tensor_policy
    learner = OnlineLearner(update_threshold=1)
    learner.record_decision([0.1] * 16, 1, reward=1.0, success=True, propensity=1.0)
    assert learner.update_policy(scope="a" * 64, base_policy=active)
    candidate = learner.last_candidate
    assert policy_nn.load_learned_policy("a" * 64, candidate) is not None
    assert policy_nn.load_learned_policy("a" * 64, {**candidate, "stage": stage}) is None


def _local_outcome(success=True):
    return {
        "status": "verified",
        "independent": True,
        "success": success,
        "evidence_sha256": "e" * 64,
        "decision_id": "d" * 64,
        "action": "parallel",
    }


@pytest.mark.parametrize(
    "override",
    [
        {"status": "unknown"},
        {"independent": False},
        {"success": None},
        {"action": "serial"},
        {"evidence_sha256": ""},
        {"decision_id": ""},
    ],
)
def test_native_root_outcome_cannot_manufacture_local_training_credit(override):
    learner = OnlineLearner(purpose="replanning")
    with pytest.raises(ValueError, match="local action attribution"):
        learner.record_decision(
            [0.1] * 16,
            2,
            reward=1.0,
            success=True,
            local_outcome={**_local_outcome(), **override},
        )
    with pytest.raises(ValueError, match="local action attribution"):
        learner.record_decision([0.1] * 16, 2, reward=1.0, success=True)
    assert learner.get_stats()["window_size"] == 0


@pytest.mark.parametrize("success", [False, True])
def test_native_critic_uses_real_bce_without_invented_propensity(
    tensor_policy, policy_files, success
):
    from app.domain.task_lifecycle.replanning import FEATURE_SCHEMA, STRATEGIES

    torch, routing = tensor_policy
    active = policy_nn.RoutingMLP(purpose="replanning")
    with torch.no_grad():
        for parameter in active.parameters():
            parameter.zero_()
    active.eval()
    baseline_file = policy_files.parent / "critic.pt"
    policy_nn.save_policy_state_dict(baseline_file, active)
    active.policy_identity = {
        "policy_version": "critic-baseline",
        "weights_sha256": hashlib.sha256(baseline_file.read_bytes()).hexdigest(),
    }
    learner = OnlineLearner(purpose="replanning", action_space=STRATEGIES, update_threshold=1)
    learner.record_decision([0.1] * 16, 2, success=success, local_outcome=_local_outcome(success))
    assert learner.update_policy(scope="a" * 64, base_policy=routing) is None
    assert learner.update_policy(scope="a" * 64, base_policy=active)
    candidate = learner.last_candidate
    loaded = policy_nn.load_learned_policy("a" * 64, candidate, purpose="replanning")
    with torch.no_grad():
        probabilities = loaded(torch.tensor([[0.1] * 16])).sigmoid()[0]
    assert float(probabilities[2]) > 0.5 if success else float(probabilities[2]) < 0.5
    assert all(float(probabilities[index]) == 0.5 for index in (0, 1, 3, 4))
    assert all(
        bool(torch.equal(value, torch.zeros_like(value))) for value in active.state_dict().values()
    )
    assert candidate["model_spec"]["feature_schema"] == FEATURE_SCHEMA
    assert candidate["acceptance"] == "BLOCKED"
    assert candidate["experiment"]["configuration"]["objective"] == "observed_action_bce_v1"
    assert candidate["numerical_health"]["minimum_logged_propensity"] is None
    with pytest.raises(ValueError, match="purpose"):
        policy_nn.load_learned_policy("a" * 64, candidate)
    altered = copy.deepcopy(candidate)
    altered["model_spec"]["action_space"].reverse()
    with pytest.raises(ValueError, match="schema"):
        policy_nn.load_learned_policy("a" * 64, altered, purpose="replanning")
    route_learner = OnlineLearner(update_threshold=1)
    route_learner.record_decision([0.1] * 16, 0, success=True, propensity=1.0)
    assert route_learner.update_policy(scope="a" * 64, base_policy=active) is None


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

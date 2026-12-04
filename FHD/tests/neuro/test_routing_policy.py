import hashlib
import json

import pytest

from app.neuro_bus.routing import policy_nn
from app.neuro_bus.routing.features import build_routing_features
from app.neuro_bus.routing.policy_nn import FEATURE_DIM, predict_action_index


def test_feature_vector_length():
    v = build_routing_features("打印出货单", event=None, extra={"intent_confidence": 0.9})
    assert len(v) == FEATURE_DIM


@pytest.fixture
def accepted_policy(tmp_path, monkeypatch):
    torch_mod = policy_nn.torch
    if torch_mod is None or not hasattr(torch_mod, "Tensor"):
        pytest.skip("PyTorch not available")

    from app.neuro_bus.routing.policy_nn import RoutingMLP

    model = RoutingMLP()
    with torch_mod.no_grad():
        for parameter in model.parameters():
            parameter.zero_()
        model.net[-1].bias.copy_(torch_mod.tensor([0.0, 1.0, 2.0]))
    weights = tmp_path / "policy_v0.pt"
    torch_mod.save(model.state_dict(), weights)
    manifest = tmp_path / "manifest.json"
    manifest.write_text(
        json.dumps(
            {
                "active_version": "0",
                "policies": [
                    {
                        "version": "0",
                        "path": weights.name,
                        "acceptance": "PASS",
                        "sha256": hashlib.sha256(weights.read_bytes()).hexdigest(),
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("XCAGI_ROUTING_POLICIES_DIR", str(tmp_path))
    monkeypatch.delenv("XCAGI_ROUTING_POLICY_VERSION", raising=False)
    monkeypatch.setattr(policy_nn, "_policy", None)
    monkeypatch.setattr(policy_nn, "_policy_device", "cpu")
    monkeypatch.setattr(torch_mod.cuda, "is_available", lambda: False)
    return torch_mod, model, weights, manifest


def test_policy_predict_with_in_memory_model(accepted_policy):
    """从临时已核验 manifest 加载真实 MLP，验证 Tensor 推理。"""
    idx = predict_action_index([0.1] * FEATURE_DIM)
    assert idx == 2


@pytest.mark.parametrize("mask", [[False, False, False], [], [True], [1, True, True]])
def test_all_prediction_apis_reject_invalid_or_empty_feasible_actions(accepted_policy, mask):
    assert policy_nn.predict_with_receipt([0.1] * FEATURE_DIM, mask) == (-1, 0.0, {})
    assert predict_action_index([0.1] * FEATURE_DIM, mask) == -1


@pytest.mark.parametrize("features", [[0.1], [float("nan")] * 16, [1e100] * 16])
def test_inference_rejects_invalid_or_float32_overflow_features(accepted_policy, features):
    assert policy_nn.predict_with_receipt(features) == (-1, 0.0, {})


def test_model_confidence_is_distinct_from_actual_deterministic_propensity(accepted_policy):
    action, confidence, receipt = policy_nn.predict_with_receipt([0.1] * FEATURE_DIM)
    assert action == 2 and 0 < confidence < 1
    assert receipt["behavior_probabilities"] == [0.0, 0.0, 1.0]
    action, _, receipt = policy_nn.predict_with_receipt([0.1] * FEATURE_DIM, [True, True, False])
    assert action == 1 and receipt["behavior_probabilities"] == [0.0, 1.0, 0.0]
    assert receipt["action_mask"] == [True, True, False]


@pytest.mark.parametrize("bad", [float("nan"), float("inf")])
def test_accepted_hash_does_not_make_nonfinite_tensor_artifact_usable(accepted_policy, bad):
    torch, model, weights, manifest = accepted_policy
    with torch.no_grad():
        model.net[-1].bias[0] = bad
    torch.save(model.state_dict(), weights)
    entries = json.loads(manifest.read_text())
    entries["policies"][0]["sha256"] = hashlib.sha256(weights.read_bytes()).hexdigest()
    manifest.write_text(json.dumps(entries))
    assert policy_nn.get_policy() is None
    assert policy_nn.predict_with_receipt([0.1] * 16) == (-1, 0.0, {})


def test_version_pin_keeps_original_policy_but_cannot_bypass_current_revocation(
    accepted_policy, monkeypatch
):
    torch, model, weights, manifest = accepted_policy
    entries = json.loads(manifest.read_text())
    with torch.no_grad():
        model.net[-1].bias.copy_(torch.tensor([3.0, 0.0, 0.0]))
    newer = weights.with_name("policy_v1.pt")
    policy_nn.save_policy_state_dict(newer, model)
    entries["active_version"] = "1"
    entries["policies"].append(
        {
            "version": "1",
            "path": newer.name,
            "acceptance": "PASS",
            "sha256": hashlib.sha256(newer.read_bytes()).hexdigest(),
        }
    )
    manifest.write_text(json.dumps(entries))
    monkeypatch.setenv("XCAGI_ROUTING_POLICY_VERSION", "1")
    action, _, receipt = policy_nn.predict_with_receipt([0.1] * 16, policy_version="0")
    assert action == 2 and receipt["policy_version"] == "0"
    assert policy_nn.predict_with_receipt([0.1] * 16)[0] == 0
    entries["policies"][0]["status"] = "revoked"
    manifest.write_text(json.dumps(entries))
    assert policy_nn.predict_with_receipt([0.1] * 16, policy_version="0") == (-1, 0.0, {})
    assert policy_nn.predict_with_receipt([0.1] * 16)[0] == 0


def test_ambiguous_manifest_version_cannot_hide_revocation(accepted_policy):
    _, _, _, manifest = accepted_policy
    entries = json.loads(manifest.read_text())
    entries["policies"].append({**entries["policies"][0], "status": "revoked"})
    manifest.write_text(json.dumps(entries))
    assert policy_nn.get_policy() is None


def test_native_critic_advice_requires_separate_current_approval(accepted_policy, monkeypatch):
    from app.domain.task_lifecycle.replanning import FEATURE_SCHEMA, STRATEGIES

    torch, _, weights, manifest = accepted_policy
    assert policy_nn.predict_replanning_outcomes([0.1] * 16) is None
    model = policy_nn.RoutingMLP(purpose="replanning")
    with torch.no_grad():
        for parameter in model.parameters():
            parameter.zero_()
        model.net[-1].bias.copy_(torch.tensor([-2.0, -1.0, 0.0, 1.0, 2.0]))
    artifact = weights.with_name("native_critic.pt")
    policy_nn.save_policy_state_dict(artifact, model)
    entries = json.loads(manifest.read_text())
    entries["active_versions"] = {"replanning": "native-v1"}
    entry = {
        "version": "native-v1",
        "purpose": "replanning",
        "model_spec": model.model_spec,
        "path": artifact.name,
        "acceptance": "PASS",
        "scope": "a" * 64,
        "sha256": hashlib.sha256(artifact.read_bytes()).hexdigest(),
    }
    entries["policies"].append(entry)
    manifest.write_text(json.dumps(entries))
    monkeypatch.setenv("XCAGI_ROUTING_POLICY_VERSION", "0")
    assert policy_nn.predict_replanning_outcomes([0.1] * 16, scope="b" * 64) is None
    advice = policy_nn.predict_replanning_outcomes([0.1] * 16, scope="a" * 64)
    assert advice["behavior_probability"] is None
    assert (
        advice["evidence_level"] == "MODEL_ASSERTION" and advice["feature_schema"] == FEATURE_SCHEMA
    )
    assert tuple(advice["outcome_predictions"]) == STRATEGIES
    assert advice["outcome_predictions"]["parallel"] == 0.5
    assert advice["outcome_predictions"]["direct"] < advice["outcome_predictions"]["defer"]
    assert policy_nn.get_policy(policy_version="native-v1", scope="a" * 64) is None
    entry["status"] = "revoked"
    manifest.write_text(json.dumps(entries))
    assert (
        policy_nn.predict_replanning_outcomes(
            [0.1] * 16, scope="a" * 64, policy_version="native-v1"
        )
        is None
    )


@pytest.mark.parametrize("manifest_field", ["source_manifest", "evaluation_source_manifest"])
def test_cached_routing_model_rechecks_original_inventory_semantics(
    accepted_policy, monkeypatch, manifest_field
):
    from app.application import neuro_learning as service
    from app.infrastructure import neuro_learning as storage

    _, _, _, manifest = accepted_policy
    entries = json.loads(manifest.read_text())
    entries["policies"][0].update(scope="a" * 64, **{manifest_field: [{"event_id": "e" * 64}]})
    manifest.write_text(json.dumps(entries))
    row = {
        "event_id": "e" * 64,
        "purpose": "routing",
        "source_validation": {"status": "VALID"},
        "extra": {"source": "agent_run_sql_readback"},
    }
    from types import SimpleNamespace

    store = SimpleNamespace(refresh_samples=lambda scope, refs: [row])
    monkeypatch.setattr(storage, "get_learning_store", lambda: store)
    accepted = [True]
    checks = []

    def revalidate(value, *, store):
        checks.append(value["event_id"])
        return accepted[0]

    monkeypatch.setattr(service, "revalidate_learning_sample", revalidate)
    first = policy_nn.load_active_policy(scope="a" * 64)
    assert first is not None
    assert policy_nn.load_active_policy(scope="a" * 64) is first
    accepted[0] = False
    assert policy_nn.load_active_policy(scope="a" * 64) is None
    assert checks == ["e" * 64] * 3

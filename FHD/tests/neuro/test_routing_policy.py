import hashlib
import json

import pytest

from app.neuro_bus.routing.features import build_routing_features
from app.neuro_bus.routing.policy_nn import FEATURE_DIM, predict_action_index


def test_feature_vector_length():
    v = build_routing_features("打印出货单", event=None, extra={"intent_confidence": 0.9})
    assert len(v) == FEATURE_DIM


def test_policy_predict_with_in_memory_model(tmp_path, monkeypatch):
    """从临时已核验 manifest 加载真实 MLP，验证 Tensor 推理。"""
    import app.neuro_bus.routing.policy_nn as policy_nn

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
    (tmp_path / "manifest.json").write_text(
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
    idx = predict_action_index([0.1] * FEATURE_DIM)
    assert idx == 2

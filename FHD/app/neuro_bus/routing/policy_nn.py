"""Small MLP routing policy (PyTorch)."""

from __future__ import annotations

import hashlib
import json
import logging
from collections import OrderedDict
from pathlib import Path
from typing import TYPE_CHECKING, Any

from app.neuro_bus.routing.policy_paths import resolve_policy_file
from app.utils.operational_errors import RECOVERABLE_ERRORS

logger = logging.getLogger(__name__)

try:
    import torch
    import torch.nn as nn
except ImportError:  # pragma: no cover
    torch = None
    nn = None


FEATURE_DIM = 16
NUM_ACTIONS = 3

# Import-safe base: fall back to ``object`` when torch is absent so the module
# can be imported (and the rest of the API degrade to no-op) without PyTorch.
if TYPE_CHECKING:
    from torch.nn import Module as _NNModule
else:
    _NNModule = nn.Module if nn is not None else object


class RoutingMLP(_NNModule):
    def __init__(self, in_dim: int = FEATURE_DIM, hidden: int = 32, out_dim: int = NUM_ACTIONS):
        super().__init__()
        self.policy_identity: dict[str, str] = {}
        self.net = nn.Sequential(
            nn.Linear(in_dim, hidden),
            nn.ReLU(),
            nn.Linear(hidden, out_dim),
        )

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        return self.net(x)


_policy: RoutingMLP | None = None
_policy_device: str = "cpu"
_learned_policies: OrderedDict[tuple[str, str, str], RoutingMLP] = OrderedDict()


def _manifest_path() -> Path:
    return resolve_policy_file("manifest.json")


def load_active_policy() -> RoutingMLP | None:
    global _policy, _policy_device
    if torch is None or nn is None:
        return None
    manifest_file = _manifest_path()
    if not manifest_file.is_file():
        return None
    try:
        manifest = json.loads(manifest_file.read_text(encoding="utf-8"))
        if (
            not isinstance(manifest, dict)
            or not isinstance(manifest.get("policies"), list)
            or any(not isinstance(entry, dict) for entry in manifest["policies"])
        ):
            raise ValueError("routing policy manifest is invalid")
    except RECOVERABLE_ERRORS as e:
        logger.warning("routing manifest read failed: %s", e)
        return None
    ver = str(manifest.get("active_version") or "0").strip()
    import os

    override = (os.environ.get("XCAGI_ROUTING_POLICY_VERSION") or "").strip()
    if override:
        ver = override
    weights = None
    expected_digest = None
    for p in manifest.get("policies") or []:
        if str(p.get("version")) == ver:
            if p.get("status") == "candidate" or p.get("acceptance") != "PASS":
                logger.warning("routing policy has not passed independent release review")
                return None
            expected_digest = p.get("sha256")
            if (
                not isinstance(expected_digest, str)
                or len(expected_digest) != 64
                or any(char not in "0123456789abcdef" for char in expected_digest)
            ):
                logger.warning("routing policy release lacks a complete artifact digest")
                return None
            rel = p.get("path") or f"policy_v{ver}.pt"
            weights = resolve_policy_file(rel)
            break
    if weights is None or not weights.is_file():
        logger.debug("routing policy weights not found for version=%s", ver)
        return None
    try:
        observed_digest = hashlib.sha256(weights.read_bytes()).hexdigest()
        if observed_digest != expected_digest:
            logger.warning("routing policy artifact no longer matches its accepted manifest")
            return None
        identity = {"policy_version": str(ver), "weights_sha256": observed_digest}
        # Recheck the current release and bytes on every inference, while retaining
        # the already loaded model only when its verified identity is unchanged.
        if _policy is not None and getattr(_policy, "policy_identity", {}) == identity:
            return _policy
        model = RoutingMLP()
        state = torch.load(weights, map_location="cpu", weights_only=True)
        model.load_state_dict(state)
        model.eval()
        _policy = model
        _policy_device = "cuda" if torch.cuda.is_available() else "cpu"
        _policy.to(_policy_device)
        model.policy_identity = identity
        logger.info("loaded routing policy v%s from %s", ver, weights)
        return _policy
    except RECOVERABLE_ERRORS as e:
        logger.warning("failed to load routing policy: %s", e)
        return None


def load_learned_policy(scope: str, candidate: dict[str, Any]) -> RoutingMLP | None:
    """Load exact SQL candidate bytes for evaluation; this does not activate them."""
    if torch is None or nn is None:
        return None
    version, expected = str(candidate.get("version") or ""), str(candidate.get("sha256") or "")
    if candidate.get("scope") != scope or any(
        len(value) != 64 or any(c not in "0123456789abcdef" for c in value)
        for value in (scope, version, expected)
    ):
        raise ValueError("learned policy identity is invalid")
    from app.neuro_bus.routing.policy_paths import writable_policies_dir

    path = writable_policies_dir() / "learned" / scope / f"{expected}.pt"
    if hashlib.sha256(path.read_bytes()).hexdigest() != expected:
        raise ValueError("learned policy bytes do not match evaluation evidence")
    key = (scope, version, expected)
    if key in _learned_policies:
        _learned_policies.move_to_end(key)
        return _learned_policies[key]
    model = RoutingMLP()
    model.load_state_dict(torch.load(path, map_location="cpu", weights_only=True))
    model.train(False)
    model.policy_identity = {"policy_version": version, "weights_sha256": expected}
    _learned_policies[key] = model
    while len(_learned_policies) > 32:
        _learned_policies.popitem(last=False)
    return model


def get_policy(
    *, scope: str | None = None, release: dict[str, Any] | None = None
) -> RoutingMLP | None:
    global _policy
    if scope:
        from app.infrastructure.neuro_learning import get_learning_store

        active = (get_learning_store().state(scope) if release is None else release).get(
            "active_policy"
        )
        if active:
            # Neither evaluation nor a caller-supplied active pointer is a release
            # grant. No existing NN publication authority binds these SQL candidates.
            logger.warning("learned routing policy release authorization is unavailable")
            return None
    _policy = load_active_policy()
    return _policy


def predict_action_index(features: list[float], mask: list[bool] | None = None) -> int:
    pol = get_policy()
    if pol is None or torch is None:
        return -1
    x = torch.tensor([features], dtype=torch.float32, device=_policy_device)
    with torch.no_grad():
        logits = pol(x)[0]
        if mask is not None and len(mask) == NUM_ACTIONS:
            for i, m in enumerate(mask):
                if not m:
                    logits = logits.clone()
                    logits[i] = float("-inf")
        return int(torch.argmax(logits).item())


def predict_with_confidence(
    features: list[float], mask: list[bool] | None = None, *, scope: str | None = None
) -> tuple[int, float]:
    """返回 (action_index, confidence)。

    confidence 来自 softmax(logits) 中选中动作的概率：
    - 无策略加载时返回 (-1, 0.0)
    - 全 mask 屏蔽时返回 (-1, 0.0)
    """
    index, confidence, _ = predict_with_receipt(features, mask, scope=scope)
    return index, confidence


def predict_with_receipt(
    features: list[float],
    mask: list[bool] | None = None,
    *,
    scope: str | None = None,
    release: dict[str, Any] | None = None,
) -> tuple[int, float, dict[str, Any]]:
    """Bind the actual loaded model and deterministic behavior to its decision."""
    pol = get_policy(scope=scope, release=release)
    if pol is None or torch is None:
        return -1, 0.0, {}
    device = next(pol.parameters()).device
    x = torch.tensor([features], dtype=torch.float32, device=device)
    with torch.no_grad():
        logits = pol(x)[0]
        if mask is not None and len(mask) == NUM_ACTIONS:
            logits = logits.clone()
            for i, m in enumerate(mask):
                if not m:
                    logits[i] = float("-inf")
        if bool(torch.isinf(logits).all().item()):
            return -1, 0.0, {}
        probs = torch.softmax(logits, dim=0)
        idx = int(torch.argmax(probs).item())
        confidence = float(probs[idx].item())
        identity = dict(pol.policy_identity)
        return (
            idx,
            confidence,
            {
                **identity,
                "behavior_probabilities": [float(action == idx) for action in range(NUM_ACTIONS)],
            },
        )


def save_policy_state_dict(path: Path, model: RoutingMLP) -> None:
    if torch is None:
        raise RuntimeError("torch not installed")
    path.parent.mkdir(parents=True, exist_ok=True)
    torch.save(model.state_dict(), path)

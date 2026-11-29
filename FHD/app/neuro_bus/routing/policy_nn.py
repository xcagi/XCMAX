"""Small MLP routing policy (PyTorch)."""

from __future__ import annotations

import hashlib
import json
import logging
from pathlib import Path
from typing import TYPE_CHECKING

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
        self.net = nn.Sequential(
            nn.Linear(in_dim, hidden),
            nn.ReLU(),
            nn.Linear(hidden, out_dim),
        )

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        return self.net(x)


_policy: RoutingMLP | None = None
_policy_device: str = "cpu"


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
    except RECOVERABLE_ERRORS as e:
        logger.warning("routing manifest read failed: %s", e)
        return None
    ver = (manifest.get("active_version") or "0").strip()
    import os

    override = (os.environ.get("XCAGI_ROUTING_POLICY_VERSION") or "").strip()
    if override:
        ver = override
    weights = None
    expected_digest = None
    for p in manifest.get("policies") or []:
        if str(p.get("version")) == ver:
            if p.get("status") == "candidate" or (
                p.get("acceptance") is not None and p.get("acceptance") != "PASS"
            ):
                logger.warning("routing candidate has not passed independent release review")
                return None
            rel = p.get("path") or f"policy_v{ver}.pt"
            weights = resolve_policy_file(rel)
            expected_digest = p.get("sha256")
            break
    if weights is None or not weights.is_file():
        logger.debug("routing policy weights not found for version=%s", ver)
        return None
    model = RoutingMLP()
    try:
        if expected_digest and hashlib.sha256(weights.read_bytes()).hexdigest() != expected_digest:
            logger.warning("routing policy artifact no longer matches its accepted manifest")
            return None
        state = torch.load(weights, map_location="cpu")
        model.load_state_dict(state)
        model.eval()
        _policy = model
        _policy_device = "cuda" if torch.cuda.is_available() else "cpu"
        _policy.to(_policy_device)
        logger.info("loaded routing policy v%s from %s", ver, weights)
        return _policy
    except RECOVERABLE_ERRORS as e:
        logger.warning("failed to load routing policy: %s", e)
        return None


def get_policy() -> RoutingMLP | None:
    global _policy
    if _policy is None:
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
    features: list[float], mask: list[bool] | None = None
) -> tuple[int, float]:
    """返回 (action_index, confidence)。

    confidence 来自 softmax(logits) 中选中动作的概率：
    - 无策略加载时返回 (-1, 0.0)
    - 全 mask 屏蔽时返回 (-1, 0.0)
    """
    pol = get_policy()
    if pol is None or torch is None:
        return -1, 0.0
    x = torch.tensor([features], dtype=torch.float32, device=_policy_device)
    with torch.no_grad():
        logits = pol(x)[0]
        if mask is not None and len(mask) == NUM_ACTIONS:
            logits = logits.clone()
            for i, m in enumerate(mask):
                if not m:
                    logits[i] = float("-inf")
        if bool(torch.isinf(logits).all().item()):
            return -1, 0.0
        probs = torch.softmax(logits, dim=0)
        idx = int(torch.argmax(probs).item())
        confidence = float(probs[idx].item())
        return idx, confidence


def save_policy_state_dict(path: Path, model: RoutingMLP) -> None:
    if torch is None:
        raise RuntimeError("torch not installed")
    path.parent.mkdir(parents=True, exist_ok=True)
    torch.save(model.state_dict(), path)

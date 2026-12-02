"""Small MLP routing policy (PyTorch)."""

from __future__ import annotations

import hashlib
import io
import json
import logging
import pickle
from collections import OrderedDict
from pathlib import Path
from typing import TYPE_CHECKING, Any

from app.infrastructure.neuro_learning import ROUTING_ACTIONS, valid_features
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


def policy_model_spec(purpose: str = "routing", *, hidden: object = 32) -> dict[str, Any]:
    if type(hidden) is not int or hidden <= 0:
        raise ValueError("policy hidden dimension must be a positive integer")
    actions: tuple[str, ...]
    if purpose == "routing":
        actions, schema, output = ROUTING_ACTIONS, "xcagi.routing-features.v1", "action_logits"
    elif purpose == "replanning":
        from app.domain.task_lifecycle.replanning import FEATURE_SCHEMA, STRATEGIES

        actions, schema, output = STRATEGIES, FEATURE_SCHEMA, "observed_outcome_logits"
    else:
        raise ValueError("unsupported learning purpose")
    return {
        "purpose": purpose,
        "feature_schema": schema,
        "feature_dim": FEATURE_DIM,
        "hidden_dim": hidden,
        "action_space": list(actions),
        "output": output,
    }


# Import-safe base: fall back to ``object`` when torch is absent so the module
# can be imported (and the rest of the API degrade to no-op) without PyTorch.
if TYPE_CHECKING:
    from torch.nn import Module as _NNModule
else:
    _NNModule = nn.Module if nn is not None else object


class RoutingMLP(_NNModule):
    def __init__(
        self,
        in_dim: int = FEATURE_DIM,
        hidden: int = 32,
        out_dim: int | None = None,
        *,
        purpose: str = "routing",
    ):
        super().__init__()
        self.policy_identity: dict[str, str] = {}
        self.model_spec = policy_model_spec(purpose, hidden=hidden)
        expected_out = len(self.model_spec["action_space"])
        if in_dim != FEATURE_DIM or (out_dim is not None and out_dim != expected_out):
            raise ValueError("policy dimensions do not match its purpose and action space")
        self.net = nn.Sequential(
            nn.Linear(in_dim, hidden),
            nn.ReLU(),
            nn.Linear(hidden, expected_out),
        )

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        return self.net(x)


_policy: RoutingMLP | None = None
_policy_device: str = "cpu"
_learned_policies: OrderedDict[tuple[str, str, str, str], RoutingMLP] = OrderedDict()
_WITHDRAWN_STATES = ("rejected", "revoked", "withdrawn", "rolled_back", "invalidated", "stale")


def _manifest_path() -> Path:
    path: Path = resolve_policy_file("manifest.json")
    return path


def policy_is_finite(model: Any) -> bool:
    """Reject unusable parameters before training, caching, or publishing bytes."""
    state = model.state_dict()
    return bool(state) and all(bool(torch.isfinite(value).all().item()) for value in state.values())


def _withdrawn(metadata: dict[str, Any]) -> bool:
    return metadata.get("lineage_status") == "INVALID" or any(
        metadata.get(key) in _WITHDRAWN_STATES for key in ("status", "stage")
    )


def _valid_lineage(scope: str, candidate: dict[str, Any]) -> bool:
    training = candidate.get("source_manifest")
    evaluation = candidate.get("evaluation_source_manifest")
    if training is None and evaluation is None:
        return True  # Frozen baseline artifacts have no training observations.
    if any(value is not None and not isinstance(value, list) for value in (training, evaluation)):
        return False
    manifest = [*(training or []), *(evaluation or [])]
    if not manifest or any(
        not isinstance(row, dict) or not isinstance(row.get("event_id"), str) for row in manifest
    ):
        return False
    from app.infrastructure.neuro_learning import get_learning_store

    event_ids = {row["event_id"] for row in manifest}
    training_samples = candidate.get("training_sample_ids")
    if len(event_ids) != len(manifest) or (
        training_samples is not None
        and (
            not isinstance(training_samples, list)
            or any(not isinstance(value, str) for value in training_samples)
            or {row["event_id"] for row in training or []} != set(training_samples)
        )
    ):
        return False
    store = get_learning_store()
    refreshed = store.refresh_samples(scope, manifest)
    if {row.get("event_id") for row in refreshed} != event_ids:
        return False
    purpose = candidate.get("purpose", "routing")
    for row in refreshed:
        if (
            row.get("source_validation", {}).get("status") != "VALID"
            or row.get("purpose", "routing") != purpose
        ):
            return False
        extra = row.get("extra")
        if (
            purpose == "routing"
            and isinstance(extra, dict)
            and extra.get("source") == ("agent_run_sql_readback")
        ):
            from app.application.neuro_learning import revalidate_learning_sample

            if not revalidate_learning_sample(row, store=store):
                return False
    if purpose == "replanning":
        current = replanning_source_rows(store, scope, manifest)
        return set(current) == event_ids and replanning_lineage_current(manifest, current)
    current = {row["event_id"]: row for row in refreshed}
    return all(
        ref.get("sample_sha256") is None
        or ref["sample_sha256"] == learning_sample_sha256(current[ref["event_id"]])
        for ref in manifest
    )


def learning_sample_sha256(row: dict[str, Any]) -> str:
    """Bind an artifact to the exact observation, excluding transient readback metadata."""
    from app.infrastructure.neuro_learning import digest

    return digest(
        {key: value for key, value in row.items() if key not in {"sequence", "source_validation"}}
    )


def replanning_local_label(row: dict[str, Any]) -> dict[str, Any] | None:
    """Check the training shape after authoritative SQL/domain revalidation."""
    from app.domain.task_lifecycle.replanning import FEATURE_SCHEMA, STRATEGIES

    extra = row.get("extra")
    if not isinstance(extra, dict):
        return None
    experience = extra.get("replanning_experience")
    if not isinstance(experience, dict):
        return None
    local = experience.get("local_outcome")
    if (
        not isinstance(local, dict)
        or row.get("purpose") != "replanning"
        or row.get("replanning_experience_eligible") is not True
        or row.get("source_validation", {}).get("status") != "VALID"
        or experience.get("training_eligible") is not True
        or local.get("status") != "verified"
        or local.get("independent") is not True
        or type(row.get("success")) is not bool
        or local.get("success") is not row["success"]
        or row.get("reward") is not None
        or experience.get("behavior_probability") is not None
        or extra.get("feature_schema") != FEATURE_SCHEMA
        or row.get("action") not in STRATEGIES
        or local.get("action") != row["action"]
        or local.get("decision_id") != extra.get("decision_event_id")
        or not valid_features(row.get("features"))
        or any(
            not isinstance(extra.get(key), str) or not extra[key]
            for key in ("root_run_id", "task_id")
        )
        or any(
            not isinstance(local.get(key), str)
            or len(local[key]) != 64
            or any(char not in "0123456789abcdef" for char in local[key])
            for key in ("decision_id", "evidence_sha256", "contract_sha256")
        )
        or not isinstance(local.get("goal_ids"), list)
        or not local["goal_ids"]
        or any(not isinstance(value, str) or not value for value in local["goal_ids"])
        or len(set(local["goal_ids"])) != len(local["goal_ids"])
    ):
        return None
    return local


def observed_replanning_metrics(model: Any, rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Score only executed actions; absent propensities do not identify policy value."""
    from app.domain.task_lifecycle.replanning import STRATEGIES

    spec = getattr(model, "model_spec", None)
    if (
        torch is None
        or nn is None
        or not rows
        or not isinstance(spec, dict)
        or type(spec.get("hidden_dim")) is not int
        or spec["hidden_dim"] <= 0
        or spec != policy_model_spec("replanning", hidden=spec["hidden_dim"])
        or any(replanning_local_label(row) is None for row in rows)
    ):
        return {"available": False, "reason": "verified_local_labels_or_critic_unavailable"}
    device = next(model.parameters()).device
    features = torch.tensor([r["features"] for r in rows], dtype=torch.float32, device=device)
    if not bool(torch.isfinite(features).all().item()):
        return {"available": False, "reason": "nonfinite_evaluation_features"}
    with torch.no_grad():
        logits = model(features)
        if tuple(logits.shape) != (len(rows), len(STRATEGIES)) or not bool(
            torch.isfinite(logits).all().item()
        ):
            return {"available": False, "reason": "invalid_critic_predictions"}
        indices = torch.tensor(
            [STRATEGIES.index(r["action"]) for r in rows], dtype=torch.long, device=device
        )
        selected = logits.gather(1, indices[:, None]).squeeze(1)
        targets = torch.tensor([r["success"] for r in rows], dtype=torch.float32, device=device)
        losses = nn.functional.binary_cross_entropy_with_logits(selected, targets, reduction="none")
        errors = (selected.sigmoid() - targets).square()
        if not bool(torch.isfinite(losses).all().item()):
            return {"available": False, "reason": "nonfinite_evaluation_loss"}
        bce, brier = losses.tolist(), errors.tolist()
    coverage = {}
    for action in STRATEGIES:
        positions = [index for index, row in enumerate(rows) if row["action"] == action]
        coverage[action] = {
            "count": len(positions),
            "root_count": len({rows[index]["extra"]["root_run_id"] for index in positions}),
            "positive": sum(rows[index]["success"] for index in positions),
            "negative": sum(not rows[index]["success"] for index in positions),
            "bce": sum(bce[index] for index in positions) / len(positions) if positions else None,
            "brier": sum(brier[index] for index in positions) / len(positions)
            if positions
            else None,
        }
    return {
        "available": True,
        "count": len(rows),
        "root_count": len({row["extra"]["root_run_id"] for row in rows}),
        "goal_count": len(
            {
                (row["extra"]["root_run_id"], goal_id)
                for row in rows
                for goal_id in row["extra"]["replanning_experience"]["local_outcome"]["goal_ids"]
            }
        ),
        "bce": sum(bce) / len(rows),
        "brier": sum(brier) / len(rows),
        "action_coverage": coverage,
        "unobserved_actions": [
            action for action, values in coverage.items() if not values["count"]
        ],
        "interpretation": "observed_action_prediction_not_causal_or_policy_value_evidence",
    }


def replanning_source_rows(store, scope: str, references: list[dict[str, Any]]) -> dict[str, Any]:
    from app.application.neuro_learning import verify_replanning_sources

    ids = sorted({ref["event_id"] for ref in references})
    return (
        {
            row["event_id"]: row
            for row in verify_replanning_sources(scope=scope, event_ids=ids, store=store)
        }
        if ids
        else {}
    )


def replanning_lineage_current(references: list[dict[str, Any]], current: dict[str, Any]) -> bool:
    return (
        bool(references)
        and len({ref["event_id"] for ref in references}) == len(references)
        and all(
            ref["event_id"] in current
            and replanning_local_label(current[ref["event_id"]]) is not None
            and ref.get("sample_sha256") == learning_sample_sha256(current[ref["event_id"]])
            for ref in references
        )
    )


def evaluate_replanning_candidate(
    scope: str, candidate: dict[str, Any], rows: list[dict[str, Any]]
) -> dict[str, Any]:
    model = load_learned_policy(scope, candidate, purpose="replanning")
    frozen = candidate["experiment"]["baseline_artifact"]
    baseline = load_learned_policy(scope, frozen, purpose="replanning")
    observed = observed_replanning_metrics(model, rows)
    reference = observed_replanning_metrics(baseline, rows)
    measured = observed.get("available") is True and reference.get("available") is True
    return {
        "method": "executed_action_bce_brier",
        "count": len(rows),
        "task_ids": sorted({row["extra"]["root_run_id"] for row in rows}),
        "candidate": observed,
        "baseline": reference,
        "measured": measured,
        "bce_improvement": reference["bce"] - observed["bce"] if measured else None,
        "brier_improvement": reference["brier"] - observed["brier"] if measured else None,
        "policy_value_estimate": None,
        "policy_value_reason": "native_behavior_probability_unavailable",
        "release_authorized": False,
        "baseline_sha256": frozen["sha256"],
        "source_manifest": candidate["evaluation_source_manifest"],
    }


def _artifact_spec(metadata: dict[str, Any], purpose: str) -> dict[str, Any]:
    spec = metadata.get("model_spec")
    if spec is None and purpose == "routing" and metadata.get("purpose", "routing") == purpose:
        return policy_model_spec()  # Explicit compatibility for the original 3-action artifacts.
    if not isinstance(spec, dict) or metadata.get("purpose", spec.get("purpose")) != purpose:
        raise ValueError("policy artifact purpose does not match its consumer")
    expected = policy_model_spec(purpose, hidden=spec.get("hidden_dim"))
    if spec != expected:
        raise ValueError("policy artifact feature or action schema does not match its consumer")
    return expected


def _load_model(payload: bytes, spec: dict[str, Any]) -> RoutingMLP:
    model = RoutingMLP(hidden=spec["hidden_dim"], purpose=spec["purpose"])
    # These failures describe an unreadable/incompatible artifact at the load
    # boundary. Runtime errors from inference or training are not swallowed.
    try:
        model.load_state_dict(
            torch.load(io.BytesIO(payload), map_location="cpu", weights_only=True)
        )
    except (EOFError, pickle.UnpicklingError, RuntimeError) as exc:
        raise ValueError("routing policy artifact cannot be loaded") from exc
    if not policy_is_finite(model):
        raise ValueError("routing policy artifact contains non-finite parameters")
    model.train(False)
    return model


def load_active_policy(
    *, policy_version: str | None = None, purpose: str = "routing", scope: str | None = None
) -> RoutingMLP | None:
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
    ver: str | None
    if purpose == "routing":
        ver = str(manifest.get("active_version") or "0").strip()
        import os

        override = (os.environ.get("XCAGI_ROUTING_POLICY_VERSION") or "").strip()
        if override:
            ver = override
    else:
        active_versions = manifest.get("active_versions")
        ver = active_versions.get(purpose) if isinstance(active_versions, dict) else None
        if policy_version is None and not isinstance(ver, str):
            return None
    if policy_version is not None:
        if not isinstance(policy_version, str) or not policy_version.strip():
            return None
        ver = policy_version
    entries = [entry for entry in manifest["policies"] if str(entry.get("version")) == ver]
    if len(entries) != 1:
        logger.warning("routing policy release is missing or ambiguous")
        return None
    entry = entries[0]
    if (
        _withdrawn(entry)
        or (entry.get("scope") is not None and entry["scope"] != scope)
        or entry.get("status") not in (None, "", "active", "approved", "released")
        or entry.get("stage") not in (None, "", "active", "canary", "full", "released")
        or entry.get("acceptance") != "PASS"
    ):
        logger.warning("routing policy has not passed current independent release review")
        return None
    expected_digest = entry.get("sha256")
    if (
        not isinstance(expected_digest, str)
        or len(expected_digest) != 64
        or any(char not in "0123456789abcdef" for char in expected_digest)
    ):
        logger.warning("routing policy release lacks a complete artifact digest")
        return None
    weights = resolve_policy_file(entry.get("path") or f"policy_v{ver}.pt")
    if not weights.is_file():
        logger.debug("routing policy weights not found for version=%s", ver)
        return None
    try:
        spec = _artifact_spec(entry, purpose)
        if any(
            entry.get(key) is not None for key in ("source_manifest", "evaluation_source_manifest")
        ) and (not scope or not _valid_lineage(scope, entry)):
            logger.warning("routing policy release lineage is no longer valid")
            return None
        payload = weights.read_bytes()
        observed_digest = hashlib.sha256(payload).hexdigest()
        if observed_digest != expected_digest:
            logger.warning("routing policy artifact no longer matches its accepted manifest")
            return None
        identity = {"policy_version": str(ver), "weights_sha256": observed_digest}
        # Recheck the current release and bytes on every inference, while retaining
        # the already loaded model only when its verified identity is unchanged.
        if (
            _policy is not None
            and getattr(_policy, "policy_identity", {}) == identity
            and getattr(_policy, "model_spec", None) == spec
            and policy_is_finite(_policy)
        ):
            return _policy
        model = _load_model(payload, spec)
        _policy = model
        _policy_device = "cuda" if torch.cuda.is_available() else "cpu"
        _policy.to(_policy_device)
        model.policy_identity = identity
        logger.info("loaded routing policy v%s from %s", ver, weights)
        return _policy
    except RECOVERABLE_ERRORS as e:
        logger.warning("failed to load routing policy: %s", e)
        return None


def load_learned_policy(
    scope: str, candidate: dict[str, Any], *, purpose: str = "routing"
) -> RoutingMLP | None:
    """Load exact SQL candidate bytes for evaluation; this does not activate them."""
    if torch is None or nn is None:
        return None
    version, expected = str(candidate.get("version") or ""), str(candidate.get("sha256") or "")
    if candidate.get("scope") != scope or any(
        len(value) != 64 or any(c not in "0123456789abcdef" for c in value)
        for value in (scope, version, expected)
    ):
        raise ValueError("learned policy identity is invalid")
    if (
        _withdrawn(candidate)
        or candidate.get("stage") not in (None, "", "shadow", "canary", "full", "active")
        or candidate.get("status") not in (None, "", "candidate", "active", "approved", "released")
        or not _valid_lineage(scope, candidate)
    ):
        logger.warning("withdrawn routing candidate cannot be loaded")
        return None
    spec = _artifact_spec(candidate, purpose)
    from app.neuro_bus.routing.policy_paths import writable_policies_dir

    path = writable_policies_dir() / "learned" / scope / f"{expected}.pt"
    payload = path.read_bytes()
    if hashlib.sha256(payload).hexdigest() != expected:
        raise ValueError("learned policy bytes do not match evaluation evidence")
    key = (scope, version, expected, purpose)
    if (
        key in _learned_policies
        and _learned_policies[key].model_spec == spec
        and policy_is_finite(_learned_policies[key])
    ):
        _learned_policies.move_to_end(key)
        return _learned_policies[key]
    model = _load_model(payload, spec)
    model.policy_identity = {"policy_version": version, "weights_sha256": expected}
    _learned_policies[key] = model
    while len(_learned_policies) > 32:
        _learned_policies.popitem(last=False)
    return model


def get_policy(
    *,
    scope: str | None = None,
    release: dict[str, Any] | None = None,
    policy_version: str | None = None,
    purpose: str = "routing",
) -> RoutingMLP | None:
    global _policy
    if scope and purpose == "routing":
        from app.infrastructure.neuro_learning import get_learning_store

        active = (get_learning_store().state(scope) if release is None else release).get(
            "active_policy"
        )
        if active:
            # Neither evaluation nor a caller-supplied active pointer is a release
            # grant. No existing NN publication authority binds these SQL candidates.
            logger.warning("learned routing policy release authorization is unavailable")
            return None
    _policy = (
        load_active_policy()
        if policy_version is None and purpose == "routing" and scope is None
        else load_active_policy(policy_version=policy_version, purpose=purpose, scope=scope)
    )
    return _policy


def predict_action_index(features: list[float], mask: list[bool] | None = None) -> int:
    index, _, _ = predict_with_receipt(features, mask)
    return index


def predict_replanning_outcomes(
    features: list[float], *, scope: str | None = None, policy_version: str | None = None
) -> dict[str, Any] | None:
    """Read approved critic scores; the original SDK still chooses the strategy.

    Sigmoid scores estimate observed local outcomes, not action propensities or
    causal advantages. Missing/revoked approval leaves this advice unavailable.
    """
    if not valid_features(features):
        return None
    model = get_policy(scope=scope, policy_version=policy_version, purpose="replanning")
    if model is None or torch is None or model.model_spec["purpose"] != "replanning":
        return None
    values = torch.tensor([features], dtype=torch.float32, device=next(model.parameters()).device)
    if not bool(torch.isfinite(values).all().item()):
        return None
    with torch.no_grad():
        logits = model(values)
        actions = model.model_spec["action_space"]
        if tuple(logits.shape) != (1, len(actions)) or not bool(
            torch.isfinite(logits).all().item()
        ):
            return None
        scores = logits.sigmoid()[0]
    return {
        **model.policy_identity,
        "purpose": "replanning",
        "feature_schema": model.model_spec["feature_schema"],
        "outcome_predictions": {
            action: float(scores[index].item()) for index, action in enumerate(actions)
        },
        "evidence_level": "MODEL_ASSERTION",
        "interpretation": "observed_local_outcome_association_not_causal_or_optimality_evidence",
        "behavior_probability": None,
    }


def predict_with_confidence(
    features: list[float],
    mask: list[bool] | None = None,
    *,
    scope: str | None = None,
    policy_version: str | None = None,
) -> tuple[int, float]:
    """返回 (action_index, confidence)。

    confidence 来自 softmax(logits) 中选中动作的概率：
    - 无策略加载时返回 (-1, 0.0)
    - 全 mask 屏蔽时返回 (-1, 0.0)
    """
    index, confidence, _ = predict_with_receipt(
        features, mask, scope=scope, policy_version=policy_version
    )
    return index, confidence


def predict_with_receipt(
    features: list[float],
    mask: list[bool] | None = None,
    *,
    scope: str | None = None,
    release: dict[str, Any] | None = None,
    policy_version: str | None = None,
) -> tuple[int, float, dict[str, Any]]:
    """Bind the actual loaded model and deterministic behavior to its decision."""
    if not valid_features(features) or (
        mask is not None
        and (
            not isinstance(mask, list)
            or len(mask) != NUM_ACTIONS
            or any(type(value) is not bool for value in mask)
            or not any(mask)
        )
    ):
        return -1, 0.0, {}
    pol = get_policy(scope=scope, release=release, policy_version=policy_version)
    if pol is None or torch is None or pol.model_spec["purpose"] != "routing":
        return -1, 0.0, {}
    device = next(pol.parameters()).device
    x = torch.tensor([features], dtype=torch.float32, device=device)
    if not bool(torch.isfinite(x).all().item()):
        return -1, 0.0, {}
    with torch.no_grad():
        batch = pol(x)
        if tuple(batch.shape) != (1, NUM_ACTIONS) or not bool(torch.isfinite(batch).all().item()):
            return -1, 0.0, {}
        logits = batch[0]
        if mask is not None:
            logits = logits.clone()
            for i, m in enumerate(mask):
                if not m:
                    logits[i] = float("-inf")
        probs = torch.softmax(logits, dim=0)
        idx = int(torch.argmax(probs).item())
        confidence = float(probs[idx].item())
        identity = dict(pol.policy_identity)
        return (
            idx,
            confidence,
            {
                **identity,
                "purpose": "routing",
                "feature_schema": pol.model_spec["feature_schema"],
                "action_mask": mask if mask is not None else [True] * NUM_ACTIONS,
                "behavior_probabilities": [float(action == idx) for action in range(NUM_ACTIONS)],
            },
        )


def save_policy_state_dict(path: Path, model: RoutingMLP) -> None:
    if torch is None:
        raise RuntimeError("torch not installed")
    if not policy_is_finite(model):
        raise ValueError("non-finite routing policy cannot be saved")
    path.parent.mkdir(parents=True, exist_ok=True)
    # A file-like stream uses a stable ZIP archive root. Passing a random
    # temporary filename makes identical retry artifacts have different hashes.
    with path.open("wb") as stream:
        torch.save(model.state_dict(), stream)

"""Detached routing-policy SGD; automatic release requires independent evidence."""

from __future__ import annotations

import copy
import hashlib
import logging
import math
import os
import random
import tempfile
from collections import deque
from pathlib import Path
from typing import Any

from app.infrastructure.neuro_learning import digest, valid_features
from app.neuro_bus.routing.policy_nn import (
    FEATURE_DIM,
    get_policy,
    policy_is_finite,
    policy_model_spec,
    save_policy_state_dict,
)
from app.neuro_bus.routing.policy_paths import writable_policies_dir
from app.neuro_bus.routing.recovery_evaluation import evaluate_recovery_strategy
from app.utils.operational_errors import RECOVERABLE_ERRORS

logger = logging.getLogger(__name__)

try:
    import torch
    import torch.nn as nn
except ImportError:  # pragma: no cover
    torch = None
    nn = None


def _save_candidate(policy: Any, scope: str) -> str:
    """Publish immutable content-addressed bytes, isolated from expired workers."""
    directory = writable_policies_dir() / "learned" / scope
    directory.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=directory, suffix=".pending", delete=False) as stream:
        temporary = Path(stream.name)
    try:
        save_policy_state_dict(temporary, policy)
        with temporary.open("rb") as stream:
            os.fsync(stream.fileno())
        artifact_sha = OnlineLearner._compute_sha256(temporary)
        destination = directory / f"{artifact_sha}.pt"
        try:
            os.link(temporary, destination)
        except FileExistsError:
            if OnlineLearner._compute_sha256(destination) != artifact_sha:
                raise ValueError("immutable policy artifact hash conflict") from None
        if hasattr(os, "O_DIRECTORY"):
            descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
        return artifact_sha
    finally:
        temporary.unlink(missing_ok=True)


class OnlineLearner:
    """Contextual Bandit 在线微调器。

    使用已记录行为概率修正 SGD；现役选择是确定性行为，不自动探索。
    滑动窗口收集 (features, action, reward) 样本，达到阈值后触发增量更新。

    reward = (0.9 + sla_hit * 0.1) if success else 0.0
    """

    def __init__(
        self,
        window_size: int = 10000,
        epsilon: float = 0.1,
        lr: float = 0.001,
        update_threshold: int = 10000,
        *,
        purpose: str = "routing",
        action_space: tuple[str, ...] | None = None,
    ) -> None:
        if window_size <= 0 or update_threshold <= 0:
            raise ValueError("learning window and update threshold are inconsistent")
        if not math.isfinite(lr) or lr <= 0 or not math.isfinite(epsilon) or not 0 <= epsilon <= 1:
            raise ValueError("learning parameters must be finite and within bounds")
        self.window_size = window_size
        self.epsilon = epsilon
        self.lr = lr
        self.update_threshold = update_threshold
        self.purpose = purpose
        self.model_spec = policy_model_spec(purpose)
        self.action_space = tuple(self.model_spec["action_space"])
        if action_space is not None and action_space != self.action_space:
            raise ValueError("learning action space does not match its purpose")
        # 滑动窗口：每条样本 = (features, action, reward, sla_hit, success)
        self._window: deque[
            tuple[list[float], int, float, bool, bool, float | None, dict[str, Any] | None]
        ] = deque(maxlen=window_size)
        self._explore_count = 0
        self._total_count = 0
        self.last_candidate: dict[str, Any] | None = None
        self.last_error: str = ""

    # Recovery advice uses the same pure scorer without importing this optional
    # Torch learner or changing its active routing policy on the execution path.
    evaluate_recovery_strategy = staticmethod(evaluate_recovery_strategy)

    def should_explore(self) -> bool:
        """Legacy sampling helper; no production router calls this exploration API."""
        decision = random.random() < self.epsilon
        self._total_count += 1
        if decision:
            self._explore_count += 1
        return decision

    def record_decision(
        self,
        features: list[float],
        action: int,
        reward: float | None = None,
        sla_hit: bool | None = None,
        success: bool | None = None,
        propensity: float | None = None,
        *,
        local_outcome: dict[str, Any] | None = None,
    ) -> None:
        """记录一条决策样本到滑动窗口。

        reward 需要已核验的业务结果；失败不能因 SLA 命中获得正奖励。
        """
        if (
            not valid_features(features)
            or type(action) is not int
            or action not in range(len(self.action_space))
        ):
            raise ValueError("learning sample requires 16 finite features and a valid action")
        if (self.purpose == "routing" or propensity is not None) and (
            isinstance(propensity, bool)
            or not isinstance(propensity, (int, float))
            or not math.isfinite(propensity)
            or not 0 < propensity <= 1
        ):
            raise ValueError("logged behavior probability must be positive")
        if type(success) is not bool:
            raise ValueError("learning outcome must be a verified boolean")
        if sla_hit is not None and type(sla_hit) is not bool:
            raise ValueError("learning SLA observation must be a boolean")
        sh = bool(sla_hit) if sla_hit is not None else False
        ss = bool(success)
        attribution = None
        if self.purpose == "replanning":
            # Native choices have no logged sampling probability. Only a verified
            # label for this executed local action can train an associational
            # outcome critic; a root-task result cannot supply that attribution.
            if (
                not isinstance(local_outcome, dict)
                or local_outcome.get("status") != "verified"
                or local_outcome.get("independent") is not True
                or local_outcome.get("success") is not success
                or local_outcome.get("action") != self.action_space[action]
                or any(
                    not isinstance(local_outcome.get(key), str)
                    or len(local_outcome[key]) != 64
                    or any(char not in "0123456789abcdef" for char in local_outcome[key])
                    for key in ("evidence_sha256", "decision_id")
                )
                or (reward is not None and (isinstance(reward, bool) or reward != float(ss)))
            ):
                raise ValueError(
                    "replanning training requires independent local action attribution"
                )
            attribution = {
                key: local_outcome[key]
                for key in (
                    "status",
                    "independent",
                    "success",
                    "action",
                    "evidence_sha256",
                    "decision_id",
                )
            }
            reward = float(ss)
        elif reward is None:
            reward = 0.9 + sh * 0.1 if ss else 0.0
        if (
            isinstance(reward, bool)
            or not isinstance(reward, (int, float))
            or not math.isfinite(reward)
            or not 0 <= reward <= 1
            or (not ss and reward != 0)
        ):
            raise ValueError("learning reward must be finite and between zero and one")
        self._window.append(
            (list(features), int(action), float(reward), sh, ss, propensity, attribution)
        )

    def should_update(self) -> bool:
        """窗口样本数 >= update_threshold 时触发更新。"""
        return len(self._window) >= self.update_threshold

    def update_policy(
        self, *, scope: str = "", version: str = "", base_policy: Any = None
    ) -> str | None:
        """Train a detached shadow candidate, never the live model or manifest.

        Independent holdout and fresh shadow evidence do not authorize release.
        Failed training retains the window; publication remains separately gated.
        """
        self.last_candidate = None
        self.last_error = ""
        if torch is None or nn is None:
            self.last_error = "torch_unavailable"
            return None
        if not self._window:
            self.last_error = "empty_window"
            return None
        active = (
            base_policy
            if base_policy is not None
            else get_policy(scope=scope or None, purpose=self.purpose)
        )
        if active is None:
            self.last_error = "baseline_policy_unavailable"
            return None
        if not scope or len(scope) != 64 or any(c not in "0123456789abcdef" for c in scope):
            self.last_error = "missing_policy_scope"
            return None
        samples = list(self._window)
        if version and (len(version) != 64 or any(c not in "0123456789abcdef" for c in version)):
            raise ValueError("candidate version must be a SHA-256 identity")
        try:
            policy = copy.deepcopy(active).cpu()
            spec = getattr(policy, "model_spec", None)
            if not isinstance(spec, dict) or spec != policy_model_spec(
                self.purpose, hidden=spec.get("hidden_dim")
            ):
                raise ValueError("baseline policy purpose or action schema does not match training")
            if not policy_is_finite(policy):
                raise ValueError("non-finite baseline parameters")
            baseline_identity = dict(getattr(active, "policy_identity", {}))
            baseline_sha = baseline_identity.get("weights_sha256")
            if not baseline_identity.get("policy_version") or (
                not isinstance(baseline_sha, str)
                or len(baseline_sha) != 64
                or any(c not in "0123456789abcdef" for c in baseline_sha)
            ):
                raise ValueError("baseline policy requires a bound artifact identity")
            # Archive the unchanged baseline before training. Later shadow ticks
            # must not compare against whatever policy happens to be live then.
            baseline_artifact = {
                "scope": scope,
                "version": digest(baseline_identity),
                "sha256": _save_candidate(policy, scope),
                "purpose": self.purpose,
                "model_spec": spec,
            }
            configuration: dict[str, Any] = {
                "lr": self.lr,
                "epsilon": self.epsilon,
                "window_size": self.window_size,
                "update_threshold": self.update_threshold,
                "feature_dim": FEATURE_DIM,
                "purpose": self.purpose,
                "model_spec": spec,
                "actions": list(self.action_space),
                "reward_rule": (
                    "independent_local_action_outcome_v1"
                    if self.purpose == "replanning"
                    else "independent_business_outcome_v1"
                ),
                "objective": (
                    "observed_action_bce_v1"
                    if self.purpose == "replanning"
                    else "clipped_ips_centered_reward_v1"
                ),
                "objective_interpretation": (
                    "associational_local_outcome_not_causal_or_optimality_evidence"
                    if self.purpose == "replanning"
                    else "logged_action_surrogate_not_release_evidence"
                ),
                "inverse_propensity_clip": 10.0 if self.purpose == "routing" else None,
                "gradient_norm_clip": 1.0,
                "optimizer": "torch.optim.SGD",
                "optimizer_steps": 1,
                "torch_version": str(torch.__version__),
                "device": "cpu",
                "dtype": "float32",
            }
            experiment = {
                "protocol": "xcagi.routing-candidate.v1",
                "baseline_policy": baseline_identity,
                "baseline_artifact": baseline_artifact,
                "configuration": configuration,
                "configuration_sha256": digest(configuration),
                "dataset_sha256": digest(samples),
                "source_identity_sha256": version or digest(samples),
            }
            version = digest([scope, experiment])
            policy.train()
            features_tensor = torch.tensor([s[0] for s in samples], dtype=torch.float32)
            if not bool(torch.isfinite(features_tensor).all().item()):
                raise ValueError("features are not finite in training dtype")
            actions_tensor = torch.tensor([s[1] for s in samples], dtype=torch.long)
            logits = policy(features_tensor)
            if tuple(logits.shape) != (len(samples), len(self.action_space)) or not bool(
                torch.isfinite(logits).all().item()
            ):
                raise ValueError("non-finite or invalid training logits")
            clipped_count = 0
            minimum_propensity: float | None = None
            if self.purpose == "replanning":
                selected = logits.gather(1, actions_tensor[:, None]).squeeze(1)
                labels = torch.tensor([s[4] for s in samples], dtype=torch.float32)
                loss = nn.BCEWithLogitsLoss()(selected, labels)
            else:
                rewards_tensor = torch.tensor(
                    [2.0 * s[2] - 1.0 for s in samples], dtype=torch.float32
                )
                with torch.no_grad():
                    behavior = torch.tensor([s[5] for s in samples], dtype=torch.float64)
                    # Bound the inverse weight, retaining the actual logged μ in
                    # the batch. This biased surrogate never proves acceptance.
                    cap = configuration["inverse_propensity_clip"]
                    weights = (1.0 / behavior.clamp_min(1.0 / cap)).to(torch.float32)
                    clipped_count = int((behavior < 1.0 / cap).sum().item())
                    minimum_propensity = float(behavior.min().item())
                selected = logits.softmax(dim=1).gather(1, actions_tensor[:, None]).squeeze(1)
                # Direct centered reward is bounded; negative weighted CE is not.
                loss = -(weights * rewards_tensor * selected).mean()
            if not bool(torch.isfinite(loss).item()):
                raise ValueError("non-finite learning loss")
            optimizer = torch.optim.SGD(policy.parameters(), lr=self.lr)
            optimizer.zero_grad()
            loss.backward()
            parameters = list(policy.parameters())
            if any(
                parameter.grad is None or not bool(torch.isfinite(parameter.grad).all().item())
                for parameter in parameters
            ):
                raise ValueError("non-finite or missing learning gradients")
            gradient_norm = nn.utils.clip_grad_norm_(
                parameters, configuration["gradient_norm_clip"], error_if_nonfinite=False
            )
            if not bool(torch.isfinite(gradient_norm).item()):
                raise ValueError("non-finite learning gradient norm")
            optimizer.step()
            policy.train(False)
            if not policy_is_finite(policy):
                raise ValueError("non-finite updated parameters")
            with torch.no_grad():
                updated_logits = policy(features_tensor)
            if not bool(torch.isfinite(updated_logits).all().item()):
                raise ValueError("non-finite updated logits")
            artifact_sha = _save_candidate(policy, scope)
            self.last_candidate = {
                "version": version,
                "scope": scope,
                "sha256": artifact_sha,
                "purpose": self.purpose,
                "model_spec": spec,
                "stage": "shadow",
                "status": "candidate",
                "acceptance": "BLOCKED",
                "acceptance_reason": "independent_holdout_and_authorization_required",
                "training_count": len(samples),
                "loss": float(loss.item()),
                "numerical_health": {
                    "status": "PASS",
                    "gradient_norm": float(gradient_norm.item()),
                    "gradient_norm_clip": configuration["gradient_norm_clip"],
                    "clipped_propensity_count": clipped_count,
                    "minimum_logged_propensity": minimum_propensity,
                    "parameter_max_abs": max(
                        float(p.detach().abs().max().item()) for p in parameters
                    ),
                    "post_update_logits_max_abs": float(updated_logits.abs().max().item()),
                },
                "experiment": experiment,
            }
            return version
        except RECOVERABLE_ERRORS as exc:
            self.last_error = type(exc).__name__
            logger.warning("shadow candidate update failed: %s", exc)
            return None

    @staticmethod
    def _compute_sha256(path: Path) -> str:
        h = hashlib.sha256()
        with path.open("rb") as f:
            for chunk in iter(lambda: f.read(8192), b""):
                h.update(chunk)
        return h.hexdigest()

    def get_stats(self) -> dict[str, Any]:
        """返回窗口样本数、平均 reward、探索率等统计。"""
        samples = list(self._window)
        if samples:
            rewards = [s[2] for s in samples]
            avg_reward = sum(rewards) / len(rewards)
            sla_hits = sum(1 for s in samples if s[3])
            successes = sum(1 for s in samples if s[4])
        else:
            avg_reward = 0.0
            sla_hits = 0
            successes = 0

        explore_rate = self._explore_count / self._total_count if self._total_count > 0 else 0.0

        return {
            "purpose": self.purpose,
            "action_space": list(self.action_space),
            "feature_schema": self.model_spec["feature_schema"],
            "window_size": len(samples),
            "max_window_size": self.window_size,
            "avg_reward": avg_reward,
            "sla_hit_count": sla_hits,
            "success_count": successes,
            "epsilon": self.epsilon,
            "lr": self.lr,
            "update_threshold": self.update_threshold,
            "explore_count": self._explore_count,
            "total_count": self._total_count,
            "explore_rate": explore_rate,
            "should_update": self.should_update(),
        }

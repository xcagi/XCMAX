"""在线微调器 — Contextual Bandit with ε-greedy exploration."""

from __future__ import annotations

import copy
import hashlib
import json
import logging
import os
import random
import tempfile
import time
from collections import deque
from pathlib import Path
from typing import Any

from filelock import FileLock

from app.neuro_bus.routing.policy_nn import (
    get_policy,
    save_policy_state_dict,
)
from app.neuro_bus.routing.policy_paths import resolve_policy_file, writable_policies_dir
from app.neuro_bus.routing.recovery_evaluation import evaluate_recovery_strategy
from app.utils.operational_errors import RECOVERABLE_ERRORS

logger = logging.getLogger(__name__)

try:
    import torch
    import torch.nn as nn
except ImportError:  # pragma: no cover
    torch = None
    nn = None


def _manifest_path() -> Path:
    return resolve_policy_file("manifest.json")


def _policies_dir() -> Path:
    return writable_policies_dir()


def _read_manifest() -> dict:
    path = _manifest_path()
    manifest = (
        json.loads(path.read_text(encoding="utf-8"))
        if path.is_file()
        else {"active_version": "0", "policies": []}
    )
    if (
        not isinstance(manifest, dict)
        or not isinstance(manifest.get("policies"), list)
        or any(not isinstance(entry, dict) for entry in manifest["policies"])
    ):
        raise ValueError("routing policy manifest is invalid")
    return manifest


class OnlineLearner:
    """Contextual Bandit 在线微调器。

    使用 ε-greedy 探索 + 重要性采样修正的 SGD 更新路由策略。
    滑动窗口收集 (features, action, reward) 样本，达到阈值后触发增量更新。

    reward = sla_hit * 0.6 + success * 0.4
    """

    def __init__(
        self,
        window_size: int = 10000,
        epsilon: float = 0.1,
        lr: float = 0.001,
        update_threshold: int = 10000,
    ) -> None:
        self.window_size = window_size
        self.epsilon = epsilon
        self.lr = lr
        self.update_threshold = update_threshold
        # 滑动窗口：每条样本 = (features, action, reward, sla_hit, success)
        self._window: deque[tuple[list[float], int, float, bool, bool]] = deque(maxlen=window_size)
        self._explore_count = 0
        self._total_count = 0

    # Recovery advice uses the same pure scorer without importing this optional
    # Torch learner or changing its active routing policy on the execution path.
    evaluate_recovery_strategy = staticmethod(evaluate_recovery_strategy)

    def should_explore(self) -> bool:
        """ε-greedy: 以 epsilon 概率探索。"""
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
    ) -> None:
        """记录一条决策样本到滑动窗口。

        reward 优先使用传入值；未传时按 reward = sla_hit*0.6 + success*0.4 计算。
        """
        sh = bool(sla_hit) if sla_hit is not None else False
        ss = bool(success) if success is not None else False
        if reward is None:
            reward = sh * 0.6 + ss * 0.4
        self._window.append((list(features), int(action), float(reward), sh, ss))

    def should_update(self) -> bool:
        """窗口样本数 >= update_threshold 时触发更新。"""
        return len(self._window) >= self.update_threshold

    def update_policy(self, *, dataset_sha256: str | None = None) -> str | None:
        """Save one candidate per frozen cohort; resume after a cursor-write crash."""
        try:
            if dataset_sha256 is not None and (
                len(dataset_sha256) != 64
                or any(char not in "0123456789abcdef" for char in dataset_sha256)
            ):
                raise ValueError("invalid routing training dataset identity")
            directory = _policies_dir()
            directory.mkdir(parents=True, exist_ok=True)
            with FileLock(str(directory / ".online-training.lock"), timeout=0):
                if dataset_sha256:
                    for entry in _read_manifest()["policies"]:
                        if entry.get("training_dataset_sha256") != dataset_sha256:
                            continue
                        version = str(entry.get("version", ""))
                        if (
                            not version.isdigit()
                            or entry.get("path") != f"policy_v{version}.pt"
                            or self._compute_sha256(resolve_policy_file(entry["path"]))
                            != entry.get("sha256")
                        ):
                            raise ValueError("routing candidate evidence has changed")
                        return version
                return self._train_candidate(dataset_sha256)
        except RECOVERABLE_ERRORS as exc:
            logger.error("online candidate update failed: %s", exc)
            return None

    def _train_candidate(self, dataset_sha256: str | None) -> str | None:
        """从滑动窗口采样，off-policy 修正后增量更新策略。

        步骤：
        1. 从窗口采样全部样本
        2. 计算重要性采样权重 IS = 1/π(action|features)（π 用当前 policy 的 softmax 概率）
        3. SGD on reward-weighted CrossEntropyLoss with sample weights
        4. 保存新候选 policy_v{N+1}.pt，不替换当前推理策略
        5. 返回新版本号；失败返回 None

        torch 不可用时优雅降级返回 None。
        """
        if torch is None or nn is None:
            logger.warning("torch not available, skip online update")
            return None

        if len(self._window) == 0:
            logger.info("empty window, skip online update")
            return None

        active_policy = get_policy()
        if active_policy is None:
            logger.warning("no active policy loaded, skip online update")
            return None

        try:
            # An unevaluated candidate must not mutate the inference singleton.
            policy = copy.deepcopy(active_policy)
            # 1. 准备训练数据
            samples = list(self._window)
            features_list = [s[0] for s in samples]
            actions_list = [s[1] for s in samples]
            rewards_list = [s[2] for s in samples]

            features_tensor = torch.tensor(features_list, dtype=torch.float32)
            actions_tensor = torch.tensor(actions_list, dtype=torch.long)
            rewards_tensor = torch.tensor(rewards_list, dtype=torch.float32)

            # 2. 前向传播（开启 grad 用于 CE loss）
            policy.train()
            logits = policy(features_tensor)

            # 3. 重要性采样权重 IS = 1/π(action|features)（detach，不参与梯度）
            with torch.no_grad():
                probs = torch.softmax(logits, dim=1)
                action_probs = probs.gather(1, actions_tensor.unsqueeze(1)).squeeze(1)
                action_probs = torch.clamp(action_probs, min=1e-6)
                is_weights = 1.0 / action_probs
                # 裁剪防止高方差
                is_weights = torch.clamp(is_weights, max=10.0)
                # 自归一化
                is_weights = is_weights / is_weights.mean()

            # 4. 加权 CrossEntropyLoss（reward-weighted + IS-corrected）
            criterion = nn.CrossEntropyLoss(reduction="none")
            ce_loss = criterion(logits, actions_tensor)
            weighted_loss = (is_weights * rewards_tensor * ce_loss).mean()

            # 5. SGD 更新
            optimizer = torch.optim.SGD(policy.parameters(), lr=self.lr)
            optimizer.zero_grad()
            weighted_loss.backward()
            optimizer.step()

            policy.eval()

            # 6. 保存新版本
            directory = _policies_dir()
            directory.mkdir(parents=True, exist_ok=True)
            new_version = self._next_version()
            new_path = directory / f"policy_v{new_version}.pt"
            if new_path.exists():
                raise FileExistsError("candidate policy version already exists")
            save_policy_state_dict(new_path, policy)
            self._update_manifest(new_version, new_path, dataset_sha256=dataset_sha256)

            logger.info(
                "online update done: version=%s, samples=%d, loss=%.4f",
                new_version,
                len(samples),
                float(weighted_loss.item()),
            )
            return new_version
        except RECOVERABLE_ERRORS as e:  # pragma: no cover - 防御性
            logger.error("online update failed: %s", e)
            return None

    def _next_version(self) -> str:
        """从 manifest 读取最大版本号 +1。"""
        try:
            manifest = _read_manifest()
            versions = [
                int(p.get("version", "0"))
                for p in manifest.get("policies", [])
                if str(p.get("version", "")).isdigit()
            ]
            active = str(manifest.get("active_version", "0"))
            # A crash after saving weights may precede the manifest rename.
            # Retain such unaccepted artifacts, and allocate beyond them rather
            # than permanently retrying/overwriting the same orphaned path.
            disk_versions = {
                int(value)
                for path in _policies_dir().glob("policy_v*.pt")
                if (value := path.stem.removeprefix("policy_v")).isdigit()
            }
            if orphaned := disk_versions - set(versions):
                logger.warning(
                    "retaining %d unregistered routing candidate artifacts", len(orphaned)
                )
            max_v = max([*versions, *disk_versions, int(active) if active.isdigit() else 0])
            return str(max_v + 1)
        except (OSError, ValueError, TypeError) as exc:
            raise ValueError("routing policy manifest cannot allocate a candidate") from exc

    def _update_manifest(
        self, version: str, weights_path: Path, *, dataset_sha256: str | None = None
    ) -> None:
        """Append an unevaluated candidate while preserving the active version."""
        # 读取走 userData→bundle 回退；写入必须落可写目录（桌面 bundle 只读）
        write_file = resolve_policy_file("manifest.json", for_write=True)
        try:
            manifest = _read_manifest()
        except (OSError, ValueError, TypeError) as exc:
            raise ValueError("routing policy manifest is unavailable") from exc

        sha256 = self._compute_sha256(weights_path)
        trained_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

        new_entry = {
            "version": version,
            "path": f"policy_v{version}.pt",
            "sha256": sha256,
            "trained_at": trained_at,
            "status": "candidate",
            "acceptance": "BLOCKED",
            "acceptance_reason": "independent_holdout_and_authorization_required",
        }
        if dataset_sha256 is not None:
            new_entry["training_dataset_sha256"] = dataset_sha256

        if str(manifest.get("active_version")) == version or any(
            str(entry.get("version")) == version for entry in manifest.get("policies", [])
        ):
            raise ValueError("routing policy candidate version already exists")
        manifest["policies"].append(new_entry)
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=write_file.parent, delete=False
            ) as output:
                temporary = Path(output.name)
                json.dump(manifest, output, ensure_ascii=False, indent=2)
                output.flush()
                os.fsync(output.fileno())
            os.replace(temporary, write_file)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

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

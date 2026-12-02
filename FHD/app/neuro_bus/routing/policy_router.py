"""Bind MLP routing to the original processor decision and host SQL evidence."""

from __future__ import annotations

import json
import logging
import math
import os
import time
from pathlib import Path
from typing import Any

from app.domain.neuro.processors.coordinator import ProcessorType, RoutingDecision
from app.neuro_bus.events.events_base import NeuroEvent
from app.neuro_bus.routing.features import build_routing_features
from app.neuro_bus.routing.policy_nn import (
    get_policy,
    predict_with_confidence,
    predict_with_receipt,
)
from app.neuro_bus.routing.routing_log import append_routing_decision

logger = logging.getLogger(__name__)

_ACTION_ORDER = (ProcessorType.REFLEX, ProcessorType.SUBCONSCIOUS, ProcessorType.CONSCIOUS)


def _default_canary_state_path() -> str:
    from app.neuro_bus.routing.policy_paths import resolve_policy_file

    return str(resolve_policy_file("canary_state.json"))


# 动态 canary 状态文件（daemon 写入，router 读取）
_CANARY_STATE_PATH = Path(
    os.environ.get(
        "XCAGI_ROUTING_CANARY_STATE",
        _default_canary_state_path(),
    )
)
_CANARY_CACHE_TTL = 30.0  # 秒，每 30 秒刷新一次 canary 状态
_canary_cache: dict[str, Any] | None = None
_canary_cache_ts = 0.0


def _parse_canary_ratio(raw: str) -> float:
    """解析灰度比例，返回 [0.0, 1.0]。非法值视为 0.0（不灰度）。"""
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return 0.0
    if not math.isfinite(val) or val < 0.0:
        return 0.0
    if val > 1.0:
        return 1.0
    return val


def _load_canary_state(
    scope: str | None = None, release: dict[str, Any] | None = None
) -> tuple[float, str]:
    """从 canary_state.json 动态读取 canary_ratio 和 mode。

    返回 (canary_ratio, mode)。mode 可能是 "shadow"/"canary"/"full"。
    文件不存在或读取失败时回退到环境变量。
    """
    global _canary_cache, _canary_cache_ts
    if scope:
        from app.infrastructure.neuro_learning import get_learning_store

        state = get_learning_store().state(scope) if release is None else release
        # Scoped learned policy releases are exclusively governed by the SQL
        # independent evaluation record, never a stale JSON file or env ratio.
        return _parse_canary_ratio(str(state.get("canary_ratio") or "")), str(
            state.get("mode") or "shadow"
        )
    now = time.monotonic()
    if _canary_cache is not None and (now - _canary_cache_ts) < _CANARY_CACHE_TTL:
        return _canary_cache.get("canary_ratio", 0.0), _canary_cache.get("mode", "shadow")

    try:
        text = _CANARY_STATE_PATH.read_text(encoding="utf-8")
        data = json.loads(text)
        _canary_cache = {
            "canary_ratio": _parse_canary_ratio(str(data.get("canary_ratio", 0.0))),
            "mode": str(data.get("mode", "shadow")),
        }
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        # 回退到环境变量
        _canary_cache = {
            "canary_ratio": _parse_canary_ratio(
                os.environ.get("XCAGI_ROUTING_POLICY_CANARY_RATIO", "0.0")
            ),
            "mode": (os.environ.get("XCAGI_ROUTING_POLICY_ENABLED") or "").strip().lower(),
        }
    _canary_cache_ts = now
    return _canary_cache["canary_ratio"], _canary_cache["mode"]


def decide_processor_with_policy(
    text: str,
    event: NeuroEvent | None = None,
    *,
    trace_id: str | None = None,
    extra: dict[str, Any] | None = None,
) -> RoutingDecision | None:
    # 优先从 canary_state.json 动态读取，回退到环境变量
    from app.domain.context.current_request import current_tenant_id
    from app.infrastructure.neuro_learning import scope_for
    from app.request_active_mod_ctx import get_request_active_mod_id

    identity = {
        "tenant_id": current_tenant_id(),
        "mod_id": get_request_active_mod_id(),
        **(extra or {}),
    }
    scope_value = scope_for(identity)
    scope = None if scope_value == "unscoped" else scope_value
    release = None
    if scope:
        from app.infrastructure.neuro_learning import get_learning_store

        release = get_learning_store().state(scope)
    canary_ratio, mode = _load_canary_state(scope, release)
    if mode not in {"1", "true", "yes", "on", "shadow", "canary", "full"}:
        # 环境变量也没启用
        raw_env = (os.environ.get("XCAGI_ROUTING_POLICY_ENABLED") or "").strip().lower()
        if scope or raw_env not in {"1", "true", "yes", "on", "shadow", "canary", "full"}:
            return None
        mode = raw_env
    shadow_mode = mode == "shadow"

    t0 = time.perf_counter()
    feats = build_routing_features(text, event, extra)
    assignment = None
    if scope and not shadow_mode:
        from app.application.neuro_learning import pin_routing_release

        # A release change cannot redraw a root task's cohort or replace its
        # in-flight policy. The store resolves the root from original SQL, and
        # writes the first assignment once; caller-supplied roots are ignored.
        current = get_policy(scope=scope, release=release)
        assignment = pin_routing_release(
            identity=identity,
            release={
                **(release or {}),
                "pinned_policy": dict(current.policy_identity) if current is not None else {},
            },
        )
        if assignment is None:
            return None
        current_release = release or {}
        release = assignment["release"]
        canary_ratio, mode = _load_canary_state(scope, release)
        pinned = release.get("pinned_policy")
        if (
            mode not in {"1", "true", "yes", "on", "canary", "full"}
            or not isinstance(pinned, dict)
            or not pinned.get("policy_version")
            or not pinned.get("weights_sha256")
        ):
            return None
        rejected = {"revoked", "rejected", "invalidated", "rolled_back"}
        if (current_release.get("last_rollback") or {}).get("version") == pinned[
            "policy_version"
        ] or any(
            isinstance(candidate, dict)
            and candidate.get("version") == pinned["policy_version"]
            and (candidate.get("stage") in rejected or candidate.get("lineage_status") == "INVALID")
            for candidate in (
                current_release.get("candidate"),
                current_release.get("active_policy"),
            )
        ):
            return None
    if scope:
        pinned = (release or {}).get("pinned_policy") if assignment else None
        idx, confidence, policy = predict_with_receipt(
            feats,
            scope=scope,
            release=release,
            **({"policy_version": pinned["policy_version"]} if pinned else {}),
        )
        if pinned and any(
            policy.get(key) != pinned.get(key) for key in ("policy_version", "weights_sha256")
        ):
            # The current manifest still owns authorization on every read.
            # Revocation or changed bytes pauses use; it never rewrites the pin.
            return None
        policy["release_epoch"] = (release or {}).get("release_epoch", "")
        if assignment:
            policy.update(
                assignment_id=assignment["assignment_id"],
                root_run_id=assignment["root_run_id"],
                cohort_value=assignment["cohort_value"],
            )
    else:
        idx, confidence = predict_with_confidence(feats)
        policy = {}
    if idx < 0:
        return None
    if idx >= len(_ACTION_ORDER):
        return None
    proc = _ACTION_ORDER[idx]
    latency_ms = (time.perf_counter() - t0) * 1000
    tid = trace_id
    if tid is None and event is not None:
        tid = event.metadata.trace_id

    # 影子模式：记录 NN 决策但不实际路由，返回 None 回退规则路由
    if shadow_mode:
        append_routing_decision(
            trace_id=tid,
            features=feats,
            action=proc.value,
            latency_ms=latency_ms,
            outcome="policy_shadow",
            reward=None,
            sla_hit=None,
            success=None,
            extra={**identity, "source": "policy_mlp", "confidence": confidence, "shadow": True},
        )
        return None

    # A live canary needs the durable root assignment, including the control
    # arm. Stateless or legacy traffic cannot silently redraw on every retry.
    if canary_ratio < 1.0 and (
        assignment is None or assignment.get("assigned_to_policy") is not True
    ):
        append_routing_decision(
            trace_id=tid,
            features=feats,
            action=proc.value,
            latency_ms=latency_ms,
            outcome="policy_canary_fallback",
            reward=None,
            sla_hit=None,
            success=None,
            extra={
                **identity,
                **policy,
                "source": "policy_mlp",
                "confidence": confidence,
                "shadow": False,
                "canary_ratio": canary_ratio,
                "canary_fallback": True,
            },
        )
        return None

    original_decision = None
    if scope and identity.get("run_id"):
        from app.application.neuro_learning import record_routing_decision_for_run

        # The canary assignment probability is distinct from action propensity.
        # The rule fallback action was not sampled by this MLP: do not invent it.
        policy["assignment_probability"] = (
            assignment["assignment_probability"] if assignment else canary_ratio
        )
        if canary_ratio < 1:
            policy["behavior_probabilities"] = None
        original_decision = record_routing_decision_for_run(
            identity=identity,
            text=text,
            processor=proc.value,
            features=feats,
            policy=policy,
        )
    append_routing_decision(
        trace_id=tid,
        features=feats,
        action=proc.value,
        latency_ms=latency_ms,
        outcome="policy_selected",
        reward=None,
        sla_hit=None,
        success=None,
        extra={
            **identity,
            **policy,
            "source": "policy_mlp",
            "confidence": confidence,
            "shadow": False,
        },
    )
    return RoutingDecision(
        processor_type=proc,
        confidence=confidence,
        reason=f"routing_policy_mlp:{idx}",
        metadata={
            "event_id": original_decision["event_id"],
            "processor": proc.value,
            "policy_version": policy["policy_version"],
        }
        if original_decision
        else {},
    )

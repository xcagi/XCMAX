"""CognitiveRouter 单元测试。

验证：
- MLP 未启用时回退 None（向后兼容）
- shadow 模式记录决策但不路由
- full 模式返回 RoutingDecision
- record_outcome 写入反馈闭环数据（sla_hit/success/reward）
- is_sla_hit 按处理器分级阈值判断
"""

from __future__ import annotations

import json
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from app.domain.neuro.processors.coordinator import ProcessorType, RoutingDecision
from app.domain.task_lifecycle.task_complexity import POLICY_VERSION, TASK_COMPLEXITY_PROTOCOL
from app.neuro_bus.routing.cognitive_router import (
    CognitiveRouter,
    get_cognitive_router,
    reset_cognitive_router,
)


@pytest.mark.parametrize("value", ["nan", "inf", "-inf", None])
def test_canary_ratio_cannot_enable_nonfinite_traffic(value):
    from app.neuro_bus.routing.policy_router import _parse_canary_ratio

    assert _parse_canary_ratio(value) == 0


def test_scoped_router_reuses_root_cohort_and_version_across_rollouts(monkeypatch):
    """The application pin resolves SQL roots; the router consumes that exact pin."""
    from app.application import neuro_learning as service
    from app.infrastructure import neuro_learning as storage
    from app.neuro_bus.routing import policy_router as router

    state = {"mode": "canary", "canary_ratio": 0.8, "release_epoch": "epoch-one"}
    pin, observed, logged = {}, [], []
    monkeypatch.setattr(
        storage, "get_learning_store", lambda: SimpleNamespace(state=lambda scope: dict(state))
    )
    monkeypatch.setattr(
        router,
        "get_policy",
        lambda **kw: SimpleNamespace(
            policy_identity={"policy_version": state["release_epoch"], "weights_sha256": "a" * 64}
        ),
    )

    def assignment(*, identity, release):
        if not pin:
            pin.update(
                root_run_id="original-root",
                assignment_id="b" * 64,
                cohort_value=0.2,
                assignment_probability=0.8,
                assigned_to_policy=True,
                release=release,
            )
        return pin

    def predict(features, *, scope, release, policy_version):
        observed.append((policy_version, release["release_epoch"]))
        return 2, 0.9, {**release["pinned_policy"], "behavior_probabilities": [0.0, 0.0, 1.0]}

    monkeypatch.setattr(service, "pin_routing_release", assignment)
    monkeypatch.setattr(service, "record_routing_decision_for_run", lambda **kw: None)
    monkeypatch.setattr(router, "predict_with_receipt", predict)
    monkeypatch.setattr(router, "append_routing_decision", lambda **row: logged.append(row))
    assert router.decide_processor_with_policy(
        "original task", extra={"user_id": "owner", "run_id": "root"}
    )
    state.update(canary_ratio=1.0, release_epoch="epoch-two")
    assert router.decide_processor_with_policy(
        "child task", extra={"user_id": "owner", "run_id": "child"}
    )
    assert observed == [("epoch-one", "epoch-one")] * 2
    assert all(row["extra"]["assignment_id"] == "b" * 64 for row in logged)
    # Known assignment probability is not fabricated action exploration support.
    assert all(row["extra"]["behavior_probabilities"] is None for row in logged)


def test_scoped_canary_cannot_route_without_a_durable_assignment(monkeypatch):
    from app.application import neuro_learning as service
    from app.infrastructure import neuro_learning as storage
    from app.neuro_bus.routing import policy_router as router

    monkeypatch.setattr(
        storage,
        "get_learning_store",
        lambda: SimpleNamespace(state=lambda _: {"mode": "full", "canary_ratio": 1.0}),
    )
    monkeypatch.setattr(router, "get_policy", lambda **kw: None)
    monkeypatch.setattr(service, "pin_routing_release", lambda **kw: None)
    monkeypatch.setattr(
        router, "predict_with_receipt", lambda *a, **kw: pytest.fail("unbound inference")
    )
    assert router.decide_processor_with_policy("task", extra={"user_id": "owner"}) is None


@pytest.mark.parametrize("rejection", ["manifest_revoked", "rolled_back"])
def test_revoked_pinned_policy_does_not_redraw_or_fall_forward(monkeypatch, rejection):
    from app.application import neuro_learning as service
    from app.infrastructure import neuro_learning as storage
    from app.neuro_bus.routing import policy_router as router

    release = {
        "mode": "full",
        "canary_ratio": 1.0,
        "pinned_policy": {"policy_version": "old", "weights_sha256": "a" * 64},
    }
    assignment = {
        "release": release,
        "assignment_id": "b" * 64,
        "root_run_id": "root",
        "cohort_value": 0.2,
    }
    current = {"mode": "full", "canary_ratio": 1.0}
    if rejection == "rolled_back":
        current["last_rollback"] = {"version": "old", "reason": "business_outcome_regression"}
    monkeypatch.setattr(
        storage, "get_learning_store", lambda: SimpleNamespace(state=lambda _: current)
    )
    monkeypatch.setattr(router, "get_policy", lambda **kw: None)
    monkeypatch.setattr(service, "pin_routing_release", lambda **kw: assignment)
    called = []

    def unavailable(features, **kw):
        called.append(kw["policy_version"])
        return -1, 0.0, {}

    monkeypatch.setattr(router, "predict_with_receipt", unavailable)
    assert (
        router.decide_processor_with_policy("task", extra={"user_id": "owner", "run_id": "child"})
        is None
    )
    assert called == (["old"] if rejection == "manifest_revoked" else [])
    assert assignment["release"]["pinned_policy"]["policy_version"] == "old"


def _read_rows(log_path: Path) -> list[dict]:
    text = log_path.read_text(encoding="utf-8").strip()
    if not text:
        return []
    return [json.loads(line) for line in text.split("\n") if line]


@pytest.fixture(autouse=True)
def _reset_router(monkeypatch):
    """每个测试前后重置单例和 canary 缓存，避免状态泄漏。"""
    reset_cognitive_router()
    # 重置 policy_router 的 canary 缓存（模块级全局，跨测试会泄漏）
    import app.neuro_bus.routing.policy_router as pr

    monkeypatch.setattr(pr, "_canary_cache", None)
    monkeypatch.setattr(pr, "_canary_cache_ts", 0.0)
    yield
    reset_cognitive_router()


@pytest.fixture
def clean_env(monkeypatch):
    """清除所有路由相关环境变量，确保从干净状态开始。"""
    for key in (
        "XCAGI_ROUTING_POLICY_ENABLED",
        "XCAGI_ROUTING_POLICY_CANARY_RATIO",
        "XCAGI_ROUTING_CANARY_STATE",
        "XCAGI_ROUTING_LOG_PATH",
    ):
        monkeypatch.delenv(key, raising=False)
    yield monkeypatch


class TestCognitiveRouterRoute:
    """route() 方法测试。"""

    def test_route_returns_none_when_disabled(self, clean_env, tmp_path):
        """MLP 未启用时返回 (None, trace_id)，调用方回退规则路由。"""
        clean_env.setenv("XCAGI_ROUTING_LOG_PATH", str(tmp_path / "log.jsonl"))
        router = CognitiveRouter()

        decision, trace_id = router.route("你好")

        assert decision is None
        assert isinstance(trace_id, str)
        assert len(trace_id) > 0

    def test_route_returns_none_in_shadow_mode(self, clean_env, tmp_path):
        """shadow 模式：记录决策到日志但不路由，返回 None。"""
        pytest.importorskip("torch")  # MLP 策略需 torch；CI 未装 ml 依赖时跳过
        pytest.importorskip("torch.nn", reason="Real PyTorch NN backend is required")
        log_path = tmp_path / "log.jsonl"
        clean_env.setenv("XCAGI_ROUTING_LOG_PATH", str(log_path))
        clean_env.setenv("XCAGI_ROUTING_POLICY_ENABLED", "shadow")

        router = CognitiveRouter()
        with patch(
            "app.neuro_bus.routing.policy_router.predict_with_confidence",
            return_value=(0, 0.8),
        ):
            decision, trace_id = router.route("帮我查订单")

        assert decision is None
        rows = _read_rows(log_path)
        assert len(rows) == 1
        assert rows[0]["outcome"] == "policy_shadow"
        assert rows[0]["trace_id"] == trace_id

    def test_route_returns_decision_in_full_mode(self, clean_env, tmp_path):
        """full 模式 + canary_ratio=1.0：返回 RoutingDecision，MLP 决策生效。"""
        pytest.importorskip("torch")  # MLP 策略需 torch；CI 未装 ml 依赖时跳过
        pytest.importorskip("torch.nn", reason="Real PyTorch NN backend is required")
        log_path = tmp_path / "log.jsonl"
        clean_env.setenv("XCAGI_ROUTING_LOG_PATH", str(log_path))
        clean_env.setenv("XCAGI_ROUTING_POLICY_ENABLED", "full")
        clean_env.setenv("XCAGI_ROUTING_POLICY_CANARY_RATIO", "1.0")

        router = CognitiveRouter()
        with patch(
            "app.neuro_bus.routing.policy_router.predict_with_confidence",
            return_value=(0, 0.8),
        ):
            decision, trace_id = router.route("帮我查订单")

        # MLP v2 已加载，full 模式 + canary_ratio=1.0 应返回决策
        assert decision is not None
        assert isinstance(decision, RoutingDecision)
        assert decision.processor_type in (
            ProcessorType.REFLEX,
            ProcessorType.SUBCONSCIOUS,
            ProcessorType.CONSCIOUS,
        )
        assert isinstance(decision.confidence, float)
        rows = _read_rows(log_path)
        assert len(rows) >= 1
        assert rows[0]["outcome"] == "policy_selected"

    def test_route_with_explicit_trace_id(self, clean_env, tmp_path):
        """传入 trace_id 时使用它，不生成新的。"""
        clean_env.setenv("XCAGI_ROUTING_LOG_PATH", str(tmp_path / "log.jsonl"))
        router = CognitiveRouter()

        _, trace_id = router.route("你好", trace_id="my-trace-123")

        assert trace_id == "my-trace-123"

    def test_route_generates_trace_id_when_none(self, clean_env, tmp_path):
        """未传 trace_id 时自动生成。"""
        clean_env.setenv("XCAGI_ROUTING_LOG_PATH", str(tmp_path / "log.jsonl"))
        router = CognitiveRouter()

        _, trace_id_a = router.route("你好")
        _, trace_id_b = router.route("你好")

        assert trace_id_a != trace_id_b

    def test_route_handles_policy_io_failure_and_returns_none(self, clean_env, tmp_path):
        """policy_router 抛异常时优雅降级返回 None。"""
        clean_env.setenv("XCAGI_ROUTING_LOG_PATH", str(tmp_path / "log.jsonl"))
        router = CognitiveRouter()

        with patch(
            "app.neuro_bus.routing.cognitive_router.decide_processor_with_policy",
            side_effect=OSError("boom"),
        ):
            decision, trace_id = router.route("你好")

        assert decision is None
        assert isinstance(trace_id, str)


class TestCognitiveRouterTaskComplexity:
    @staticmethod
    def assessment(level="C0", **overrides):
        return {
            "protocol": TASK_COMPLEXITY_PROTOCOL,
            "policy_version": POLICY_VERSION,
            "run_id": "run-complexity",
            "goal_digest": "a" * 64,
            "status": "assessed",
            "level": level,
            "minimum_level": level,
            "confidence": 0.9,
            **overrides,
        }

    @pytest.mark.parametrize(
        "level,processor",
        [
            ("C0", ProcessorType.REFLEX),
            ("C1", ProcessorType.SUBCONSCIOUS),
            ("C2", ProcessorType.CONSCIOUS),
            ("C3", ProcessorType.CONSCIOUS),
            ("C4", ProcessorType.CONSCIOUS),
            ("C5", ProcessorType.CONSCIOUS),
        ],
    )
    def test_host_assessment_is_pure_advice(self, clean_env, level, processor):
        assessment = self.assessment(level)
        original = deepcopy(assessment)
        with (
            patch("app.neuro_bus.routing.cognitive_router.decide_processor_with_policy") as mlp,
            patch("app.neuro_bus.routing.cognitive_router.append_routing_decision") as log,
        ):
            decision = CognitiveRouter.route_task_complexity(assessment)
        assert decision.processor_type is processor
        assert decision.confidence == 0.9
        assert decision.reason == f"host task complexity {level}"
        assert assessment == original
        assert CognitiveRouter.is_enabled() is False
        mlp.assert_not_called()
        log.assert_not_called()

    @pytest.mark.parametrize(
        "overrides",
        [
            {"protocol": "unrecognized"},
            {"policy_version": "future"},
            {"status": "unknown"},
            {"status": "degraded"},
            {"status": "blocked"},
            {"level": None},
            {"minimum_level": "C4"},
            {"confidence": 0.59},
            {"confidence": True},
            {"confidence": float("nan")},
            {"goal_digest": ""},
            {"run_id": ""},
        ],
    )
    def test_unverified_or_uncertain_assessment_never_uses_simple_path(self, overrides):
        decision = CognitiveRouter.route_task_complexity(self.assessment(**overrides))
        assert decision.processor_type is ProcessorType.CONSCIOUS
        assert decision.confidence == 0.0
        assert "unknown" in decision.reason

    def test_trusted_flag_is_not_an_assessment(self):
        decision = CognitiveRouter.route_task_complexity({"trusted": True, "level": "C0"})
        assert decision.processor_type is ProcessorType.CONSCIOUS
        assert decision.confidence == 0.0


class TestCognitiveRouterRecordOutcome:
    """record_outcome() 方法测试。"""

    def test_record_outcome_writes_completed_row(self, clean_env, tmp_path):
        """记录路由结果，写入 outcome=policy_completed 行。"""
        log_path = tmp_path / "log.jsonl"
        clean_env.setenv("XCAGI_ROUTING_LOG_PATH", str(log_path))
        router = CognitiveRouter()

        router.record_outcome(
            trace_id="tid-out-1",
            processor_type=ProcessorType.CONSCIOUS,
            features=[0.1, 0.2],
            latency_ms=150.0,
            sla_hit=True,
            success=True,
            confidence=0.85,
        )

        rows = _read_rows(log_path)
        assert len(rows) == 1
        row = rows[0]
        assert row["trace_id"] == "tid-out-1"
        assert row["action"] == "conscious"
        assert row["outcome"] == "policy_completed"
        assert row["sla_hit"] is True
        assert row["success"] is True
        assert row["reward"] == pytest.approx(1.0)  # 1*0.6 + 1*0.4
        assert row["extra"]["confidence"] == 0.85

    def test_record_outcome_reward_calculation(self, clean_env, tmp_path):
        """reward = sla_hit * 0.6 + success * 0.4 正确计算。"""
        clean_env.setenv("XCAGI_ROUTING_LOG_PATH", str(tmp_path / "log.jsonl"))
        router = CognitiveRouter()

        cases = [
            (True, True, 1.0),
            (True, False, 0.6),
            (False, True, 0.4),
            (False, False, 0.0),
        ]
        for i, (sla, succ, expected) in enumerate(cases):
            router.record_outcome(
                trace_id=f"tid-{i}",
                processor_type=ProcessorType.REFLEX,
                features=None,
                latency_ms=1.0,
                sla_hit=sla,
                success=succ,
            )

        rows = _read_rows(tmp_path / "log.jsonl")
        for i, (_, _, expected) in enumerate(cases):
            assert rows[i]["reward"] == pytest.approx(expected)

    def test_record_outcome_swallows_exceptions(self, clean_env, tmp_path):
        """append_routing_decision 失败时不抛异常。"""
        clean_env.setenv("XCAGI_ROUTING_LOG_PATH", str(tmp_path / "log.jsonl"))
        router = CognitiveRouter()

        with patch(
            "app.neuro_bus.routing.cognitive_router.append_routing_decision",
            side_effect=OSError("disk full"),
        ):
            router.record_outcome(
                trace_id="tid-err",
                processor_type=ProcessorType.REFLEX,
                features=None,
                latency_ms=1.0,
                sla_hit=True,
                success=True,
            )
        # 不抛异常即通过


class TestCognitiveRouterSlaHit:
    """is_sla_hit() 静态方法测试。"""

    def test_reflex_sla_threshold(self):
        """Reflex SLA 阈值 1ms。"""
        assert CognitiveRouter.is_sla_hit(ProcessorType.REFLEX, 0.5) is True
        assert CognitiveRouter.is_sla_hit(ProcessorType.REFLEX, 1.0) is True
        assert CognitiveRouter.is_sla_hit(ProcessorType.REFLEX, 1.5) is False

    def test_subconscious_sla_threshold(self):
        """Subconscious SLA 阈值 10ms。"""
        assert CognitiveRouter.is_sla_hit(ProcessorType.SUBCONSCIOUS, 5.0) is True
        assert CognitiveRouter.is_sla_hit(ProcessorType.SUBCONSCIOUS, 10.0) is True
        assert CognitiveRouter.is_sla_hit(ProcessorType.SUBCONSCIOUS, 15.0) is False

    def test_conscious_sla_threshold(self):
        """Conscious 软 SLA：先验 200ms，默认 slack=1.25 → 上限 250ms。"""
        assert CognitiveRouter.is_sla_hit(ProcessorType.CONSCIOUS, 100.0) is True
        assert CognitiveRouter.is_sla_hit(ProcessorType.CONSCIOUS, 200.0) is True
        assert CognitiveRouter.is_sla_hit(ProcessorType.CONSCIOUS, 250.0) is True
        assert CognitiveRouter.is_sla_hit(ProcessorType.CONSCIOUS, 251.0) is False


class TestCognitiveRouterIsEnabled:
    """is_enabled() 静态方法测试。"""

    @pytest.mark.parametrize(
        "value,expected",
        [
            ("1", True),
            ("true", True),
            ("yes", True),
            ("on", True),
            ("shadow", True),
            ("canary", True),
            ("full", True),
            ("TRUE", True),
            ("", False),
            ("0", False),
            ("false", False),
            ("off", False),
            ("no", False),
            (None, False),
        ],
    )
    def test_is_enabled_env_var_parsing(self, clean_env, value, expected):
        if value is not None:
            clean_env.setenv("XCAGI_ROUTING_POLICY_ENABLED", value)
        assert CognitiveRouter.is_enabled() is (expected if value is not None else False)


class TestCognitiveRouterSingleton:
    """get_cognitive_router() 单例测试。"""

    def test_singleton_returns_same_instance(self):
        router1 = get_cognitive_router()
        router2 = get_cognitive_router()
        assert router1 is router2

    def test_reset_clears_singleton(self):
        router1 = get_cognitive_router()
        reset_cognitive_router()
        router2 = get_cognitive_router()
        assert router1 is not router2

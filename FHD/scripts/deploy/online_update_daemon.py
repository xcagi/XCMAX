#!/usr/bin/env python3
"""NeuroBus NN 路由策略在线更新 daemon。

定期从现有 SQL 账本发现独立核验成功的执行，并回读验证 routing_decisions.jsonl
中的证据引用。达到阈值后由 OnlineLearner 保存候选策略；当前策略及灰度保持不变。
独立留出考试和授权发布仍由原有治理流程负责。

运行方式：
  # 单次运行（cron/CronJob 触发）
  python scripts/deploy/online_update_daemon.py --once

  # 常驻 daemon（systemd 服务）
  python scripts/deploy/online_update_daemon.py --interval 300

触发频率建议：
  - 低流量（<1K/天）：每小时一次
  - 中流量（1K-10K/天）：每 5 分钟一次
  - 高流量（>10K/天）：每分钟一次

K8s CronJob 示例：
  schedule: "*/5 * * * *"
  command: python scripts/deploy/online_update_daemon.py --once
"""

from __future__ import annotations

import argparse
import json
import logging
import math
import os
import signal
import sys
import tempfile
import time
from pathlib import Path

from filelock import FileLock

FHD_ROOT = Path(__file__).resolve().parents[2]
if str(FHD_ROOT) not in sys.path:
    sys.path.insert(0, str(FHD_ROOT))

from app.domain.task_lifecycle.adapters import SUCCEEDED_STATES
from app.neuro_bus.routing.policy_paths import resolve_policy_file
from app.utils.operational_errors import RECOVERABLE_ERRORS

DEFAULT_LOG = resolve_policy_file("routing_decisions.jsonl")
STATE_FILE = resolve_policy_file(".online_update_state.json", for_write=True)

logger = logging.getLogger("online_update_daemon")

PROCESSOR_TO_IDX = {"reflex": 0, "subconscious": 1, "conscious": 2}
_RUNNING = True


def _signal_handler(signum, frame):
    global _RUNNING
    _RUNNING = False
    logger.info("收到退出信号，准备退出...")


def _read_state() -> dict:
    state = json.loads(STATE_FILE.read_text()) if STATE_FILE.is_file() else {}
    if (
        not isinstance(state, dict)
        or type(state.get("offset", 0)) is not int
        or state.get("offset", 0) < 0
    ):
        raise ValueError("invalid online learning checkpoint")
    return state


def _load_state() -> int:
    """读取上次处理到的字节偏移；损坏检查点不能静默重新训练。"""
    return _read_state().get("offset", 0)


def _save_state(offset: int, *, dataset_digest: str | None = None) -> None:
    """Atomically update the existing cursor while preserving cohort dedupe."""
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with FileLock(str(STATE_FILE) + ".lock", timeout=0):
            state = _read_state()
            state["offset"] = offset
            if dataset_digest is not None:
                state["quality_dataset_sha256"] = dataset_digest
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=STATE_FILE.parent, delete=False
            ) as output:
                temporary = Path(output.name)
                json.dump(state, output)
                output.flush()
                os.fsync(output.fileno())
            os.replace(temporary, STATE_FILE)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _read_new_samples(log_path: Path, offset: int) -> tuple[list[dict], int]:
    """从 offset 开始读取新样本，返回 (samples, new_offset)。"""
    if not log_path.is_file():
        return [], offset
    samples = []
    try:
        size = log_path.stat().st_size
        if size < offset:
            # 日志被截断/轮转，从头开始
            offset = 0
        with log_path.open("rb") as f:
            f.seek(offset)
            new_offset = offset
            while line := f.readline():
                # A producer may still be appending this record, including a
                # partial UTF-8 code point. Resume before it on the next tick.
                if not line.endswith(b"\n"):
                    break
                new_offset = f.tell()
                line = line.strip()
                if not line:
                    continue
                try:
                    samples.append(json.loads(line))
                except (json.JSONDecodeError, UnicodeDecodeError):
                    continue
        return samples, new_offset
    except RECOVERABLE_ERRORS as e:
        logger.warning("读取日志失败：%s", e)
        return [], offset


def _extract_reward(row: dict) -> tuple[float | None, bool | None, bool | None]:
    """Unknown outcomes are not successful training examples.

    A sampled routing choice or model prediction is not a task outcome. These
    observations may train a candidate only after independently reading the
    original SQL run; they never authorize release of that candidate.
    """
    success, sla_hit = row.get("success"), row.get("sla_hit")
    if type(success) is not bool or type(sla_hit) is not bool:
        return None, None, None
    reward = row.get("reward")
    if reward is None:
        reward = sla_hit * 0.6 + success * 0.4
    if (
        isinstance(reward, bool)
        or not isinstance(reward, (int, float))
        or not math.isfinite(reward)
        or not 0 <= reward <= 1
    ):
        return None, None, None
    return float(reward), sla_hit, success


def _verified_training_sample(row: dict) -> bool:
    """Resolve a local learning reference to the original independently judged run.

    The producer cannot set a boolean to bypass this readback. Missing legacy
    references remain in the log but are excluded from online policy updates.
    """
    from app.application.agent_orchestrator.run_repository import get_agent_run_repository
    from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
    from app.application.agent_orchestrator.run_trace_quality import grade_trace
    from app.application.agent_orchestrator.task_context import ensure_run_trace
    from app.neuro_bus.routing.features import build_routing_features

    extra = row.get("extra")
    reference = extra.get("trace_quality_ref") if isinstance(extra, dict) else None
    if (
        not isinstance(reference, dict)
        or not isinstance(reference.get("run_id"), str)
        or not reference.get("sha256")
    ):
        return False
    repository = get_agent_run_repository()
    if not isinstance(repository, SQLAlchemyAgentRunRepository):
        return False
    run = repository.get(reference["run_id"])
    if run is None or run.status not in SUCCEEDED_STATES or run.intent != "xiaox.runtime":
        return False
    report = grade_trace(run)
    # Xiaox is the conscious execution path. A different router decision needs
    # its own recorded action binding; do not invent it from an outcome label.
    return bool(
        report["status"] == "PASS"
        and report["sha256"] == reference["sha256"]
        and row.get("action") == "conscious"
        and row.get("success") is True
        # No authoritative SLA threshold is currently bound to this reference.
        and _extract_reward(row) == (0.4, False, True)
        and row.get("features") == build_routing_features(run.message)
        and row.get("trace_id") == ensure_run_trace(run, live=False)["trace_id"]
    )


def _discover_verified_samples(limit: int) -> tuple[list[dict], str]:
    """Discover finalized SQL observations on the existing daemon's schedule.

    The run ledger is the only source; the cursor below is only a training
    dataset dedupe hint. No new task queue, business writes or model calls.
    """
    from app.application.agent_orchestrator.run_repository import get_agent_run_repository
    from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
    from app.application.agent_orchestrator.run_trace_quality import grade_trace
    from app.application.agent_orchestrator.task_context import ensure_run_trace
    from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest
    from app.neuro_bus.routing.features import build_routing_features

    repository = get_agent_run_repository()
    if not isinstance(repository, SQLAlchemyAgentRunRepository):
        return [], ""
    samples = []
    # One ordered SQL projection shares the limit across canonical/legacy
    # success states; the run primary key keeps the inventory unique.
    for run in repository.list_recent(
        matches=lambda run: run.status in SUCCEEDED_STATES,
        limit=max(1, min(limit, 10000)),
    ):
        if run.intent != "xiaox.runtime" or "trace_quality" not in run.metadata:
            continue
        report = grade_trace(run)
        if report["status"] != "PASS":
            continue
        latency = run.metadata.get("active_duration_ms")
        if (
            isinstance(latency, bool)
            or not isinstance(latency, (int, float))
            or not math.isfinite(latency)
            or latency < 0
        ):
            continue
        samples.append(
            {
                "trace_id": ensure_run_trace(run, live=False)["trace_id"],
                "features": build_routing_features(run.message),
                "action": "conscious",
                "latency_ms": latency,
                "success": True,
                # A verified business result does not establish an SLA threshold.
                "sla_hit": False,
                "reward": 0.4,
                "extra": {"trace_quality_ref": {"run_id": run.run_id, "sha256": report["sha256"]}},
            }
        )
    digest = canonical_digest(
        sorted(row["extra"]["trace_quality_ref"]["sha256"] for row in samples)
    )
    return samples, digest


def run_once(args: argparse.Namespace) -> dict:
    """Use the existing daemon lock to avoid concurrent candidate updates."""
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    with FileLock(str(STATE_FILE) + ".run.lock", timeout=0):
        return _run_once(args)


def _run_once(args: argparse.Namespace) -> dict:
    """单次运行：读新样本 → 喂 OnlineLearner → 触发更新（如达阈值）。"""
    from app.neuro_bus.routing.online_learner import OnlineLearner

    log_path = Path(args.log_path)
    offset = _load_state()
    samples, new_offset = _read_new_samples(log_path, offset)
    dataset_digest = ""
    try:
        discovered, dataset_digest = _discover_verified_samples(args.window_size)
        state = _read_state()
        if dataset_digest != state.get("quality_dataset_sha256"):
            samples.extend(discovered)
    except RECOVERABLE_ERRORS:
        logger.warning("Independent SQL learning evidence is unavailable")
        dataset_digest = ""

    if not samples:
        logger.info("无新样本（offset=%d）", offset)
        _save_state(new_offset)
        return {
            "new_samples": 0,
            "fed_to_learner": 0,
            "skipped": 0,
            "window_size": 0,
            "update_threshold": args.update_threshold,
            "updated": False,
            "new_version": None,
            "promotion_status": "BLOCKED",
            "promotion_reason": "independent_holdout_and_authorization_required",
        }

    learner = OnlineLearner(
        window_size=args.window_size,
        epsilon=args.epsilon,
        lr=args.lr,
        update_threshold=args.update_threshold,
    )

    # 把当前窗口填满（从最近样本回填）
    fed = 0
    skipped = 0
    seen = set()
    for row in samples:
        if not isinstance(row, dict):
            skipped += 1
            continue
        features = row.get("features")
        if (
            not isinstance(features, list)
            or len(features) != 16
            or any(
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(value)
                for value in features
            )
        ):
            skipped += 1
            continue
        action_str = str(row.get("action") or "").strip().lower()
        if action_str not in PROCESSOR_TO_IDX:
            skipped += 1
            continue
        action_idx = PROCESSOR_TO_IDX[action_str]
        reward, sla_hit, success = _extract_reward(row)
        extra = row.get("extra")
        reference = extra.get("trace_quality_ref") if isinstance(extra, dict) else None
        identity = json.dumps(reference, sort_keys=True) if isinstance(reference, dict) else ""
        try:
            verified = (
                reward is not None and identity not in seen and _verified_training_sample(row)
            )
        except RECOVERABLE_ERRORS:
            verified = False
        if not verified:
            skipped += 1
            continue
        seen.add(identity)
        learner.record_decision(
            features=features,
            action=action_idx,
            reward=reward,
            sla_hit=sla_hit,
            success=success,
        )
        fed += 1

    result = {
        "new_samples": len(samples),
        "fed_to_learner": fed,
        "skipped": skipped,
        "window_size": len(learner._window),
        "update_threshold": args.update_threshold,
        "updated": False,
        "new_version": None,
        "nn_accuracy": None,
        "canary_mode": None,
        "canary_ratio": None,
        "promotion_status": "BLOCKED",
        "promotion_reason": "independent_holdout_and_authorization_required",
    }

    logger.info(
        "读取 %d 条，喂入 %d 条，跳过 %d 条；窗口 %d/%d",
        len(samples),
        fed,
        skipped,
        len(learner._window),
        args.update_threshold,
    )

    # 检查是否触发更新
    if learner.should_update():
        from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest

        logger.info("窗口达阈值 %d，触发在线更新...", args.update_threshold)
        new_version = learner.update_policy(dataset_sha256=canonical_digest(sorted(seen)))
        if new_version:
            result["updated"] = True
            result["new_version"] = new_version
            logger.info("在线更新成功：新版本 v%s", new_version)
            # 更新后清空窗口（下次从零开始积累）
            learner._window.clear()
            _save_state(new_offset, dataset_digest=dataset_digest or None)

            # Candidate training rows are never reused as their own exam.
            # The existing independent review / authorized release path owns
            # promotion. Keep the current model and canary unchanged here.
        else:
            logger.warning("在线更新失败")
    else:
        # The daemon's learner is per tick. Keep valid sub-threshold records at
        # the original offset so the next tick can accumulate them losslessly.
        if not fed:
            _save_state(new_offset)
        logger.info(
            "窗口 %d/%d，未达阈值，不更新",
            len(learner._window),
            args.update_threshold,
        )

    return result


def run_daemon(args: argparse.Namespace) -> int:
    """常驻 daemon 模式。"""
    signal.signal(signal.SIGINT, _signal_handler)
    signal.signal(signal.SIGTERM, _signal_handler)

    logger.info(
        "在线更新 daemon 启动：interval=%ds, threshold=%d, log=%s",
        args.interval,
        args.update_threshold,
        args.log_path,
    )

    global _RUNNING
    while _RUNNING:
        try:
            result = run_once(args)
            if result.get("updated"):
                print(
                    f"[daemon] {time.strftime('%H:%M:%S')} 在线更新 → v{result['new_version']} "
                    f"(喂入 {result['fed_to_learner']} 条)",
                    flush=True,
                )
        except RECOVERABLE_ERRORS as e:
            logger.error("daemon 循环异常：%s", e)

        # 等待 interval 秒（可被信号中断）
        for _ in range(args.interval):
            if not _RUNNING:
                break
            time.sleep(1)

    logger.info("daemon 已退出")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="NeuroBus NN 路由在线更新 daemon")
    parser.add_argument("--once", action="store_true", help="单次运行（cron 模式）")
    parser.add_argument("--interval", type=int, default=300, help="daemon 轮询间隔秒数（默认 300）")
    parser.add_argument("--log-path", default=str(DEFAULT_LOG), help="路由日志路径")
    parser.add_argument("--window-size", type=int, default=10000, help="滑动窗口大小")
    parser.add_argument(
        "--update-threshold", type=int, default=1000, help="触发更新的样本阈值（默认 1000）"
    )
    parser.add_argument("--epsilon", type=float, default=0.1, help="ε-greedy 探索率")
    parser.add_argument("--lr", type=float, default=0.001, help="在线学习率")
    parser.add_argument(
        "--log-level", default="INFO", choices=("DEBUG", "INFO", "WARNING", "ERROR")
    )
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=getattr(logging, args.log_level),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    if args.once:
        result = run_once(args)
        print(
            f"[once] 新样本 {result['new_samples']}，喂入 {result['fed_to_learner']}，"
            f"窗口 {result['window_size']}/{result['update_threshold']}"
            + (f"，更新 → v{result['new_version']}" if result["updated"] else "，未更新")
        )
        return 0

    return run_daemon(args)


if __name__ == "__main__":
    sys.exit(main())

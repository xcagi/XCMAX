#!/usr/bin/env python3
"""Compatibility CLI for the existing host SQL learning/recovery tick.

The production AgentTaskDispatcher invokes the same consumer automatically.
JSONL is migrated as unverified historic observations; no offset or training
window is stored in this process, and only independently evaluated SQL releases
can change the routing policy. This maintenance command requires --once and
never schedules itself; the former standalone daemon has been retired.
"""

from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

FHD_ROOT = Path(__file__).resolve().parents[2]
if str(FHD_ROOT) not in sys.path:
    sys.path.insert(0, str(FHD_ROOT))

from app.neuro_bus.routing.policy_paths import resolve_policy_file

DEFAULT_LOG = resolve_policy_file("routing_decisions.jsonl")


def run_once(args: argparse.Namespace) -> dict:
    """Compatibility entry point for the same bounded, leased host SQL consumer."""
    from app.application.neuro_learning import run_learning_tick

    result = run_learning_tick(
        window_size=args.window_size,
        update_threshold=args.update_threshold,
        epsilon=args.epsilon,
        lr=args.lr,
        log_path=Path(args.log_path),
    )
    return {
        **result,
        "new_samples": result["source_recovery"]["inserted"],
        "fed_to_learner": result["source_recovery"]["eligible"],
        "skipped": 0,
        "update_threshold": args.update_threshold,
        "new_version": result.get("version"),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="NeuroBus SQL 学习消费者单次维护命令")
    parser.add_argument(
        "--once",
        action="store_true",
        required=True,
        help="显式运行一次；自动调度由 AgentTaskDispatcher 负责，旧常驻模式已退役",
    )
    parser.add_argument("--log-path", default=str(DEFAULT_LOG), help="路由日志路径")
    parser.add_argument("--window-size", type=int, default=10000, help="滑动窗口大小")
    parser.add_argument(
        "--update-threshold", type=int, default=1000, help="触发更新的样本阈值（默认 1000）"
    )
    parser.add_argument(
        "--epsilon", type=float, default=0.1, help="兼容历史采样 API；生产路由未启用探索"
    )
    parser.add_argument("--lr", type=float, default=0.001, help="在线学习率")
    parser.add_argument(
        "--log-level", default="INFO", choices=("DEBUG", "INFO", "WARNING", "ERROR")
    )
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=getattr(logging, args.log_level),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    result = run_once(args)
    print(
        f"[once] 新样本 {result['new_samples']}，可训练 {result['fed_to_learner']}，"
        f"窗口 {result['window_size']}/{result['update_threshold']}，"
        f"状态 {result.get('status') or result.get('reason')}"
        + (f"，候选 → v{result['new_version']}" if result["updated"] else "")
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())

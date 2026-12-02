"""The existing source worker is activated and observed by the Agent dispatcher."""

from __future__ import annotations

import logging
import math
import os
import threading
import time
from collections.abc import Callable
from typing import Any

from app.utils.operational_errors import RECOVERABLE_ERRORS

logger = logging.getLogger(__name__)

INITIAL_DELAY_SECONDS = 120
_lag_lock = threading.Lock()
_sync_lock = threading.Lock()
_stop_event: threading.Event | None = None
_thread: threading.Thread | None = None
_last_tick_started = 0.0
_last_tick_completed = 0.0
_last_outcome: dict[str, Any] = {}


def auto_refresh_interval_hours() -> float:
    """Default freshness is 24h; an explicit empty/invalid/non-positive value disables it."""
    raw = os.environ.get("XCAGI_KB_AUTO_REFRESH_HOURS", "24").strip()
    if not raw:
        return 0.0
    try:
        hours = float(raw)
    except ValueError:
        return 0.0
    return hours if math.isfinite(hours) and hours > 0 else 0.0


def run_due_source_sync_once(
    *,
    interval_hours: float | None = None,
    bounded: bool = False,
    stopped: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    """执行一轮到期来源同步；异常不外抛，避免后台线程退出。"""
    hours = interval_hours if interval_hours is not None else auto_refresh_interval_hours()
    if hours <= 0:
        return {"skipped": True, "reason": "disabled"}
    if stopped is not None and stopped():
        return {"skipped": True, "reason": "stopped"}
    if not _sync_lock.acquire(blocking=False):
        return {"skipped": True, "reason": "consumer_busy"}
    try:
        from app.application.dataset_rag_app_service import get_dataset_rag_app_service

        if bounded:
            from app.application.dataset_rag.source_authority import has_source_authority

            if not has_source_authority():
                return {"status": "no_authorized_sources", "processed": 0}
            return get_dataset_rag_app_service().refresh_all_due_sources(
                max_age_hours=hours,
                total_limit=1,
                stopped=stopped,
            )
        return get_dataset_rag_app_service().refresh_all_due_sources(max_age_hours=hours)
    except RECOVERABLE_ERRORS as exc:
        logger.warning("知识库来源定时同步失败: %s", type(exc).__name__)
        return {"success": False, "error": type(exc).__name__}
    except Exception as exc:
        from sqlalchemy.exc import SQLAlchemyError

        if isinstance(exc, SQLAlchemyError):
            logger.warning("知识库来源定时同步数据库异常: %s", type(exc).__name__)
            return {"success": False, "error": type(exc).__name__}
        raise
    finally:
        _sync_lock.release()


def _scheduler_loop(stop_event: threading.Event) -> None:
    global _last_tick_started, _last_tick_completed, _last_outcome
    interval = auto_refresh_interval_hours()
    if interval <= 0:
        return
    if stop_event.wait(INITIAL_DELAY_SECONDS):
        return
    while not stop_event.is_set():
        if auto_refresh_interval_hours() <= 0:
            break
        _last_tick_started = time.time()
        outcome = run_due_source_sync_once(bounded=True, stopped=stop_event.is_set)
        _last_outcome = outcome
        _last_tick_completed = time.time()
        logger.info(
            "知识库来源定时同步：datasets=%s processed=%s changed=%s failed=%s fresh=%s",
            outcome.get("datasets"),
            outcome.get("processed"),
            outcome.get("changed"),
            outcome.get("failed"),
            outcome.get("fresh"),
        )
        # Freshness and retry deadlines live with the original source/SQL checkpoint;
        # a 24h freshness target must not limit discovery to one source per day.
        if stop_event.wait(30):
            break


def start_auto_sync_scheduler() -> bool:
    """启动定时同步线程（幂等）；返回是否已运行。"""
    global _stop_event, _thread, _last_tick_started, _last_tick_completed
    if auto_refresh_interval_hours() <= 0:
        return False
    with _lag_lock:
        if _thread is not None and _thread.is_alive():
            return True
        _last_tick_started = _last_tick_completed = 0.0
        _stop_event = threading.Event()
        _thread = threading.Thread(
            target=_scheduler_loop,
            args=(_stop_event,),
            name="xcagi-kb-auto-sync",
            daemon=True,
        )
        _thread.start()
        return True


def stop_auto_sync_scheduler() -> None:
    """停止定时同步线程（幂等）。"""
    global _stop_event, _thread
    with _lag_lock:
        if _stop_event is not None:
            _stop_event.set()
        thread = _thread
    if thread is not None and thread is not threading.current_thread():
        thread.join(timeout=1)
    with _lag_lock:
        # A synchronous upstream call may still be returning. Retain its identity
        # so a recovery tick cannot create a competing writer behind that call.
        if _thread is thread and (thread is None or not thread.is_alive()):
            _stop_event = None
            _thread = None


def ensure_source_observer() -> dict[str, Any]:
    """No network or embeddings on the Agent outcome recovery worker."""
    if auto_refresh_interval_hours() <= 0:
        stop_auto_sync_scheduler()
        return {"status": "disabled", "reason": "explicit_configuration"}
    start_auto_sync_scheduler()
    running = _thread is not None and _thread.is_alive()
    working = _last_tick_started > _last_tick_completed
    age = time.time() - (_last_tick_started if working else _last_tick_completed)
    status = (
        "working"
        if working
        else "starting"
        if not _last_tick_completed
        else str(_last_outcome.get("status") or ("error" if _last_outcome.get("error") else "ok"))
    )
    if not running:
        status = "stopped"
    elif _stop_event is not None and _stop_event.is_set():
        status = "stopping"
    elif working and age > 90:
        status = "stalled"
    outcome = {
        key: value
        for key, value in _last_outcome.items()
        if key in {"processed", "failed", "blocked", "deferred", "fresh", "reason"}
    }
    if _last_outcome.get("error"):
        outcome["error"] = "source_consumer_error"
    return {
        **outcome,
        "status": status,
        "running": running,
        "last_tick_started": _last_tick_started,
        "last_tick_completed": _last_tick_completed,
    }

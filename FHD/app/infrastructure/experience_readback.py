"""One bounded optional SQL readback admission shared by sync and async callers.

There is no queue or retry worker. A timed-out daemon keeps its original slot
until the physical reader exits, so cancellation cannot create unbounded work.
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from collections.abc import Callable
from concurrent.futures import Future
from contextvars import copy_context
from typing import Any, NamedTuple

from app.utils.operational_errors import BOUNDARY_ERRORS

EXPERIENCE_SLOTS = threading.BoundedSemaphore(2)
Readback = tuple[list[dict[str, Any]], dict[str, Any]]


class _Pending(NamedTuple):
    future: Future
    deadline: float


class ReadbackUnavailable(ValueError):
    """A host-owned reason for withholding optional advice."""


def blocked(reason: str) -> Readback:
    return [], {"status": "BLOCKED", "reason": reason, "count": 0}


def _failed(exc: Exception, logger: logging.Logger, label: str) -> Readback:
    if isinstance(exc, ReadbackUnavailable):
        return blocked(str(exc))
    try:
        logger.error("Optional %s readback unavailable: %s", label, type(exc).__name__)
    except BOUNDARY_ERRORS:
        pass  # An unavailable diagnostic sink cannot consume the original task.
    return blocked(type(exc).__name__)


def _start(
    read: Callable[[float], list[dict[str, Any]]],
    remaining_seconds: float,
    slots: threading.BoundedSemaphore,
    logger: logging.Logger,
    label: str,
) -> _Pending | Readback:
    budget = min(0.5, max(0.0, remaining_seconds) * 0.05)
    if budget <= 0:
        return blocked("original_runtime_deadline_exhausted")
    deadline = time.monotonic() + budget
    if not slots.acquire(blocking=False):
        return blocked("recall_capacity_full")
    future: Future = Future()
    context = copy_context()

    def worker():
        try:
            if future.set_running_or_notify_cancel():
                try:
                    future.set_result(context.run(read, deadline))
                except BOUNDARY_ERRORS as exc:
                    future.set_exception(exc)
        finally:
            slots.release()

    try:
        threading.Thread(target=worker, name="xiaox-experience-readback", daemon=True).start()
    except BOUNDARY_ERRORS as exc:
        slots.release()
        return _failed(exc, logger, label)
    return _Pending(future, deadline)


def drain_experience_readback(*, timeout: float = 2.0) -> None:
    """Wait for timed-out optional readers before a caller disposes its engine."""
    deadline = time.monotonic() + max(0.0, timeout)
    for thread in threading.enumerate():
        if thread.name == "xiaox-experience-readback" and thread is not threading.current_thread():
            thread.join(max(0.0, deadline - time.monotonic()))


def _finish(patterns: Any, deadline: float) -> Readback:
    if time.monotonic() >= deadline:
        return blocked("recall_timeout")
    if not isinstance(patterns, list) or any(not isinstance(row, dict) for row in patterns):
        return blocked("invalid_experience_projection")
    patterns = patterns[:3]
    return patterns, {
        "status": "RECALLED" if patterns else "EMPTY",
        "count": len(patterns),
        "view_truncated": bool(patterns),
    }


def readback(
    read: Callable[[float], list[dict[str, Any]]],
    *,
    remaining_seconds: float,
    logger: logging.Logger,
    label: str,
    slots: threading.BoundedSemaphore | None = None,
) -> Readback:
    started = _start(read, remaining_seconds, slots or EXPERIENCE_SLOTS, logger, label)
    if not isinstance(started, _Pending):
        return started
    future, deadline = started
    try:
        return _finish(future.result(timeout=max(0.0, deadline - time.monotonic())), deadline)
    except TimeoutError:
        future.cancel()
        return blocked("recall_timeout")
    except BOUNDARY_ERRORS as exc:
        return _failed(exc, logger, label)


async def readback_async(
    read: Callable[[float], list[dict[str, Any]]],
    *,
    remaining_seconds: float,
    logger: logging.Logger,
    label: str,
    slots: threading.BoundedSemaphore | None = None,
) -> Readback:
    started = _start(read, remaining_seconds, slots or EXPERIENCE_SLOTS, logger, label)
    if not isinstance(started, _Pending):
        return started
    future, deadline = started
    try:
        async with asyncio.timeout(max(0.0, deadline - time.monotonic())):
            patterns = await asyncio.wrap_future(future)
        return _finish(patterns, deadline)
    except TimeoutError:
        return blocked("recall_timeout")
    except BOUNDARY_ERRORS as exc:
        return _failed(exc, logger, label)

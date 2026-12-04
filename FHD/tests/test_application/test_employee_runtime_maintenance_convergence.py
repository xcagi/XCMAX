"""The employee primitive uses the shared context-preserving async bridge."""

from __future__ import annotations

import asyncio
from contextvars import ContextVar

from app.application.employee_runtime.executor import _run_maybe_async


def test_maybe_async_uses_shared_context_preserving_bridge():
    marker = ContextVar("tenant_test_marker", default="missing")

    async def operation():
        await asyncio.sleep(0)
        return marker.get()

    async def within_loop():
        token = marker.set("tenant-42")
        try:
            return _run_maybe_async(lambda: operation())
        finally:
            marker.reset(token)

    assert asyncio.run(within_loop()) == "tenant-42"
    assert _run_maybe_async(lambda value: value + 1, 41) == 42

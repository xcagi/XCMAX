"""Sync and async optional advice share the same bounded physical readers."""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from types import SimpleNamespace

from app.application.agent_runtime import xiaox_runtime
from app.infrastructure import experience_readback


def test_sync_and_async_timeouts_share_capacity_until_both_readers_finish(monkeypatch):
    assert xiaox_runtime._EXPERIENCE_SLOTS is experience_readback.EXPERIENCE_SLOTS
    slots = threading.BoundedSemaphore(2)
    monkeypatch.setattr(experience_readback, "EXPERIENCE_SLOTS", slots)
    monkeypatch.setattr(xiaox_runtime, "_EXPERIENCE_SLOTS", slots)
    release = threading.Event()
    started = []

    def stall(*_args, **_kwargs):
        started.append(threading.current_thread().daemon)
        assert release.wait(3)
        return [{"source_event_id": "late-must-not-publish"}]

    monkeypatch.setattr("app.application.neuro_learning.recall_decomposition_experiences", stall)
    monkeypatch.setattr(
        "app.infrastructure.xiaox.tools.XiaoxToolBridge.visible_actions", lambda *_: []
    )
    run = SimpleNamespace(
        user_id="owner",
        intent="test",
        metadata={"decomposition_quality_contract": {"rule_set_sha256": "a" * 64}},
    )
    binding = SimpleNamespace(run=run, metadata={"deadline_at": time.time() + 1})
    try:
        sync = experience_readback.readback(
            stall, remaining_seconds=1, logger=logging.getLogger(__name__), label="replanning"
        )
        asynchronous = asyncio.run(xiaox_runtime._recall_decomposition_context(binding))
        assert sync[0] == asynchronous[0] == []
        assert sync[1]["reason"] == asynchronous[1]["reason"] == "recall_timeout"
        assert started == [True, True]
        assert (
            experience_readback.readback(
                stall, remaining_seconds=1, logger=logging.getLogger(__name__), label="replanning"
            )[1]["reason"]
            == "recall_capacity_full"
        )
        assert (
            asyncio.run(xiaox_runtime._recall_decomposition_context(binding))[1]["reason"]
            == "recall_capacity_full"
        )
    finally:
        release.set()
    assert slots.acquire(timeout=2) and slots.acquire(timeout=2)
    slots.release()
    slots.release()
    assert sync[0] == asynchronous[0] == []


def test_sync_reader_failure_reports_only_safe_reason_and_releases_capacity(caplog):
    slots = threading.BoundedSemaphore(1)

    def broken(_deadline):
        raise TypeError("private business data")

    with caplog.at_level(logging.ERROR):
        patterns, status = experience_readback.readback(
            broken,
            remaining_seconds=10,
            logger=logging.getLogger(__name__),
            label="replanning",
            slots=slots,
        )
    assert patterns == [] and status == {"status": "BLOCKED", "reason": "TypeError", "count": 0}
    assert "private business data" not in caplog.text
    assert slots.acquire(blocking=False)
    slots.release()

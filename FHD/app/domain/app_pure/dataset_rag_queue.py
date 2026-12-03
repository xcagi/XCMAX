"""Process-safe dataset state and rebuild ownership; tool children only enqueue."""

from __future__ import annotations

import logging
import multiprocessing
import os
import sqlite3
import threading
import time
import uuid
import weakref
from collections.abc import Callable
from contextlib import ExitStack
from pathlib import Path
from typing import Any, Protocol

import psutil

logger = logging.getLogger(__name__)


def owner_id() -> str:
    return f"{os.getpid()}:{psutil.Process().create_time()}:{uuid.uuid4().hex}"


def owner_alive(owner: str) -> bool:
    try:
        pid, created, *_ = owner.split(":")
        process = psutil.Process(int(pid))
        return (
            process.create_time() == float(created)
            and process.is_running()
            and process.status() != psutil.STATUS_ZOMBIE
        )
    except (ValueError, psutil.Error):
        return False


class PersistentDatasetState(Protocol):
    storage_path: Path

    def _load_persisted_state(self) -> None: ...


class DatasetStateLock:
    def __init__(
        self, repository: PersistentDatasetState, *, lock_budget: Callable[[], float | None]
    ) -> None:
        self.repository = weakref.proxy(repository)
        self._lock_budget = lock_budget
        self.thread_lock = threading.Lock()
        self.connection: sqlite3.Connection | None = None
        self.revision: tuple[int, int] | None = None
        self._reload_required = False

    def revision_now(self) -> tuple[int, int] | None:
        path = self.repository.storage_path
        return (path.stat().st_mtime_ns, path.stat().st_size) if path.exists() else None

    def __enter__(self) -> DatasetStateLock:
        started = time.monotonic()
        with ExitStack() as cleanup:
            remaining = self._lock_budget()
            if remaining is None:
                self.thread_lock.acquire()
            elif not self.thread_lock.acquire(timeout=remaining):
                raise TimeoutError("dataset state lock exceeded the tool deadline")
            waited = time.monotonic() - started
            cleanup.callback(self.__exit__, None, None, None)
            path = self.repository.storage_path
            path.parent.mkdir(parents=True, exist_ok=True)
            remaining = self._lock_budget()
            self.connection = sqlite3.connect(
                str(path) + ".lock.sqlite3", timeout=1 if remaining is None else remaining
            )
            self.connection.execute("BEGIN IMMEDIATE")
            self._lock_budget()
            reloaded = 0.0
            if self._reload_required or self.revision != self.revision_now():
                reload_started = time.monotonic()
                self.repository._load_persisted_state()
                reloaded = time.monotonic() - reload_started
                self.revision = self.revision_now()
                self._reload_required = False
            self._lock_budget()
            if waited > 0.2 or reloaded > 0.2:
                logger.warning(
                    "dataset state lock wait=%.2fs reload=%.2fs thread=%s",
                    waited,
                    reloaded,
                    threading.current_thread().name,
                )
            cleanup.pop_all()
            return self

    def __exit__(self, *args: object) -> None:
        if args and args[0] is not None:
            # Mutated cache state is not authority when publication failed,
            # including the first write when no snapshot exists yet.
            self._reload_required = True
            self.revision = None
        if self.connection is not None:
            self.connection.close()
            self.connection = None
        self.thread_lock.release()


_hosts: dict[str | None, tuple[threading.Event, threading.Thread, list[Any]]] = {}
_hosts_lock = threading.Lock()


def ensure_host_worker() -> None:
    """No read/resolve/initialization on the caller's tool-deadline path."""
    if multiprocessing.parent_process() is not None:
        return
    path = os.environ.get("DATASET_RAG_STORE_PATH") or os.environ.get(
        "XCAGI_DATASET_RAG_STORE_PATH"
    )
    with _hosts_lock:
        if path in _hosts and _hosts[path][1].is_alive():
            return
        stop = threading.Event()
        holder: list[Any] = []

        def consume():
            from app.application.dataset_rag_app_service import DatasetRagApplicationService

            service = DatasetRagApplicationService(
                storage_path=path, rebuild_workers_enabled=False, rebuild_queue_only=True
            )
            holder.append(service)
            service._rebuild_workers_enabled = True
            while not stop.is_set():
                try:
                    service._schedule_rebuild_jobs()
                except (OSError, sqlite3.Error):
                    pass  # Durable work stays queued for the next poll/restart.
                stop.wait(0.1)

        thread = threading.Thread(target=consume, name="dataset-rebuild-host", daemon=True)
        _hosts[path] = (stop, thread, holder)
        thread.start()


def stop_host_workers() -> bool:
    """Fence late writes before teardown; report any still-running host work."""
    with _hosts_lock:
        hosts = list(_hosts.values())
        _hosts.clear()
    clean = True
    for stop, thread, holder in hosts:
        stop.set()
        thread.join(2)
        clean &= not thread.is_alive()
        for service in holder:
            service._rebuild_shutdown = True
            with service._lock:
                for state in service._datasets.values():
                    for job in state.rebuild_jobs.values():
                        if job.status == "running" and job.worker_id == service._rebuild_owner:
                            job.status, job.worker_id = "queued", ""
                service._persist_locked()
            for worker in list(service._rebuild_threads):
                worker.join(1)
                clean &= not worker.is_alive()
    return clean

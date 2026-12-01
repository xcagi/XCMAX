"""Dispatch-side ports shared by verified outbox and result reconciliation."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

import httpx

from app.domain.shared_services.conversation.ports_common import (
    JsonObject,
    OutboxWriter,
    ParaRequest,
    ResultUpdater,
)


@dataclass(frozen=True)
class ParaPorts:
    client: Callable[[], httpx.Client]
    api_url: Callable[[], str]
    token: Callable[[httpx.Client, str], str]
    request: ParaRequest


@dataclass(frozen=True)
class MessageSyncPorts:
    api_url: Callable[[], str]
    reconcile_dispatch: Callable[[JsonObject], JsonObject]
    dispatch_reply: Callable[[JsonObject], str]
    task_reply: Callable[[JsonObject], str]
    fetch_task: Callable[[str], JsonObject | None]
    direct_reply: Callable[[str], str]
    refresh: Callable[[JsonObject, JsonObject], bool]
    upsert_result: ResultUpdater
    write_rows: Callable[[list[JsonObject]], None]


__all__ = ["MessageSyncPorts", "OutboxWriter", "ParaPorts", "ResultUpdater"]

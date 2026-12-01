"""Transport-neutral callbacks and JSON shapes for retired-chat adapters."""

from __future__ import annotations

import subprocess
from collections.abc import Callable
from typing import Any, Protocol

import httpx

JsonObject = dict[str, Any]
CliResult = tuple[int | None, str, str, str]
CliRunner = Callable[..., subprocess.CompletedProcess[str]]
IdleRunner = Callable[[list[str], str, float, float], CliResult]


class GitCall(Protocol):
    def __call__(
        self, cwd: str, *args: str, timeout: float = 60.0
    ) -> subprocess.CompletedProcess[str]: ...


class ParaRequest(Protocol):
    def __call__(
        self,
        client: httpx.Client,
        api_url: str,
        token: str,
        method: str,
        path: str,
        *,
        json_body: JsonObject | None = None,
    ) -> JsonObject: ...


class OutboxWriter(Protocol):
    def __call__(
        self, request: JsonObject, *, status: str, accepted: bool, reason: str
    ) -> JsonObject: ...


class ResultUpdater(Protocol):
    def __call__(
        self, *, user_id: int, dispatch_row: JsonObject, task: JsonObject, rows: list[JsonObject]
    ) -> bool: ...

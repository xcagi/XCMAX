"""A caller budget for the existing source clients; no worker or retry loop."""

from __future__ import annotations

import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar

from app.infrastructure.document_parsing.errors import DocumentSourceError

_budget: ContextVar[tuple[float, Callable[[], bool], Callable[[], bool] | None] | None] = (
    ContextVar("document_source_request_budget", default=None)
)


def request_timeout(default: float) -> float:
    budget = _budget.get()
    if budget is None:
        return default
    remaining = budget[0] - time.monotonic()
    if budget[1]() or remaining <= 0:
        raise DocumentSourceError("source observation stopped or deadline exceeded")
    return min(default, remaining)


def assert_source_write_allowed() -> None:
    request_timeout(15)
    budget = _budget.get()
    if budget is not None and budget[2] is not None and not budget[2]():
        raise DocumentSourceError("source observation lease expired")


@contextmanager
def source_request_budget(
    *, seconds: float, stopped: Callable[[], bool], write_allowed: Callable[[], bool] | None = None
) -> Iterator[None]:
    token = _budget.set((time.monotonic() + seconds, stopped, write_allowed))
    try:
        yield
    finally:
        _budget.reset(token)

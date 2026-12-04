"""Execution selection, coroutine ownership and mainline response adaptation."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, Protocol, TypeVar

from app.utils.operational_errors import BOUNDARY_ERRORS, RECOVERABLE_ERRORS

from .protocols import (
    AwaitTimeout,
    ChatBackends,
    ChatBody,
    ChatResponses,
    ChatTrace,
    ChatTurn,
    Context,
    Payload,
    ReplyFormatter,
)

T = TypeVar("T")

# Context is copied into asyncio tasks and to_thread; the receipt is shared.
observed_chat_run: ContextVar[dict[str, str] | None] = ContextVar("observed_chat_run", default=None)


def publish_admitted_chat_run(run_id: str, turn_id: str) -> None:
    receipt = observed_chat_run.get()
    if receipt is not None and receipt.get("turn_id") == turn_id:
        receipt.setdefault("run_id", run_id)


class MainlineService(Protocol):
    def process_chat(
        self,
        *,
        user_id: str,
        message: str,
        context: Context,
        source: str | None,
        file_context: Context,
    ) -> Any: ...


async def await_with_timeout(awaitable: Awaitable[T], *, timeout: float) -> T:
    """Own and consume the task even when the timeout boundary raises early."""
    task = asyncio.ensure_future(awaitable)
    try:
        return await asyncio.wait_for(task, timeout=timeout)
    except BOUNDARY_ERRORS + (asyncio.CancelledError,):
        if not task.done():
            task.cancel()
        try:
            await task
        except BOUNDARY_ERRORS + (asyncio.CancelledError,):
            pass
        raise


@dataclass(frozen=True)
class ChatTurnExecutor:
    """Observe one mainline turn without creating a compatibility execution ledger."""

    backends: ChatBackends
    responses: ChatResponses
    trace: ChatTrace
    await_timeout: AwaitTimeout

    async def execute(self, turn: ChatTurn, *, timeout: float) -> Payload:
        context = turn.planner_context()
        receipt: dict[str, str] = {}
        if turn_id := context.get("turn_id"):
            receipt["turn_id"] = str(turn_id)
        token = observed_chat_run.set(receipt)
        try:
            call = self.backends.mainline(turn.body, context, kitten_extra=turn.kitten_extra)
            payload = await self.await_timeout(call, timeout=timeout)
            if payload.get("run_id") or payload.get("agent_run_id"):
                return payload
            return self.trace.attach(
                payload,
                turn.body,
                message=turn.message,
                runtime_context=context,
                channel=turn.channel + "_mainline",
            )
        except TimeoutError:
            return {**self.responses.timeout(timeout), **receipt, "observation_timeout": True}
        except RECOVERABLE_ERRORS as exc:
            raise self.responses.http_error(exc) from exc
        finally:
            observed_chat_run.reset(token)


def merge_kitten_attachments(payload: Payload, kitten_extra: Payload | None) -> Payload:
    if not kitten_extra:
        return payload
    enriched = dict(payload)
    data = enriched.get("data") if isinstance(enriched.get("data"), dict) else {}
    enriched["data"] = {
        **dict(data or {}),
        **{k: v for k, v in kitten_extra.items() if v is not None},
    }
    return enriched


def resolve_file_context(runtime_context: Context) -> Context:
    file_context = runtime_context.get("file_context")
    if not isinstance(file_context, dict):
        file_context = runtime_context.get("file_analysis")
    return file_context if isinstance(file_context, dict) else {}


async def execute_mainline(
    service: MainlineService,
    body: ChatBody,
    runtime_context: Context,
    *,
    message: str | None,
    kitten_extra: Payload | None,
    reply: ReplyFormatter,
    merge_attachments: Callable[[Payload, Payload | None], Payload],
) -> Payload:
    file_context = resolve_file_context(runtime_context)
    payload = await asyncio.to_thread(
        service.process_chat,
        user_id=str(body.user_id or "default"),
        message=str(message if message is not None else getattr(body, "message", "") or ""),
        context=dict(runtime_context or {}),
        source=body.source,
        file_context=file_context,
    )
    if not isinstance(payload, dict):
        payload = reply(str(payload))
    return merge_attachments(payload, kitten_extra)

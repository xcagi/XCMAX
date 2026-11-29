"""Shared turn execution for JSON and batch planner compatibility chat."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from app.application.planner_compat.protocols import (
    AwaitTimeout,
    ChatBackends,
    ChatResponses,
    ChatTrace,
    ChatTurn,
    Payload,
)
from app.application.planner_compat.runtime import observed_chat_run
from app.application.planner_compat.tracing import TurnTrace
from app.utils.operational_errors import RECOVERABLE_ERRORS

if TYPE_CHECKING:
    from fastapi import Request

    from app.application.planner_compat_service import (
        XcagiCompatChatBatchBody,
        XcagiCompatChatBody,
    )


@dataclass(frozen=True)
class ChatTurnExecutor:
    backends: ChatBackends
    responses: ChatResponses
    trace: ChatTrace
    await_timeout: AwaitTimeout

    async def execute(self, turn: ChatTurn, *, timeout: float) -> Payload:
        trace = TurnTrace(turn, turn.planner_context(), self.trace)
        receipt: dict[str, str] = {}
        if turn_id := trace.context.get("turn_id"):
            receipt["turn_id"] = str(turn_id)
        token = observed_chat_run.set(receipt)
        try:
            call = self.backends.mainline(turn.body, trace.context, kitten_extra=turn.kitten_extra)
            payload = await self.await_timeout(call, timeout=timeout)
            if payload.get("run_id") or payload.get("agent_run_id"):
                return payload
            return trace.attach(payload, mainline=True)
        except TimeoutError:
            return {**self.responses.timeout(timeout), **receipt, "observation_timeout": True}
        except RECOVERABLE_ERRORS as exc:
            raise self.responses.http_error(exc) from exc
        finally:
            observed_chat_run.reset(token)


async def execute_compat_chat(request: Request, body: XcagiCompatChatBody) -> Payload:
    """Retain direct executor imports while the public service owns composition."""
    from app.application.planner_compat_service import execute_compat_chat as execute

    return await execute(request, body)


async def execute_compat_chat_batch(request: Request, body: XcagiCompatChatBatchBody) -> Payload:
    from app.application.planner_compat_service import execute_compat_chat_batch as execute

    return await execute(request, body)

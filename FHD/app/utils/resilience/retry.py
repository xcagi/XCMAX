"""Tenacity retry glue; operational catches never grant side-effect replay."""

from __future__ import annotations

import inspect
import logging
import math
import time
from contextvars import ContextVar
from email.utils import parsedate_to_datetime
from functools import wraps

import httpx
from tenacity import (
    RetryCallState,
    retry,
    retry_if_exception,
    stop_after_attempt,
    stop_before_delay,
    wait_random_exponential,
)

from app.utils.operational_errors import RECOVERABLE_ERRORS, operational_failure_category

logger = logging.getLogger(__name__)
_RETRY_OWNER: ContextVar[bool] = ContextVar("resilience_retry_owner", default=False)


def retry_after_seconds(value: str | None, *, now: float | None = None) -> float | None:
    """Parse the server's minimum delay without shortening it to a local cap."""
    if not value:
        return None
    try:
        delay = float(value)
    except ValueError:
        try:
            delay = parsedate_to_datetime(value).timestamp() - (time.time() if now is None else now)
        except (TypeError, ValueError, OverflowError, OSError):
            return None
        delay = max(0.0, delay)
    return delay if math.isfinite(delay) and delay >= 0 else None


def retry_on_exception(
    max_attempts: int = 3,
    initial_wait: float = 1.0,
    max_wait: float = 30.0,
    multiplier: float = 2.0,
    exceptions: tuple[type[Exception], ...] = RECOVERABLE_ERRORS,
    *,
    replay_safe: bool = False,
    max_elapsed: float = 60.0,
):
    """Bound one retry owner; audited reads may explicitly permit safe replay.

    Without that contract only connection establishment/pool failures retry.
    Read timeouts and generic connection errors may follow a committed write.
    Nested decorators consume the outer owner's attempts instead of multiplying
    them. Persistent Agent budgets remain owned by the original SQL run.
    """
    if type(max_attempts) is not int or max_attempts < 1:
        raise ValueError("max_attempts must be a positive integer")
    if (
        any(
            not math.isfinite(value) or value < 0 for value in (initial_wait, max_wait, max_elapsed)
        )
        or max_elapsed == 0
        or max_wait < initial_wait
        or not math.isfinite(multiplier)
        or multiplier < 1
    ):
        raise ValueError("retry timing must be finite and bounded")
    backoff = wait_random_exponential(multiplier=initial_wait, exp_base=multiplier, max=max_wait)

    def retryable(error: BaseException) -> bool:
        return (
            isinstance(error, exceptions)
            and operational_failure_category(error) == "transient"
            and (
                replay_safe
                or isinstance(
                    error,
                    (
                        ConnectionRefusedError,
                        httpx.ConnectError,
                        httpx.ConnectTimeout,
                        httpx.PoolTimeout,
                    ),
                )
            )
        )

    def wait(state: RetryCallState) -> float:
        error = state.outcome.exception() if state.outcome else None
        headers = getattr(getattr(error, "response", None), "headers", {})
        return max(backoff(state), retry_after_seconds(headers.get("retry-after")) or 0.0)

    def log_retry(state: RetryCallState) -> None:
        error = state.outcome.exception() if state.outcome else None
        logger.warning(
            "Operational retry after %s, attempt %s", type(error).__name__, state.attempt_number
        )

    def decorate(func):
        attempt = retry(
            stop=stop_after_attempt(max_attempts) | stop_before_delay(max_elapsed),
            wait=wait,
            retry=retry_if_exception(retryable),
            before_sleep=log_retry,
            reraise=True,
        )(func)

        @wraps(func)
        def sync(*args, **kwargs):
            if _RETRY_OWNER.get():
                return func(*args, **kwargs)
            token = _RETRY_OWNER.set(True)
            try:
                return attempt(*args, **kwargs)
            finally:
                _RETRY_OWNER.reset(token)

        @wraps(func)
        async def asynchronous(*args, **kwargs):
            if _RETRY_OWNER.get():
                return await func(*args, **kwargs)
            token = _RETRY_OWNER.set(True)
            try:
                return await attempt(*args, **kwargs)
            finally:
                _RETRY_OWNER.reset(token)

        wrapper = asynchronous if inspect.iscoroutinefunction(func) else sync
        wrapper.retry_with = attempt.retry_with  # type: ignore[attr-defined]
        return wrapper

    return decorate


def retry_ai_service(max_attempts: int = 3, initial_wait: float = 1.0, max_wait: float = 30.0):
    """Model invocations retry only when the connection was never established."""
    return retry_on_exception(
        max_attempts=max_attempts, initial_wait=initial_wait, max_wait=max_wait
    )


def retry_network_operation(
    max_attempts: int = 3,
    initial_wait: float = 0.5,
    max_wait: float = 10.0,
    *,
    replay_safe: bool = False,
):
    return retry_on_exception(
        max_attempts=max_attempts,
        initial_wait=initial_wait,
        max_wait=max_wait,
        replay_safe=replay_safe,
    )

"""Retry hints are minimum delays, never extensions of an owner's deadline."""

import asyncio
from email.utils import formatdate

import httpx
import pytest

from app.infrastructure.llm.retry_policy import (
    model_failure_details,
    retry_after_seconds,
    retry_delay,
)
from app.utils.resilience.retry import retry_ai_service, retry_on_exception


def test_retry_after_seconds_and_http_date_are_not_clamped_to_backoff_cap():
    assert retry_delay(1, "180") >= 180
    assert retry_delay(3, formatdate(1180, usegmt=True), now=1000) >= 180
    assert retry_after_seconds(formatdate(900, usegmt=True), now=1000) == 0


@pytest.mark.parametrize("hint", [None, "", "-1", "nan", "inf", "invalid-date"])
def test_invalid_retry_hint_uses_finite_exponential_backoff(hint):
    assert retry_after_seconds(hint) is None
    first, second, last = retry_delay(1, hint), retry_delay(2, hint), retry_delay(100000, hint)
    assert 0.25 <= first <= 0.5
    assert 0.5 <= second <= 0.75
    assert last == 5


@pytest.mark.parametrize(
    "error_type", [httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout]
)
@pytest.mark.parametrize("output_started", [False, True])
def test_model_recovery_requires_no_dispatch_and_no_output(error_type, output_started):
    details = model_failure_details(
        error_type("private-model-credential"),
        stage="model",
        attempt=2,
        elapsed_ms=3,
        output_started=output_started,
    )
    assert details["retryable"] is (not output_started)
    assert details["recovery_action"] == ("reconcile" if output_started else "retry")
    assert details["outcome"] == ("unknown" if output_started else "not_started")
    assert "private-model-credential" not in str(details)


@pytest.mark.parametrize("status", [429, 500, 503])
def test_http_status_alone_does_not_authorize_model_redispatch(status):
    response = httpx.Response(status, request=httpx.Request("POST", "https://model.invalid/v1"))
    details = model_failure_details(
        httpx.HTTPStatusError(
            "private-upstream-response", request=response.request, response=response
        ),
        stage="model",
        attempt=1,
        elapsed_ms=5,
    )
    assert details["retryable"] is False
    assert details["outcome"] == "unknown"
    assert details["recovery_action"] == "reconcile"
    assert "private-upstream-response" not in str(details)


@pytest.mark.parametrize(
    "error",
    [
        RuntimeError("private defect"),
        PermissionError("denied"),
        ValueError("bad input"),
        TimeoutError("response lost"),
        httpx.ReadTimeout("response lost"),
    ],
)
def test_default_decorator_never_replays_unknown_or_permanent_failure(error):
    calls = []

    @retry_ai_service(initial_wait=0, max_wait=0)
    def operation():
        calls.append(True)
        raise error

    with pytest.raises(type(error)):
        operation()
    assert calls == [True]


def test_nested_retry_owners_share_outer_attempt_budget_and_redact_logs(caplog):
    calls = []

    @retry_on_exception(max_attempts=5, initial_wait=0, max_wait=0)
    def inner():
        calls.append(True)
        raise httpx.ConnectError("password=private-root-cause")

    @retry_on_exception(max_attempts=2, initial_wait=0, max_wait=0)
    def outer():
        return inner()

    with pytest.raises(httpx.ConnectError):
        outer()
    assert len(calls) == 2
    assert "private-root-cause" not in caplog.text
    # The owner context must be released after failure.
    with pytest.raises(httpx.ConnectError):
        inner()
    assert len(calls) == 7


def test_retry_after_exceeding_remaining_budget_does_not_sleep_or_dispatch_again(monkeypatch):
    calls, sleeps = [], []
    monkeypatch.setattr("tenacity.nap.time.sleep", lambda duration: sleeps.append(duration))

    @retry_on_exception(replay_safe=True, max_elapsed=1, initial_wait=0, max_wait=0)
    def read():
        calls.append(True)
        response = httpx.Response(
            429,
            headers={"Retry-After": "120"},
            request=httpx.Request("GET", "https://example.test/"),
        )
        raise httpx.HTTPStatusError("rate limited", request=response.request, response=response)

    with pytest.raises(httpx.HTTPStatusError):
        read()
    assert calls == [True] and sleeps == []


def test_explicit_safe_read_honors_retry_after_and_keeps_tenacity_jitter(monkeypatch):
    calls, sleeps = [], []
    monkeypatch.setattr("tenacity.nap.time.sleep", lambda duration: sleeps.append(duration))
    monkeypatch.setattr("tenacity.wait.random.uniform", lambda low, high: high / 2)

    @retry_on_exception(replay_safe=True, max_attempts=3, initial_wait=1, max_wait=5)
    def read():
        calls.append(True)
        if len(calls) == 1:
            response = httpx.Response(
                429,
                headers={"Retry-After": "3"},
                request=httpx.Request("GET", "https://example.test/"),
            )
            raise httpx.HTTPStatusError("rate limited", request=response.request, response=response)
        if len(calls) == 2:
            raise httpx.ConnectError("temporarily unavailable")
        return "original read"

    assert read() == "original read"
    assert sleeps == [3, 1]


@pytest.mark.asyncio
async def test_async_nested_retry_and_cancellation_preserve_one_owner():
    calls = []

    @retry_on_exception(max_attempts=4, initial_wait=0, max_wait=0)
    async def inner():
        calls.append(True)
        raise httpx.ConnectTimeout("not sent")

    @retry_on_exception(max_attempts=2, initial_wait=0, max_wait=0)
    async def outer():
        return await inner()

    with pytest.raises(httpx.ConnectTimeout):
        await outer()
    assert len(calls) == 2

    @retry_on_exception(initial_wait=0, max_wait=0)
    async def cancelled():
        calls.append(True)
        raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await cancelled()
    assert len(calls) == 3

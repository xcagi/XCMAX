"""Retry hints are minimum delays, never extensions of an owner's deadline."""

from email.utils import formatdate

import httpx
import pytest

from app.infrastructure.llm.retry_policy import (
    model_failure_details,
    retry_after_seconds,
    retry_delay,
)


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

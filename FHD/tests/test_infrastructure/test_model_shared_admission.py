"""Redis failures and expired worker leases cannot authorize duplicate model work."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import Mock

import fakeredis
import httpx
import pytest
from redis.client import Pipeline
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import WatchError

from app.infrastructure.llm import model_admission as admission
from app.utils.resilience import rate_limiter


@pytest.fixture
def shared(monkeypatch):
    server = fakeredis.FakeServer()
    client = fakeredis.FakeRedis(server=server, decode_responses=True)
    clock = [100]
    monkeypatch.setattr(Pipeline, "time", lambda _self: (clock[0], 0))
    monkeypatch.setattr(rate_limiter, "_get_redis_client", lambda: client)
    monkeypatch.setenv("XCAGI_MODEL_BREAKER_THRESHOLD", "1")
    monkeypatch.setenv("XCAGI_MODEL_BREAKER_COOLDOWN", "10")
    monkeypatch.setenv("XCAGI_MODEL_MAX_INFLIGHT", "4")
    monkeypatch.setenv("XCAGI_MODEL_MAX_INFLIGHT_PER_MODEL", "4")
    monkeypatch.setenv("XCAGI_MODEL_MAX_INFLIGHT_PER_ACTOR", "3")
    yield client, clock
    client.close()


def provider():
    return SimpleNamespace(provider_id="gateway", model_name="deployment")


def fail():
    with pytest.raises(httpx.ConnectError):
        with admission.model_call_slot(provider()):
            raise httpx.ConnectError("no original response")


def assert_open():
    with pytest.raises(admission.ModelCircuitOpenError):
        with admission.model_call_slot(provider()):
            pytest.fail("No provider call is permitted while the shared circuit is open")


def test_new_worker_observes_original_circuit_without_local_state(shared, monkeypatch):
    fail()
    monkeypatch.setattr(admission, "_MODEL_BREAKERS", {})
    assert_open()
    with admission.model_rate_limit_scope({"tenant_id": "other", "actor_id": "owner"}):
        with admission.model_call_slot(provider()):
            pass
    assert_open()


def test_first_admitted_request_failure_fences_other_earlier_success(shared):
    first, second = admission.model_call_slot(provider()), admission.model_call_slot(provider())
    first.__enter__()
    second.__enter__()
    error = httpx.ConnectError("lost first response")
    assert first.__exit__(type(error), error, None) is False
    second.__exit__(None, None, None)
    assert_open()


def test_crashed_probe_lease_expires_without_accepting_its_late_failure(shared):
    _, clock = shared
    fail()
    clock[0] += 11
    lost = admission.model_call_slot(provider())
    lost.__enter__()
    assert_open()
    clock[0] += 661
    with admission.model_call_slot(provider()):
        pass
    error = httpx.ConnectError("late original probe")
    assert lost.__exit__(type(error), error, None) is False
    with admission.model_call_slot(provider()):
        pass


def test_distributed_backend_outage_refuses_before_provider_io(monkeypatch):
    monkeypatch.setattr(rate_limiter, "_get_redis_client", lambda: None)
    monkeypatch.setattr(admission, "distributed_rate_limit_required", lambda: True)
    with pytest.raises(rate_limiter.RateLimitBackendError):
        with admission.model_call_slot(provider()):
            pytest.fail("A missing required shared backend is not an in-memory downgrade")


def test_redis_contention_is_bounded_without_provider_io(shared, monkeypatch):
    attempts = Mock(side_effect=WatchError("concurrent transaction"))
    monkeypatch.setattr(Pipeline, "execute", attempts)
    with pytest.raises(rate_limiter.RateLimitBackendError):
        with admission.model_call_slot(provider()):
            pytest.fail("Exhausted admission retries cannot call a provider")
    assert attempts.call_count == 8


def test_release_outage_preserves_original_result_and_expires_capacity(shared, monkeypatch):
    client, clock = shared
    execute = Pipeline.execute
    with admission.model_call_slot(provider()):
        monkeypatch.setattr(Pipeline, "execute", Mock(side_effect=RedisConnectionError("offline")))
    monkeypatch.setattr(Pipeline, "execute", execute)
    global_key = "xcagi:{model-admission}:global"
    assert client.zcard(global_key) == 1
    clock[0] += 661
    with admission.model_call_slot(provider()):
        assert client.zcard(global_key) == 1
    assert client.zcard(global_key) == 0


def test_redis_client_retries_failed_initialization_with_bounded_transport(monkeypatch):
    import redis

    now = [100.0]
    monkeypatch.setattr(rate_limiter.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(rate_limiter, "_redis_client", None)
    monkeypatch.setattr(rate_limiter, "_redis_init_attempted", False)
    monkeypatch.setattr(rate_limiter, "redis_url_from_env", lambda: "redis://localhost/0")
    failed, ready = Mock(), Mock()
    failed.ping.side_effect = RedisConnectionError("offline")
    factory = Mock(side_effect=[failed, ready])
    monkeypatch.setattr(redis, "from_url", factory)
    assert rate_limiter._get_redis_client() is None
    assert rate_limiter._get_redis_client() is None
    assert factory.call_count == 1
    now[0] += 5
    assert rate_limiter._get_redis_client() is ready
    assert factory.call_count == 2
    assert factory.call_args.kwargs["socket_connect_timeout"] == 1
    assert factory.call_args.kwargs["socket_timeout"] == 1


def test_active_long_probe_renews_original_lease_instead_of_releasing_capacity(shared, monkeypatch):
    import time

    client, clock = shared
    monkeypatch.setattr(admission, "_MODEL_LEASE_RENEW_SECONDS", 0.01)
    fail()
    clock[0] += 11
    with admission.model_call_slot(provider()):
        original_expiry = client.zrange("xcagi:{model-admission}:global", 0, -1, withscores=True)[
            0
        ][1]
        clock[0] += 500
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            expiry = client.zrange("xcagi:{model-admission}:global", 0, -1, withscores=True)[0][1]
            if expiry > original_expiry:
                break
            time.sleep(0.01)
        assert expiry == clock[0] + admission._MODEL_LEASE_SECONDS
        clock[0] += 500
        assert clock[0] > original_expiry
        assert_open()
    assert client.zcard("xcagi:{model-admission}:global") == 0
    with admission.model_call_slot(provider()):
        pass


def test_uncertain_renewal_cannot_publish_healthy_circuit(shared, monkeypatch):
    import json
    import threading

    client, clock = shared
    monkeypatch.setattr(admission, "_MODEL_LEASE_RENEW_SECONDS", 0.01)
    fail()
    clock[0] += 11
    execute = Pipeline.execute
    observed = threading.Event()

    def fail_renewal(pipe, *args, **kwargs):
        if threading.current_thread().name == "xcagi-model-lease":
            observed.set()
            raise RedisConnectionError("renewal cannot be confirmed")
        return execute(pipe, *args, **kwargs)

    monkeypatch.setattr(Pipeline, "execute", fail_renewal)
    with admission.model_call_slot(provider()):
        assert observed.wait(timeout=2)
    states = [json.loads(client.get(key)) for key in client.scan_iter("*circuit:*")]
    assert len(states) == 1 and states[0]["failures"] == 1
    assert "probe_token" not in states[0]

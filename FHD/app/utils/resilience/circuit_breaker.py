"""
熔断器实现

防止级联失败的熔断器模式实现。
"""

import logging
import threading
import time
from collections.abc import Callable
from enum import Enum
from functools import wraps
from typing import Any

from app.utils.operational_errors import RECOVERABLE_ERRORS

logger = logging.getLogger(__name__)

_circuit_breakers: dict[str, "CircuitBreaker"] = {}
_breakers_lock = threading.RLock()


class CircuitState(Enum):
    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"


class CircuitBreaker:
    """
    熔断器实现

    状态机:
    - CLOSED: 正常状态，请求通过，失败计数
    - OPEN: 熔断状态，请求被拒绝，快速失败
    - HALF_OPEN: 半开状态，允许试探性请求
    """

    def __init__(
        self,
        name: str,
        failure_threshold: int = 10,
        recovery_timeout: float = 30.0,
        half_open_max_calls: int = 1,
        expected_exceptions: tuple = (Exception,),
    ):
        self.name = name
        self.failure_threshold = failure_threshold
        self.recovery_timeout = recovery_timeout
        self.half_open_max_calls = half_open_max_calls
        self.expected_exceptions = expected_exceptions

        self._state = CircuitState.CLOSED
        self._failure_count = 0
        self._last_failure_time: float | None = None
        self._half_open_calls = 0
        self._half_open_in_flight = 0
        self._generation = 0
        self._lock = threading.RLock()
        self._call_count = 0
        self._success_count = 0
        self._failure_count_total = 0

    @property
    def state(self) -> CircuitState:
        with self._lock:
            if self._state == CircuitState.OPEN:
                if self._should_attempt_reset():
                    self._state = CircuitState.HALF_OPEN
                    self._half_open_calls = 0
                    self._half_open_in_flight = 0
                    self._generation += 1
            return self._state

    @property
    def state_value(self) -> int:
        state_map = {CircuitState.CLOSED: 0, CircuitState.HALF_OPEN: 1, CircuitState.OPEN: 2}
        return state_map.get(self.state, 0)

    def _should_attempt_reset(self) -> bool:
        if self._last_failure_time is None:
            return True
        return (time.monotonic() - self._last_failure_time) >= self.recovery_timeout

    def _update_metrics(self, *, failure_delta: int = 0):
        try:
            from app.utils.metrics import circuit_breaker_failures_total, circuit_breaker_state

            state_value = {CircuitState.CLOSED: 0, CircuitState.HALF_OPEN: 1, CircuitState.OPEN: 2}[
                self._state
            ]
            circuit_breaker_state.labels(name=self.name).set(state_value)
            if failure_delta:
                circuit_breaker_failures_total.labels(
                    name=self.name, circuit_state=self._state.value
                ).inc(failure_delta)
        except RECOVERABLE_ERRORS:
            pass

    def _record_success(self, generation: int):
        with self._lock:
            self._success_count += 1
            if generation != self._generation:
                return
            if self._state == CircuitState.HALF_OPEN:
                self._half_open_calls += 1
                if self._half_open_calls >= self.half_open_max_calls:
                    logger.info("Circuit %s: Resetting to CLOSED", self.name)
                    self._state = CircuitState.CLOSED
                    self._generation += 1
                    self._half_open_in_flight = 0
                    self._failure_count = 0
                    self._update_metrics()
            elif self._state == CircuitState.CLOSED:
                self._failure_count = 0

    def _record_failure(self, generation: int):
        with self._lock:
            self._failure_count_total += 1
            if generation != self._generation:
                self._update_metrics(failure_delta=1)
                return
            self._failure_count += 1
            self._last_failure_time = time.monotonic()

            if self._state == CircuitState.HALF_OPEN:
                logger.warning("Circuit %s: Failure in HALF_OPEN, opening", self.name)
                self._state = CircuitState.OPEN
                self._generation += 1
                self._half_open_in_flight = 0

            elif self._state == CircuitState.CLOSED:
                if self._failure_count >= self.failure_threshold:
                    logger.warning("Circuit %s: Failure threshold reached, opening", self.name)
                    self._state = CircuitState.OPEN
                    self._generation += 1
            self._update_metrics(failure_delta=1)

    def call(self, func: Callable, *args, **kwargs) -> Any:
        """
        通过熔断器调用函数
        """
        with self._lock:
            self._call_count += 1
            state = self.state
            if state == CircuitState.OPEN or (
                state == CircuitState.HALF_OPEN
                and self._half_open_calls + self._half_open_in_flight >= self.half_open_max_calls
            ):
                raise CircuitBreakerOpen(f"Circuit {self.name} is {state.value}")
            generation = self._generation
            probe = state == CircuitState.HALF_OPEN
            if probe:
                self._half_open_in_flight += 1
        try:
            result = func(*args, **kwargs)
            self._record_success(generation)
            return result
        except self.expected_exceptions:
            self._record_failure(generation)
            raise
        finally:
            # Non-operational exceptions and cancellation release admission too,
            # but a late call cannot release or settle a newer generation's probe.
            with self._lock:
                if probe and generation == self._generation:
                    self._half_open_in_flight -= 1

    def __call__(self, func: Callable) -> Callable:
        @wraps(func)
        def wrapper(*args, **kwargs):
            return self.call(func, *args, **kwargs)

        return wrapper

    def get_stats(self) -> dict:
        """获取熔断器统计信息"""
        with self._lock:
            return {
                "name": self.name,
                "state": self._state.value,
                "call_count": self._call_count,
                "success_count": self._success_count,
                "failure_count": self._failure_count_total,
                "failure_rate": self._failure_count_total / max(self._call_count, 1),
            }


class CircuitBreakerOpen(Exception):
    """熔断器开启异常"""

    pass


def get_circuit_breaker(
    name: str,
    failure_threshold: int = 10,
    recovery_timeout: float = 30.0,
    half_open_max_calls: int = 1,
) -> CircuitBreaker:
    """获取或创建命名熔断器"""
    with _breakers_lock:
        if name not in _circuit_breakers:
            _circuit_breakers[name] = CircuitBreaker(
                name=name,
                failure_threshold=failure_threshold,
                recovery_timeout=recovery_timeout,
                half_open_max_calls=half_open_max_calls,
            )
        return _circuit_breakers[name]


def circuit_breaker(
    name: str,
    failure_threshold: int = 10,
    recovery_timeout: float = 30.0,
    half_open_max_calls: int = 1,
):
    """熔断器装饰器"""

    def decorator(func: Callable) -> Callable:
        cb = get_circuit_breaker(name, failure_threshold, recovery_timeout, half_open_max_calls)

        @wraps(func)
        def wrapper(*args, **kwargs):
            return cb.call(func, *args, **kwargs)

        return wrapper

    return decorator


def get_all_circuit_breakers() -> dict[str, CircuitBreaker]:
    """获取所有熔断器实例"""
    with _breakers_lock:
        return dict(_circuit_breakers)

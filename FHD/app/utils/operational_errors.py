"""Narrow exception tuples for non-boundary catch sites.

Route-level catch-all lives in ``app.middleware.error_handler``; inner code should
only handle operational failures and let unexpected errors propagate.

Type, attribute, lookup and arithmetic failures, and unclassified ``RuntimeError``,
are not recoverable. They must reach the HTTP boundary as 500s; a caller that handles a
known domain failure must name that exception explicitly at its boundary.
"""

from __future__ import annotations

import errno
import json
import sqlite3

_operational_extra: tuple[type[Exception], ...] = ()
try:
    from sqlalchemy.exc import OperationalError as SQLAlchemyOperationalError

    _operational_extra = (SQLAlchemyOperationalError,)
except ImportError:
    pass

_httpx_extra: tuple[type[Exception], ...] = ()
try:
    import httpx

    _httpx_extra = (httpx.HTTPError, httpx.TransportError)
except ImportError:
    pass

# aiohttp（edge-tts / 语音上游 WebSocket）的异常不继承内建 OSError/ConnectionError，
# 也不在 httpx 族里；不显式纳入时，握手 403 或超时会穿透到 HTTP 边界变成 500。
_aiohttp_extra: tuple[type[Exception], ...] = ()
try:
    import aiohttp

    _aiohttp_extra = (aiohttp.ClientError, aiohttp.ClientConnectionError)
except ImportError:
    pass

# redis-py 的连接/超时错误继承自 ``redis.exceptions.RedisError(Exception)``，
# 而非内建 ``ConnectionError``/``TimeoutError``（OSError 族），因此必须显式纳入，
# 否则 redis 宕机时所有 ``except RECOVERABLE_ERRORS`` 探针都会 500。
_redis_extra: tuple[type[Exception], ...] = ()
try:
    from redis.exceptions import ConnectionError as _RedisConnectionError
    from redis.exceptions import RedisError as _RedisError
    from redis.exceptions import TimeoutError as _RedisTimeoutError

    _redis_extra = (_RedisConnectionError, _RedisTimeoutError, _RedisError)
except ImportError:
    pass

# L2: infrastructure transient failures (IO, network, external deps)
INFRA_TRANSIENT: tuple[type[Exception], ...] = (
    OSError,
    sqlite3.DatabaseError,
    ConnectionError,
    TimeoutError,
    ImportError,
    *_operational_extra,
    *_httpx_extra,
    *_aiohttp_extra,
    *_redis_extra,
)

# L2: data shape / parsing failures (often map to 400/422)
DATA_SHAPE: tuple[type[Exception], ...] = (
    ValueError,
    json.JSONDecodeError,
    UnicodeError,
)

# Union of recoverable operational failures (default inner catch tuple)
RECOVERABLE_ERRORS: tuple[type[Exception], ...] = INFRA_TRANSIENT + DATA_SHAPE

# Compatibility name; it must not reintroduce programming exceptions excluded
# from the active contract.
OPERATIONAL_ERRORS = RECOVERABLE_ERRORS

# Only process, request, task, adapter, and plugin-isolation boundaries may
# translate an otherwise unexpected application exception. Keeping this
# separate from RECOVERABLE_ERRORS makes every deliberate catch-all auditable.
BOUNDARY_ERRORS: tuple[type[Exception], ...] = (Exception,)


def is_database_lock_error(error: BaseException) -> bool:
    """Only SQLite busy/locked failures, including SQLAlchemy's original error.

    The catch tuples above describe operational boundaries, not retry permission.
    An OperationalError may also mean a missing table, read-only database or disk
    failure; neither its class name nor an arbitrary 'locked' substring proves
    transient contention.
    """
    if isinstance(error, _operational_extra):
        original = getattr(error, "orig", None)
        if isinstance(original, BaseException):
            error = original
    if not isinstance(error, sqlite3.OperationalError):
        return False
    code = getattr(error, "sqlite_errorcode", None)
    if type(code) is int:
        return code & 0xFF in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED}
    message = str(error).lower()
    return message in {
        "database is locked",
        "database table is locked",
        "database schema is locked",
    } or message.startswith(("database table is locked: ", "database schema is locked: "))


def operational_failure_category(error: BaseException) -> str:
    """Classify the cause without granting permission to replay an operation."""
    if isinstance(error, (TypeError, AttributeError, LookupError, ArithmeticError, RuntimeError)):
        return "programming"
    status = getattr(error, "status_code", None)
    if type(status) is not int:
        status = getattr(getattr(error, "response", None), "status_code", None)
    if isinstance(error, PermissionError) or (type(status) is int and status in {401, 403}):
        return "permission"
    if type(status) is int:
        return "transient" if status in {408, 429, 500, 502, 503, 504} else "permanent"
    if is_database_lock_error(error):
        return "transient"
    if isinstance(error, _operational_extra):
        return "transient" if getattr(error, "connection_invalidated", False) else "permanent"
    if isinstance(error, (sqlite3.DatabaseError, ImportError)):
        return "permanent"
    if isinstance(error, (ConnectionError, TimeoutError)):
        return "transient"
    if isinstance(error, OSError):
        return (
            "transient"
            if error.errno
            in {
                errno.EAGAIN,
                errno.EINTR,
                errno.ECONNABORTED,
                errno.ECONNREFUSED,
                errno.ECONNRESET,
                errno.ETIMEDOUT,
                errno.ENETDOWN,
                errno.ENETUNREACH,
                errno.EHOSTUNREACH,
                errno.EPIPE,
            }
            else "permanent"
        )
    if _httpx_extra and isinstance(
        error, (httpx.NetworkError, httpx.TimeoutException, httpx.RemoteProtocolError)
    ):
        return "transient"
    if _redis_extra and isinstance(error, (_RedisConnectionError, _RedisTimeoutError)):
        return "transient"
    if isinstance(error, DATA_SHAPE):
        return "business"
    return "unclassified"

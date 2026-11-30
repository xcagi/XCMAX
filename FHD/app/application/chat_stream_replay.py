"""按 turn 回放的聊天 SSE 事件缓冲。

生产端与 HTTP 连接解耦：生产者把事件写入按 ``tenant:owner:turn`` 绑定的
Redis Stream，连接只按游标跟随，因此跨 worker 的续传不依赖进程内状态。

- 归属：命名空间包含租户与发起者，其它主体的请求读不到同一条流。
- 单生产者：``redis-py`` 的分布式锁（``SET NX PX`` + Lua 释放）充当生产权
  租约，后台心跳续期；锁丢失即视为生产端失联。
- 连续性：事件与序号由 Stream 条目 ID 原子生成，故障切换不会重启序号；
  运行期后端不可用时显式失败，不静默切到进程内缓冲。

无 Redis 的单进程部署（桌面）退回进程内缓冲，并把事件镜像到
``<app_data_dir>/chat_stream_replay.sqlite3``；后端重启后仍能按 turn 续传，
而进程内缓冲继续承担当前进程的快速路径。
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import threading
import time
import uuid
from typing import Any

from app.utils.operational_errors import RECOVERABLE_ERRORS

REPLAY_TTL_SECONDS = int(os.environ.get("XCAGI_CHAT_STREAM_REPLAY_TTL_SECONDS", "1800"))
REPLAY_MAX_EVENTS = int(os.environ.get("XCAGI_CHAT_STREAM_REPLAY_MAX_EVENTS", "5000"))
LEASE_TTL_SECONDS = int(os.environ.get("XCAGI_CHAT_STREAM_LEASE_TTL_SECONDS", "30"))
_PREFIX = "chat_stream:replay"
_STREAM_ID = re.compile(r"^\d+-\d+$")

_lock = threading.Lock()
_events: dict[str, list[dict[str, Any]]] = {}
_status: dict[str, str] = {}
_running: set[str] = set()
_touched: dict[str, float] = {}
_leases: dict[str, Any] = {}

# SQLite 只镜像本地回放，供重启后恢复；Redis 模式下不使用。
_SQLITE_LOCK = threading.RLock()
_SQLITE_CONN: sqlite3.Connection | None = None
_SQLITE_DISABLED = False
_SQLITE_FILENAME = "chat_stream_replay.sqlite3"


class ReplayBackendUnavailable(RuntimeError):
    """回放后端不可用；调用方必须显式终止流，不得静默降级。"""


def _backend() -> tuple[Any, str, bool]:
    """返回 ``(client, prefix, configured)``；``client`` 为 None 表示不可用。"""
    from app.utils.deployment import redis_url_from_env

    configured = bool(redis_url_from_env())
    prefix = ""
    try:
        from app.utils.performance.redis_cache import get_redis_cache

        cache = get_redis_cache()
        client = getattr(cache, "_redis", None)
        prefix = str(getattr(cache, "_prefix", "") or "")
        configured = configured or client is not None
        if not configured:
            return None, prefix, False
        if not cache.is_available:
            return None, prefix, True
        return client, prefix, True
    except RECOVERABLE_ERRORS:
        return None, prefix, configured


def _require_client() -> tuple[Any, str]:
    client, prefix, configured = _backend()
    if client is None and configured:
        raise ReplayBackendUnavailable("回放后端不可用")
    return client, prefix


def scope_key(turn_id: str, owner: str, tenant: str) -> str:
    """按租户 + 发起者隔离回放命名空间；不含 session，重登不丢进行中的流。"""
    return f"{tenant or '-'}:{owner or '-'}:{turn_id}"


def _redis_keys(scoped: str, prefix: str) -> tuple[str, str, str]:
    base = f"{prefix}{_PREFIX}:{scoped}"
    return f"{base}:stream", f"{base}:status", f"{base}:lease"


def _sqlite() -> sqlite3.Connection | None:
    """本地回放镜像库；打不开时退化为纯内存，不影响主流程。"""
    global _SQLITE_CONN, _SQLITE_DISABLED
    if _SQLITE_CONN is not None or _SQLITE_DISABLED:
        return _SQLITE_CONN
    with _SQLITE_LOCK:
        if _SQLITE_CONN is not None or _SQLITE_DISABLED:
            return _SQLITE_CONN
        try:
            from app.utils.path_io.path_utils import get_app_data_dir

            path = os.path.join(get_app_data_dir(), _SQLITE_FILENAME)
            conn = sqlite3.connect(path, timeout=10, check_same_thread=False)
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA busy_timeout=10000")
            conn.execute(
                "CREATE TABLE IF NOT EXISTS replay_events ("
                "scoped TEXT NOT NULL, seq INTEGER NOT NULL, payload TEXT NOT NULL, "
                "created_at REAL NOT NULL, PRIMARY KEY (scoped, seq))"
            )
            conn.execute(
                "CREATE TABLE IF NOT EXISTS replay_status ("
                "scoped TEXT PRIMARY KEY, status TEXT NOT NULL, updated_at REAL NOT NULL)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS ix_replay_events_created ON replay_events(created_at)"
            )
            conn.commit()
        except RECOVERABLE_ERRORS:
            _SQLITE_DISABLED = True
            return None
        _SQLITE_CONN = conn
        return _SQLITE_CONN


def _sqlite_write(statement: str, params: tuple[Any, ...]) -> None:
    conn = _sqlite()
    if conn is None:
        return
    try:
        with _SQLITE_LOCK:
            conn.execute(statement, params)
            conn.commit()
    except RECOVERABLE_ERRORS as exc:
        conn.rollback()
        raise ReplayBackendUnavailable("本地回放流写入失败") from exc


def _sqlite_events(scoped: str) -> list[dict[str, Any]] | None:
    conn = _sqlite()
    if conn is None:
        return None
    try:
        with _SQLITE_LOCK:
            rows = conn.execute(
                "SELECT seq, payload FROM replay_events WHERE scoped=? AND created_at>=? ORDER BY seq",
                (scoped, time.time() - REPLAY_TTL_SECONDS),
            ).fetchall()
    except RECOVERABLE_ERRORS as exc:
        raise ReplayBackendUnavailable("本地回放流读取失败") from exc
    events: list[dict[str, Any]] = []
    previous = None
    for seq, payload in rows:
        try:
            decoded = json.loads(payload)
        except (TypeError, ValueError) as exc:
            raise ReplayBackendUnavailable("回放历史不完整，请核对原任务回执") from exc
        if not isinstance(decoded, dict) or (previous is not None and seq != previous + 1):
            raise ReplayBackendUnavailable("回放历史不完整，请核对原任务回执")
        events.append({"seq": str(seq), "payload": decoded})
        previous = seq
    return events


def _sqlite_status(scoped: str) -> str | None:
    conn = _sqlite()
    if conn is None:
        return None
    try:
        with _SQLITE_LOCK:
            row = conn.execute(
                "SELECT status FROM replay_status WHERE scoped=? AND updated_at>=?",
                (scoped, time.time() - REPLAY_TTL_SECONDS),
            ).fetchone()
    except RECOVERABLE_ERRORS as exc:
        raise ReplayBackendUnavailable("本地回放状态读取失败") from exc
    return str(row[0]) if row else None


def _sqlite_prune() -> None:
    cutoff = time.time() - REPLAY_TTL_SECONDS
    _sqlite_write("DELETE FROM replay_events WHERE created_at < ?", (cutoff,))
    _sqlite_write("DELETE FROM replay_status WHERE updated_at < ?", (cutoff,))


def _prune_locked() -> None:
    if len(_touched) < 200:
        return
    cutoff = time.time() - REPLAY_TTL_SECONDS
    for scoped, seen in list(_touched.items()):
        if seen >= cutoff or scoped in _running or scoped in _leases:
            continue
        _events.pop(scoped, None)
        _status.pop(scoped, None)
        _touched.pop(scoped, None)


def append(
    turn_id: str, payload: dict[str, Any], *, owner: str = "", tenant: str = "", runner: Any = None
) -> str:
    """追加一条事件并返回游标；无 turn_id 时返回空串（不进缓冲）。"""
    if not turn_id:
        return ""
    scoped = scope_key(turn_id, owner, tenant)
    client, prefix = _require_client()
    if client is not None:
        entry_id = _fenced(
            client, scoped, prefix, runner, "append", json.dumps(payload, ensure_ascii=False)
        )
        return entry_id.decode() if isinstance(entry_id, bytes) else str(entry_id)
    with _lock:
        _prune_locked()
        bucket = _events.get(scoped)
        if bucket is None:
            bucket = _sqlite_events(scoped) or []
        seq = int(bucket[-1]["seq"]) + 1 if bucket else 1
        _sqlite_write(
            "INSERT INTO replay_events (scoped, seq, payload, created_at) VALUES (?, ?, ?, ?)",
            (scoped, seq, json.dumps(payload, ensure_ascii=False), time.time()),
        )
        bucket.append({"seq": seq, "payload": payload})
        if len(bucket) > REPLAY_MAX_EVENTS:
            del bucket[: len(bucket) - REPLAY_MAX_EVENTS]
        _events[scoped] = bucket
        _touched[scoped] = time.time()
        if seq % 200 == 0:
            _sqlite_prune()
        if seq > REPLAY_MAX_EVENTS:
            _sqlite_write(
                "DELETE FROM replay_events WHERE scoped=? AND seq<=?",
                (scoped, seq - REPLAY_MAX_EVENTS),
            )
    return str(seq)


def events_after(
    turn_id: str,
    after: str | int = 0,
    *,
    owner: str = "",
    tenant: str = "",
    limit: int | None = None,
) -> list[dict[str, Any]]:
    """返回游标之后的事件，元素形如 ``{"seq": str, "payload": dict}``。"""
    if not turn_id:
        return []
    if limit is not None and (type(limit) is not int or limit < 1):
        raise ValueError("replay limit must be a positive integer")
    scoped = scope_key(turn_id, owner, tenant)
    cursor = str(after or "")
    from_start = cursor in {"", "0", "0-0"}
    client, prefix = _require_client()
    if client is not None:
        stream_key, _, _ = _redis_keys(scoped, prefix)
        try:
            if not from_start and not _STREAM_ID.fullmatch(cursor):
                raise ReplayBackendUnavailable("无效的回放游标")
            raw = client.xrange(
                stream_key,
                min="-" if from_start else cursor,
                max="+",
                count=None if limit is None else limit + int(not from_start),
            )
            if from_start and raw:
                # Redis 7 retains entries-added even after MAXLEN/XDEL removes
                # the prefix. Check the same first entry across the two reads.
                info = client.xinfo_stream(stream_key)
                first = info.get("first-entry")
                if (
                    info.get("entries-added") != info.get("length")
                    or not first
                    or first[0] != raw[0][0]
                ):
                    raise ReplayBackendUnavailable("回放历史不完整，请核对原任务回执")
        except RECOVERABLE_ERRORS:
            raise ReplayBackendUnavailable("回放流读取失败") from None
        if not from_start:
            first = raw[0][0] if raw else None
            if isinstance(first, bytes):
                first = first.decode()
            if first != cursor:
                raise ReplayBackendUnavailable("原事件游标已失效，请核对原任务回执")
        out: list[dict[str, Any]] = []
        for entry_id, fields in raw:
            sid = entry_id.decode() if isinstance(entry_id, bytes) else str(entry_id)
            if sid == cursor:
                continue
            try:
                fields = fields or {}
                payload = json.loads(fields.get("payload", fields.get(b"payload")) or "{}")
            except (ValueError, TypeError):
                continue
            if isinstance(payload, dict):
                out.append({"seq": sid, "payload": payload})
        return out
    if not from_start and not cursor.isdigit():
        raise ReplayBackendUnavailable("无效的回放游标")
    after_int = 0 if from_start else int(cursor)
    with _lock:
        bucket = list(_events.get(scoped) or [])
        restored = _sqlite_events(scoped) if not bucket else None
        _touched[scoped] = time.time()
    if not bucket:
        # 进程重启后内存为空：从 SQLite 镜像恢复，语义与在线缓冲一致。
        if restored:
            if from_start and int(restored[0]["seq"]) != 1:
                raise ReplayBackendUnavailable("回放历史不完整，请核对原任务回执")
            if after_int and not any(int(row["seq"]) == after_int for row in restored):
                raise ReplayBackendUnavailable("原事件游标已失效，请核对原任务回执")
            return [row for row in restored if int(row["seq"]) > after_int][:limit]
        if after_int:
            raise ReplayBackendUnavailable("原事件游标已失效，请核对原任务回执")
        return []
    if after_int and not any(int(row["seq"]) == after_int for row in bucket):
        raise ReplayBackendUnavailable("原事件游标已失效，请核对原任务回执")
    if from_start and bucket and int(bucket[0]["seq"]) != 1:
        raise ReplayBackendUnavailable("回放历史不完整，请核对原任务回执")
    return [dict(row) for row in bucket if int(row["seq"]) > after_int][:limit]


def has_replay(turn_id: str, *, owner: str = "", tenant: str = "") -> bool:
    if not turn_id:
        return False
    scoped = scope_key(turn_id, owner, tenant)
    client, prefix = _require_client()
    if client is not None:
        stream_key, status_key, lease_key = _redis_keys(scoped, prefix)
        try:
            return bool(client.exists(stream_key, status_key, lease_key))
        except RECOVERABLE_ERRORS:
            raise ReplayBackendUnavailable("回放状态读取失败") from None
    with _lock:
        if _events.get(scoped) or scoped in _status or scoped in _running:
            return True
    return bool(_sqlite_events(scoped) or _sqlite_status(scoped))


def claim_runner(turn_id: str, *, owner: str = "", tenant: str = "") -> bool:
    """原子抢占生产权并清除旧回放；失败时保留当前生产者的数据。"""
    if not turn_id:
        return True
    scoped = scope_key(turn_id, owner, tenant)
    client, prefix = _require_client()
    if client is not None:
        from redis.lock import Lock

        stream_key, status_key, lease_key = _redis_keys(scoped, prefix)
        lease = Lock(
            client,
            lease_key,
            timeout=LEASE_TTL_SECONDS,
            blocking_timeout=0,
            thread_local=False,
        )
        token = uuid.uuid4().hex.encode()
        try:
            claim = client.register_script(
                """
                if not redis.call('set', KEYS[3], ARGV[1], 'NX', 'PX', ARGV[2]) then
                    return 0
                end
                redis.call('del', KEYS[1], KEYS[2])
                return 1
                """
            )
            if not claim(
                keys=[stream_key, status_key, lease_key],
                args=[token, LEASE_TTL_SECONDS * 1000],
            ):
                return False
            lease.local.token = token
        except RECOVERABLE_ERRORS:
            raise ReplayBackendUnavailable("生产权租约不可用") from None
        with _lock:
            _leases[scoped] = lease
            _touched[scoped] = time.time()
        return True
    with _lock:
        if scoped in _running:
            return False
        _sqlite_write("DELETE FROM replay_events WHERE scoped=?", (scoped,))
        _sqlite_write("DELETE FROM replay_status WHERE scoped=?", (scoped,))
        _running.add(scoped)
        _events.pop(scoped, None)
        _status.pop(scoped, None)
        _touched[scoped] = time.time()
    return True


def runner_for(turn_id: str, *, owner: str = "", tenant: str = "") -> Any:
    """Capture the lease once: an old producer must never borrow a replacement."""
    with _lock:
        return _leases.get(scope_key(turn_id, owner, tenant))


def release_runner(turn_id: str, *, owner: str = "", tenant: str = "", runner: Any = None) -> None:
    scoped = scope_key(turn_id, owner, tenant)
    with _lock:
        _running.discard(scoped)
        lease = runner if runner is not None else _leases.get(scoped)
        if _leases.get(scoped) is lease:
            _leases.pop(scoped, None)
    if lease is not None:
        try:
            lease.release()
        except RECOVERABLE_ERRORS:
            pass


def _fenced(
    client: Any, scoped: str, prefix: str, runner: Any, action: str, value: str = ""
) -> Any:
    """Compare the captured lease token and mutate replay data in one Redis operation."""
    if runner is None:
        with _lock:
            runner = _leases.get(scoped)
    token = runner.local.token if runner is not None else None
    if token is None:
        raise ReplayBackendUnavailable("生产权租约已失效")
    stream, status, lease = _redis_keys(scoped, prefix)
    try:
        mutate = client.register_script(
            """
            if redis.call('get', KEYS[3]) ~= ARGV[1] then return false end
            if ARGV[2] == 'append' then
                local id = redis.call('xadd', KEYS[1], 'MAXLEN', ARGV[5], '*', 'payload', ARGV[3])
                redis.call('expire', KEYS[1], ARGV[4])
                return id
            elseif ARGV[2] == 'finish' then
                redis.call('set', KEYS[2], ARGV[3], 'EX', ARGV[4])
                redis.call('expire', KEYS[1], ARGV[4])
            elseif ARGV[2] == 'clear' then
                redis.call('del', KEYS[1], KEYS[2])
            end
            return 1
            """,
        )
        result = mutate(
            keys=[stream, status, lease],
            args=[token, action, value, REPLAY_TTL_SECONDS, REPLAY_MAX_EVENTS],
        )
    except RECOVERABLE_ERRORS:
        raise ReplayBackendUnavailable("回放流写入失败") from None
    if not result:
        raise ReplayBackendUnavailable("生产权租约已失效")
    return result


def mark_finished(
    turn_id: str, status: str = "done", *, owner: str = "", tenant: str = "", runner: Any = None
) -> None:
    if not turn_id:
        return
    scoped = scope_key(turn_id, owner, tenant)
    try:
        client, prefix = _require_client()
        if client is not None:
            _fenced(client, scoped, prefix, runner, "finish", status)
        else:
            with _lock:
                _sqlite_write(
                    "INSERT OR REPLACE INTO replay_status (scoped, status, updated_at) "
                    "VALUES (?, ?, ?)",
                    (scoped, status, time.time()),
                )
                _status[scoped] = status
                _touched[scoped] = time.time()
    finally:
        release_runner(turn_id, owner=owner, tenant=tenant, runner=runner)


def finish_status(turn_id: str, *, owner: str = "", tenant: str = "") -> str | None:
    """Redis is authoritative across workers, including retries of a finished turn."""
    if not turn_id:
        return None
    scoped = scope_key(turn_id, owner, tenant)
    client, prefix = _require_client()
    if client is not None:
        _, status_key, _ = _redis_keys(scoped, prefix)
        try:
            value = client.get(status_key)
        except RECOVERABLE_ERRORS:
            raise ReplayBackendUnavailable("回放状态读取失败") from None
        if isinstance(value, bytes):
            value = value.decode()
        return str(value) if value else None
    with _lock:
        status = _status.get(scoped)
    return status if status is not None else _sqlite_status(scoped)


def lease_alive(turn_id: str, *, owner: str = "", tenant: str = "") -> bool:
    """生产端是否仍持有租约；无法确认时返回 True，避免误报断流。"""
    if not turn_id:
        return False
    scoped = scope_key(turn_id, owner, tenant)
    client, prefix, configured = _backend()
    if client is not None:
        _, _, lease_key = _redis_keys(scoped, prefix)
        try:
            return bool(client.exists(lease_key))
        except RECOVERABLE_ERRORS:
            return True
    if configured:
        return True
    with _lock:
        return scoped in _running


def clear(turn_id: str, *, owner: str = "", tenant: str = "", runner: Any = None) -> None:
    """清空该 turn 的事件与终态；不动租约（调用方已持有生产权）。"""
    if not turn_id:
        return
    scoped = scope_key(turn_id, owner, tenant)
    with _lock:
        _events.pop(scoped, None)
        _status.pop(scoped, None)
        _touched.pop(scoped, None)
    client, prefix = _require_client()
    if client is not None:
        _fenced(client, scoped, prefix, runner, "clear")
    else:
        _sqlite_write("DELETE FROM replay_events WHERE scoped=?", (scoped,))
        _sqlite_write("DELETE FROM replay_status WHERE scoped=?", (scoped,))

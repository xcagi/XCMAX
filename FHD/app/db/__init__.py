import logging
import os
import threading
from importlib import import_module
from pathlib import Path
from typing import cast

from sqlalchemy import create_engine, event, inspection, pool
from sqlalchemy.engine import Engine, make_url
from sqlalchemy.orm import scoped_session, sessionmaker
from sqlalchemy.pool import NullPool

from app.db.db_base import Base
from app.utils.operational_errors import RECOVERABLE_ERRORS

logger = logging.getLogger(__name__)

# 与 app/config.py 保持一致：未设置 DATABASE_URL 时默认连接本机 PostgreSQL。
_DEFAULT_DATABASE_URL = "postgresql+psycopg://xcagi:xcagi@localhost:5432/xcagi"


def _database_url_for_active_mod(base_url: str) -> str:
    from app.infrastructure.db.mod_database_url import resolve_database_url_for_active_mod

    return resolve_database_url_for_active_mod(base_url)


def database_url_for_active_extension(base_url: str) -> str:
    """Compatibility entry point for the enterprise's shared business database."""
    return _database_url_for_active_mod(base_url)


def _get_test_db_manager():
    try:
        module = import_module("app.db.test_db_manager")
        return module.get_test_db_manager()
    except RECOVERABLE_ERRORS:
        return None


@event.listens_for(Engine, "connect")
def set_sqlite_pragma(dbapi_connection, connection_record):
    """SQLite 连接级 PRAGMA 配置。

    桌面端（XCAGI_DESKTOP_MODE=1）：WAL + synchronous=FULL + wal_autocheckpoint=1000。
    WAL 模式下写入先进 WAL 文件再 checkpoint 回主库，断电时主库不损坏（最坏只丢
    WAL 里未 checkpoint 的部分）；synchronous=FULL 保证已提交事务不丢，适合 ERP。

    非桌面端（Web/测试）：不强制 WAL，仅启用 foreign_keys 和 cache_size，避免
    影响测试隔离和 Web 模式（Web 模式默认走 PostgreSQL）。
    """
    if not dbapi_connection.__class__.__module__.startswith("sqlite3"):
        return
    cursor = dbapi_connection.cursor()
    try:
        if _sqlite_desktop_mode():
            cursor.execute("PRAGMA journal_mode=WAL")
            cursor.execute("PRAGMA synchronous=FULL")
            cursor.execute("PRAGMA wal_autocheckpoint=1000")
            cursor.execute("PRAGMA busy_timeout=45000")
            cursor.execute("PRAGMA cache_size=-64000")
            cursor.execute("PRAGMA foreign_keys=ON")
        else:
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.execute("PRAGMA cache_size=-64000")
    finally:
        cursor.close()


def _resolve_host_database_url() -> str:
    """宿主基库 URL：不应用 ``X-XCAGI-Active-Mod-Id`` 分库后缀（users/sessions 仅存于此）。"""
    test_mgr = _get_test_db_manager()
    if test_mgr and test_mgr.is_enabled():
        return f"sqlite:///{test_mgr.resolved_test_db_path()}"
    # 桌面选库只读显式 profile；新安装默认 SQLite，忽略父进程残留 DSN。
    if _sqlite_desktop_mode():
        from app.desktop_runtime.db import configure_sqlite_defaults

        return configure_sqlite_defaults()
    env_url = (os.environ.get("DATABASE_URL") or "").strip()
    if env_url:
        return env_url
    return _DEFAULT_DATABASE_URL


def _get_database_url(db_path: str | None = None) -> str:
    test_mgr = _get_test_db_manager()
    if test_mgr and test_mgr.is_enabled():
        return f"sqlite:///{test_mgr.resolved_test_db_path()}"
    # 桌面模式沿同一显式 profile 选库，不按 Mod 或部署预设改库。
    if _sqlite_desktop_mode():
        from app.desktop_runtime.db import configure_sqlite_defaults

        return _database_url_for_active_mod(configure_sqlite_defaults())
    env_url = (os.environ.get("DATABASE_URL") or "").strip()
    if env_url:
        return _database_url_for_active_mod(env_url)
    # 无 DATABASE_URL 时与 Config 一致：默认本机 PostgreSQL（请在 .env 中设置 DATABASE_URL 或使用 SQLite URL）。
    return _database_url_for_active_mod(_DEFAULT_DATABASE_URL)


def _sqlite_desktop_mode() -> bool:
    return (os.environ.get("XCAGI_DESKTOP_MODE") or "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _create_engine_for_url(url: str):
    if url.startswith("sqlite"):
        # 内存库必须共享同一连接，否则每个 session 会看到不同的数据库。
        # 文件型桌面库会同时承载 HTTP 请求和 Agent worker；StaticPool 会让
        # 多个线程并发操作同一个 sqlite3.Connection，造成结果串线、事务
        # 互相回滚以及 ``bad parameter or other API misuse``。为桌面文件库使用
        # 有界 QueuePool，让每个并发事务拥有独立连接，再由 WAL/busy_timeout
        # 负责 SQLite 的写入串行化。
        parsed = make_url(url)
        if os.environ.get("XCAGI_OWNED_SOURCE_PROFILE") == "guarded-host-v1":
            # Guarded startup admits existing storage; even a later unlink must
            # never turn an ordinary connection into implicit DB provisioning.
            import sqlite3

            path = Path(parsed.database or "")
            if not path.is_absolute() or parsed.query:
                raise RuntimeError("guarded database requires an existing absolute file")
            return create_engine(
                url,
                creator=lambda: sqlite3.connect(
                    path.as_uri() + "?mode=rw", uri=True, check_same_thread=False, timeout=45
                ),
                poolclass=NullPool,
                echo=False,
            )
        if not parsed.database or parsed.database == ":memory:":
            return create_engine(
                url,
                connect_args={"check_same_thread": False, "timeout": 45},
                poolclass=pool.StaticPool,
                echo=False,
            )
        if _sqlite_desktop_mode():
            return create_engine(
                url,
                connect_args={"check_same_thread": False, "timeout": 45},
                poolclass=pool.QueuePool,
                pool_size=8,
                max_overflow=16,
                pool_timeout=45,
                pool_pre_ping=True,
                echo=False,
            )
        return create_engine(
            url,
            connect_args={"check_same_thread": False, "timeout": 45},
            poolclass=NullPool,
            echo=False,
        )
    # PostgreSQL 连接超时默认较长；显式设置可避免启动阶段“看起来卡死”。
    connect_args = {"connect_timeout": int(os.environ.get("PGCONNECT_TIMEOUT", "5"))}
    return create_engine(
        url,
        connect_args=connect_args,
        pool_pre_ping=True,
        pool_size=10,
        max_overflow=20,
        pool_recycle=3600,
        pool_timeout=30,
        echo=False,
    )


def get_engine(db_path: str | None = None):
    return _create_engine_for_url(_get_database_url(db_path))


_engine_cache_lock = threading.RLock()
_engine_cache: dict[str, Engine] = {}
_session_local_cache: dict[str, sessionmaker] = {}


def _database_url_cache_key(url: str) -> str:
    try:
        key = make_url(url).render_as_string(hide_password=False)
    except RECOVERABLE_ERRORS:
        key = str(url)
    # A previously opened, creating engine/session factory must never be reused
    # after switching to the explicit existing-only process policy.
    if os.environ.get("XCAGI_OWNED_SOURCE_PROFILE") == "guarded-host-v1":
        return "guarded-existing:" + key
    return key


def _get_engine_for_url(url: str) -> Engine:
    key = _database_url_cache_key(url)
    with _engine_cache_lock:
        cached = _engine_cache.get(key)
        if cached is not None:
            return cached
        created = _create_engine_for_url(url)
        _engine_cache[key] = created
        return cast("Engine", created)


def _get_engine() -> Engine:
    return _get_engine_for_url(_get_database_url())


def get_runtime_engine() -> Engine:
    """Return the cached engine for the current request/runtime database URL."""
    return _get_engine()


def _get_session_local():
    want_url = _get_database_url()
    key = _database_url_cache_key(want_url)
    with _engine_cache_lock:
        cached = _session_local_cache.get(key)
        if cached is not None:
            return cached
        created = sessionmaker(
            autocommit=False, autoflush=False, bind=_get_engine_for_url(want_url)
        )
        _session_local_cache[key] = created
        return created


def _get_host_engine():
    return _get_engine_for_url(_resolve_host_database_url())


def _get_host_session_local():
    want_url = _resolve_host_database_url()
    key = "host:" + _database_url_cache_key(want_url)
    with _engine_cache_lock:
        cached = _session_local_cache.get(key)
        if cached is not None:
            return cached
        created = sessionmaker(autocommit=False, autoflush=False, bind=_get_host_engine())
        _session_local_cache[key] = created
        return created


# Backward-compatible export:
# Some parts of the codebase (and older modules) import `SessionLocal` from `app.db`
# and expect it to be callable (returns a SQLAlchemy Session instance).
def SessionLocal():
    return _get_session_local()()


def HostSessionLocal():
    """宿主基库会话（users/sessions/IM 等），不受 Active-Mod 分库影响。"""
    return _get_host_session_local()()


def get_host_engine():
    return _get_host_engine()


def dispose_and_recreate_engine():
    with _engine_cache_lock:
        for cached_engine in _engine_cache.values():
            cached_engine.dispose()
        _engine_cache.clear()
        _session_local_cache.clear()
    try:
        from app.application.customer_app_service import reset_customers_engine

        reset_customers_engine()
    except RECOVERABLE_ERRORS:
        pass


class _EngineProxy:
    @property
    def dialect(self):
        return _get_engine().dialect

    def __getattr__(self, name):
        return getattr(_get_engine(), name)


@inspection._inspects(_EngineProxy)
def _inspect_engine_proxy(_proxy: _EngineProxy):
    """让 sqlalchemy.inspect(engine) 在 lazy 代理上可用（lifespan / init_db 启动路径）。"""
    return inspection.inspect(_get_engine())


engine = _EngineProxy()


def get_db():
    SessionLocal = _get_session_local()
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def close_old_connections():
    with _engine_cache_lock:
        for cached_engine in _engine_cache.values():
            cached_engine.dispose()
        _engine_cache.clear()
        _session_local_cache.clear()
    logger.info("数据库连接池已刷新")

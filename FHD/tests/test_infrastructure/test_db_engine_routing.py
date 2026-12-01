"""Unit tests for ``app.db`` engine URL routing and caching (no real DB)."""

from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy import text
from sqlalchemy.engine import Engine

import app.db as db_mod


@pytest.fixture(autouse=True)
def _reset_engine_cache():
    with db_mod._engine_cache_lock:
        db_mod._engine_cache.clear()
        db_mod._session_local_cache.clear()
    yield
    with db_mod._engine_cache_lock:
        db_mod._engine_cache.clear()
        db_mod._session_local_cache.clear()


@pytest.mark.parametrize("active_mod", ["", "erp-bridge", "sales"])
def test_business_database_is_shared_by_all_mods(active_mod, tmp_path):
    from app.request_active_mod_ctx import reset_request_active_mod_id, set_request_active_mod_id

    base = f"sqlite:///{tmp_path}/xcagi.db"
    token = set_request_active_mod_id(active_mod)
    try:
        assert db_mod._database_url_for_active_mod(base) == base
    finally:
        reset_request_active_mod_id(token)


def test_get_database_url_uses_test_manager():
    mgr = MagicMock()
    mgr.is_enabled.return_value = True
    mgr.resolved_test_db_path.return_value = "/tmp/test.db"
    with patch.object(db_mod, "_get_test_db_manager", return_value=mgr):
        assert db_mod._get_database_url().startswith("sqlite:///")


def test_get_database_url_uses_database_url_env():
    with patch.object(db_mod, "_get_test_db_manager", return_value=None):
        with patch.dict("os.environ", {"DATABASE_URL": "sqlite:///env.db"}, clear=False):
            with patch.object(db_mod, "_database_url_for_active_mod", side_effect=lambda u: u):
                assert db_mod._get_database_url() == "sqlite:///env.db"


def test_create_engine_sqlite_desktop_uses_queue_pool():
    with patch.dict("os.environ", {"XCAGI_DESKTOP_MODE": "true"}, clear=False):
        engine = db_mod._create_engine_for_url("sqlite:///desk.db")
        try:
            assert "QueuePool" in type(engine.pool).__name__
        finally:
            engine.dispose()


def test_create_engine_sqlite_desktop_memory_keeps_static_pool():
    with patch.dict("os.environ", {"XCAGI_DESKTOP_MODE": "true"}, clear=False):
        engine = db_mod._create_engine_for_url("sqlite:///:memory:")
        try:
            assert "StaticPool" in type(engine.pool).__name__
        finally:
            engine.dispose()


def test_desktop_sqlite_concurrent_writes_use_independent_connections(tmp_path):
    db_path = tmp_path / "desktop-concurrency.db"
    with patch.dict("os.environ", {"XCAGI_DESKTOP_MODE": "true"}, clear=False):
        engine = db_mod._create_engine_for_url(f"sqlite:///{db_path}")

    try:
        with engine.begin() as connection:
            connection.execute(
                text("CREATE TABLE task_probe (task_id INTEGER PRIMARY KEY, title TEXT NOT NULL)")
            )

        barrier = threading.Barrier(4)

        def insert_task(task_id: int) -> None:
            barrier.wait(timeout=5)
            with engine.begin() as connection:
                connection.execute(
                    text("INSERT INTO task_probe (task_id, title) VALUES (:task_id, :title)"),
                    {"task_id": task_id, "title": f"task-{task_id}"},
                )

        with ThreadPoolExecutor(max_workers=4) as executor:
            futures = [executor.submit(insert_task, task_id) for task_id in range(4)]
            for future in futures:
                future.result(timeout=10)

        with engine.connect() as connection:
            rows = connection.execute(
                text("SELECT task_id, title FROM task_probe ORDER BY task_id")
            ).all()
        assert rows == [(index, f"task-{index}") for index in range(4)]
    finally:
        engine.dispose()


def test_create_engine_sqlite_server_uses_null_pool():
    with patch.dict(
        "os.environ",
        {"XCAGI_DESKTOP_MODE": "", "XCAGI_DESKTOP": ""},
        clear=False,
    ):
        engine = db_mod._create_engine_for_url("sqlite:///srv.db")
        try:
            assert "NullPool" in type(engine.pool).__name__
        finally:
            engine.dispose()


def test_engine_cache_reuses_same_url():
    url = "sqlite:///cache_test.db"
    e1 = db_mod._get_engine_for_url(url)
    e2 = db_mod._get_engine_for_url(url)
    assert e1 is e2
    db_mod.dispose_and_recreate_engine()


def test_session_local_factory_cached():
    with patch.object(db_mod, "_get_database_url", return_value="sqlite:///sess.db"):
        f1 = db_mod._get_session_local()
        f2 = db_mod._get_session_local()
        assert f1 is f2


def test_get_db_yields_and_closes_session():
    mock_session = MagicMock()
    mock_factory = MagicMock(return_value=mock_session)

    with patch.object(db_mod, "_get_session_local", return_value=mock_factory):
        gen = db_mod.get_db()
        db = next(gen)
        assert db is mock_session
        try:
            gen.send(None)
        except StopIteration:
            pass
    mock_factory.assert_called_once()
    mock_session.close.assert_called_once()


def test_set_sqlite_pragma_executes_on_sqlite_connection():
    conn = MagicMock()
    conn.__class__.__module__ = "sqlite3"
    cursor = MagicMock()
    conn.cursor.return_value = cursor
    db_mod.set_sqlite_pragma(conn, None)
    assert cursor.execute.called
    cursor.close.assert_called_once()


def test_engine_proxy_getattr_delegates():
    fake = MagicMock(spec=Engine)
    fake.connect = MagicMock()
    with patch.object(db_mod, "_get_engine", return_value=fake):
        assert db_mod.engine.connect is fake.connect


def test_engine_proxy_delegates_dialect():
    fake = MagicMock(spec=Engine)
    fake.dialect = MagicMock()
    fake.dialect.name = "sqlite"
    with patch.object(db_mod, "_get_engine", return_value=fake):
        assert db_mod.engine.dialect.name == "sqlite"


def test_database_url_for_active_extension_alias():
    with patch.object(
        db_mod, "_database_url_for_active_mod", return_value="sqlite:///x"
    ) as mock_fn:
        assert db_mod.database_url_for_active_extension("base") == "sqlite:///x"
        mock_fn.assert_called_once_with("base")


def test_resolve_host_database_url_ignores_active_mod():
    with patch(
        "app.request_active_mod_ctx.get_request_active_mod_id", return_value="coating-industry"
    ):
        host = db_mod._resolve_host_database_url()
        routed = db_mod._get_database_url()
        assert host
        assert routed != host or "coating" not in routed.lower()


def test_host_session_local_uses_base_sqlite_file():
    with patch.object(db_mod, "_resolve_host_database_url", return_value="sqlite:///host_only.db"):
        factory = db_mod._get_host_session_local()
        assert factory is db_mod._get_host_session_local()


def test_database_url_cache_key_fallback():
    assert db_mod._database_url_cache_key("broken://") == "broken://"


def test_close_old_connections_disposes():
    eng = MagicMock()
    db_mod._engine_cache["k"] = eng
    db_mod.close_old_connections()
    eng.dispose.assert_called_once()


def test_dispose_and_recreate_engine_resets_customers_engine():
    with patch("app.application.customer_app_service.reset_customers_engine") as reset:
        db_mod.dispose_and_recreate_engine()
        reset.assert_called_once()


def test_get_test_db_manager_returns_none_on_import_error():
    with patch.dict("sys.modules", {"app.db.test_db_manager": None}):
        assert db_mod._get_test_db_manager() is None


def test_dispose_and_recreate_engine_clears_cache():
    db_mod._engine_cache["k"] = MagicMock()
    db_mod._session_local_cache["k"] = MagicMock()
    db_mod.dispose_and_recreate_engine()
    assert not db_mod._engine_cache
    assert not db_mod._session_local_cache

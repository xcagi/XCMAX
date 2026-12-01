from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier, Event

import pytest

from app.desktop_runtime import no_console_children
from app.desktop_runtime.database_profile import (
    apply_database_profile_to_env,
    is_valid_remote_database_url,
    load_or_create_profile,
    resolve_storage_mode,
    save_profile,
)
from app.desktop_runtime.desktop_runtime_paths import (
    configure_desktop_environment,
    ensure_desktop_dirs,
    sqlite_database_url,
)
from app.desktop_runtime.model_downloader import load_manifest
from app.desktop_runtime.sunbird_delivery_seed import (
    apply_sunbird_roster_seed_if_needed,
    sync_sunbird_delivery_files,
)


@pytest.fixture(autouse=True)
def _restore_database_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in ("DATABASE_URL", "VECTOR_DB_URL", "DATABASE_PATH"):
        if key in os.environ:
            monkeypatch.setenv(key, os.environ[key])
        else:
            monkeypatch.delenv(key, raising=False)


def test_configure_desktop_environment_sets_local_defaults(tmp_path, monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("CACHE_REDIS_URL", raising=False)
    monkeypatch.delenv("CELERY_BROKER_URL", raising=False)

    data_dir = configure_desktop_environment(tmp_path)

    assert data_dir == tmp_path.resolve()
    assert os.environ["XCAGI_DESKTOP_MODE"] == "1"
    assert os.environ["DATABASE_URL"].startswith("sqlite:///")
    assert os.environ["XCAGI_MOD_ISOLATED_DATABASES"] == "0"
    assert os.environ["CACHE_REDIS_URL"] == ""
    assert os.environ["CELERY_BROKER_URL"] == "memory://"
    prof_path, profile = load_or_create_profile(tmp_path)
    assert prof_path.is_file()
    assert profile["mode"] == "local"
    assert profile["remote"]["enabled"] is False


def test_database_profile_creates_default_json(tmp_path):
    path, profile = load_or_create_profile(tmp_path)
    assert path.name == "database.json"
    assert path.parent.name == "config"
    assert profile["mode"] == "local"


def test_database_profile_parallel_first_read_keeps_one_complete_profile(tmp_path):
    ready = Barrier(8)

    def read():
        ready.wait(timeout=5)
        return load_or_create_profile(tmp_path)

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda _: read(), range(8)))
    path, profile = results[0]
    assert all(item == (path, profile) for item in results)
    assert json.loads(path.read_text()) == profile


def test_database_profile_readers_never_see_an_incomplete_save(tmp_path, monkeypatch):
    import io

    path, original = load_or_create_profile(tmp_path)
    original_bytes = path.read_bytes()
    started, release = Event(), Event()
    real_open = io.open

    class InterruptedWrite:
        def __init__(self, stream):
            self.stream = stream
            self.first = True

        def __getattr__(self, name):
            return getattr(self.stream, name)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return self.stream.__exit__(*args)

        def write(self, value):
            if self.first:
                self.first = False
                self.stream.write(value[:1])
                self.stream.flush()
                started.set()
                assert release.wait(timeout=5)
                self.stream.write(value[1:])
                return len(value)
            return self.stream.write(value)

    def interrupted_open(file, mode="r", *args, **kwargs):
        stream = real_open(file, mode, *args, **kwargs)
        if "w" in mode and isinstance(file, (str, os.PathLike)):
            target = Path(file)
            if target == path.parent or target.parent == path.parent:
                return InterruptedWrite(stream)
        return stream

    monkeypatch.setattr(io, "open", interrupted_open)
    remote = {
        "mode": "remote",
        "remote": {"enabled": True, "database_url": "postgresql://u:p@h/original"},
    }
    with ThreadPoolExecutor(max_workers=2) as pool:
        saving = pool.submit(save_profile, tmp_path, remote)
        try:
            assert started.wait(timeout=5)
            assert path.read_bytes() == original_bytes
            assert load_or_create_profile(tmp_path) == (path, original)
        finally:
            release.set()
        _, saved = saving.result(timeout=5)
    assert load_or_create_profile(tmp_path) == (path, saved)
    assert saved["remote"]["database_url"] == remote["remote"]["database_url"]


def test_database_profile_failed_publication_preserves_original_bytes(tmp_path, monkeypatch):
    from app.desktop_runtime import database_profile

    path, original = load_or_create_profile(tmp_path)
    original_bytes = path.read_bytes()

    def unavailable(_source, _target):
        raise OSError("publication unavailable")

    monkeypatch.setattr(database_profile.os, "replace", unavailable)
    with pytest.raises(OSError, match="publication unavailable"):
        save_profile(tmp_path, {"mode": "remote"})
    assert path.read_bytes() == original_bytes
    assert load_or_create_profile(tmp_path) == (path, original)
    assert not list(path.parent.glob(".database-*"))


def test_resolve_storage_mode_local_sqlite():
    assert resolve_storage_mode("sqlite:///C:/data/xcagi.db") == "local_sqlite"


def test_is_valid_remote_database_url_requires_host():
    assert is_valid_remote_database_url("") is False
    assert is_valid_remote_database_url("sqlite:///x.db") is False
    assert is_valid_remote_database_url("postgresql://") is False
    assert is_valid_remote_database_url("postgresql://u:p@127.0.0.1:5432/xcagi") is True
    assert is_valid_remote_database_url("postgresql+psycopg://u:p@h:5432/db") is True


def test_save_profile_normalizes_string_false_enabled(tmp_path):
    _, profile = save_profile(
        tmp_path,
        {
            "mode": "remote",
            "remote": {
                "enabled": "false",
                "database_url": "postgresql://u:p@h:5432/xcagi",
            },
        },
    )
    assert profile["remote"]["enabled"] is False


def test_apply_database_profile_string_false_stays_local(tmp_path, monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    prof_path, _ = load_or_create_profile(tmp_path)
    prof_path.write_text(
        '{"version":1,"mode":"remote","remote":{"enabled":"false",'
        '"database_url":"postgresql+psycopg://u:p@127.0.0.1:5432/xcagi"}}',
        encoding="utf-8",
    )
    local_url = sqlite_database_url(tmp_path)
    apply_database_profile_to_env(tmp_path, local_sqlite_url=local_url)
    assert os.environ["DATABASE_URL"].startswith("sqlite:///")
    assert os.environ.get("XCAGI_DESKTOP_KEEP_DATABASE_URL") is None


def test_apply_database_profile_remote_when_enabled(tmp_path, monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    prof_path, _ = load_or_create_profile(tmp_path)
    prof_path.write_text(
        '{"version":1,"mode":"remote","remote":{"enabled":true,'
        '"database_url":"postgresql+psycopg://u:p@127.0.0.1:5432/xcagi"}}',
        encoding="utf-8",
    )
    local_url = sqlite_database_url(tmp_path)
    apply_database_profile_to_env(tmp_path, local_sqlite_url=local_url)
    assert os.environ["DATABASE_URL"].startswith("postgresql")
    assert os.environ.get("XCAGI_DESKTOP_KEEP_DATABASE_URL") == "1"


@pytest.mark.parametrize(
    "legacy_config",
    [
        {"XCAGI_MOD_ISOLATED_DATABASES": "1"},
        {"XCAGI_MOD_ISOLATED_DATABASES": "true"},
        {"XCAGI_MOD_DATABASE_URLS": '{"sales":"postgresql://u:private@h/sales"}'},
        {"XCAGI_MOD_DATABASE_URLS": "invalid-json"},
        {"XCAGI_MOD_DATABASE_URL_SALES": "sqlite:///old-sales.db"},
    ],
)
def test_database_profile_blocks_unreconciled_mod_configuration(
    tmp_path, monkeypatch, legacy_config
):
    for key, value in legacy_config.items():
        monkeypatch.setenv(key, value)
    before = dict(os.environ)
    with pytest.raises(RuntimeError, match="备份.*人工核对") as exc:
        apply_database_profile_to_env(tmp_path, local_sqlite_url=f"sqlite:///{tmp_path}/xcagi.db")
    assert "private" not in str(exc.value)
    assert dict(os.environ) == before
    assert not (tmp_path / "config").exists()


@pytest.mark.parametrize(
    "relative_path", ["data/xcagi__sales.db", "products__sales.db", "data/mod_dbs/sales.db"]
)
def test_database_profile_preserves_unreconciled_mod_data(tmp_path, monkeypatch, relative_path):
    monkeypatch.setenv("XCAGI_MOD_ISOLATED_DATABASES", "0")
    old_db = tmp_path / relative_path
    old_db.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(old_db) as db:
        db.execute("CREATE TABLE business_fact (id INTEGER PRIMARY KEY, value TEXT)")
        db.execute("INSERT INTO business_fact VALUES (7, 'customer-owned')")
        db.commit()
    original = old_db.read_bytes()
    before = dict(os.environ)
    with pytest.raises(RuntimeError, match="备份.*人工核对"):
        apply_database_profile_to_env(
            tmp_path, local_sqlite_url=f"sqlite:///{tmp_path}/data/xcagi.db"
        )
    assert old_db.read_bytes() == original
    assert dict(os.environ) == before
    assert not (tmp_path / "config").exists()


def test_database_profile_shared_database_and_empty_mod_directory_are_not_legacy_data(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("XCAGI_MOD_ISOLATED_DATABASES", "0")
    monkeypatch.setenv("XCAGI_MOD_DATABASE_URLS", "{}")
    (tmp_path / "data" / "mod_dbs").mkdir(parents=True)
    (tmp_path / "data" / "mod_dbs" / "empty.db").touch()
    local_url = f"sqlite:///{tmp_path}/data/xcagi.db"
    apply_database_profile_to_env(tmp_path, local_sqlite_url=local_url)
    assert os.environ["DATABASE_URL"] == local_url


def test_database_profile_keeps_host_sync_sidecar_without_permitting_business_mod_data(
    tmp_path, monkeypatch
):
    from app.db.xcmax_sync import _DB_FILENAME, _ensure_schema

    monkeypatch.setenv("XCAGI_MOD_ISOLATED_DATABASES", "0")
    sidecar = tmp_path / "mod_dbs" / _DB_FILENAME
    sidecar.parent.mkdir()
    with sqlite3.connect(sidecar) as db:
        _ensure_schema(db)
        db.execute(
            "INSERT INTO sync_changes (entity_type, entity_id, operation, created_at) "
            "VALUES ('customer', '7', 'update', '2026-11-27')"
        )
        db.commit()
    original = sidecar.read_bytes()
    local_url = f"sqlite:///{tmp_path}/data/xcagi.db"
    apply_database_profile_to_env(tmp_path, local_sqlite_url=local_url)
    assert os.environ["DATABASE_URL"] == local_url
    assert sidecar.read_bytes() == original
    (sidecar.parent / "sales.db").write_bytes(b"unreconciled-business-data")
    with pytest.raises(RuntimeError, match="备份.*人工核对"):
        apply_database_profile_to_env(tmp_path, local_sqlite_url=local_url)


def test_ensure_desktop_dirs_creates_expected_layout(tmp_path):
    dirs = ensure_desktop_dirs(tmp_path)

    assert dirs["data"].is_dir()
    assert dirs["uploads"].is_dir()
    assert dirs["logs"].is_dir()
    assert dirs["mods"].is_dir()
    assert dirs["models"].is_dir()


def test_model_manifest_loads_assets(tmp_path):
    manifest = tmp_path / "models.json"
    manifest.write_text(
        json.dumps(
            {
                "models": [
                    {
                        "name": "demo",
                        "version": "1.0.0",
                        "url": "https://models.example/demo.bin",
                        "sha256": "0" * 64,
                        "size": 12,
                    }
                ]
            }
        ),
        encoding="utf-8",
    )

    assets = load_manifest(manifest)

    assert assets[0].name == "demo"
    assert assets[0].version == "1.0.0"


def test_sunbird_delivery_files_are_not_copied_before_authenticated_install(tmp_path, monkeypatch):
    seed = tmp_path / "seed"
    runtime = tmp_path / "runtime"
    (seed / "424").mkdir(parents=True)
    (seed / "config").mkdir()
    (seed / "data" / "mod_dbs").mkdir(parents=True)
    (seed / "424" / "考勤-2026-3月份考勤统计表.xlsx").write_bytes(b"template")
    (seed / "config" / "sunbird-roster.json").write_text(
        '{"employees":[]}\n',
        encoding="utf-8",
    )
    (seed / "data" / "mod_dbs" / "taiyangniao_pro.db").write_bytes(b"db")
    monkeypatch.setenv("XCAGI_SUNBIRD_SEED_ROOT", str(seed))

    copied = sync_sunbird_delivery_files(runtime)

    assert copied == 0
    assert not runtime.exists()
    assert (seed / "data" / "mod_dbs" / "taiyangniao_pro.db").read_bytes() == b"db"


def test_sunbird_delivery_files_do_not_overwrite_existing_payload(tmp_path, monkeypatch):
    seed = tmp_path / "seed"
    runtime = tmp_path / "runtime"
    (seed / "424").mkdir(parents=True)
    (runtime / "424").mkdir(parents=True)
    (runtime / "config").mkdir()
    (runtime / "data" / "mod_dbs").mkdir(parents=True)
    template_name = "考勤-2026-3月份考勤统计表.xlsx"
    (seed / "424" / template_name).write_bytes(b"seed")
    (runtime / "424" / template_name).write_bytes(b"customer")
    (runtime / "config" / "sunbird-roster.json").write_text(
        '{"employees":[]}\n',
        encoding="utf-8",
    )
    (runtime / "data" / "mod_dbs" / "taiyangniao_pro.db").write_bytes(b"customer-db")
    monkeypatch.setenv("XCAGI_SUNBIRD_SEED_ROOT", str(seed))

    copied = sync_sunbird_delivery_files(runtime)

    assert copied == 0
    assert (runtime / "424" / template_name).read_bytes() == b"customer"


def test_sunbird_legacy_marker_does_not_enable_ownerless_copy(tmp_path, monkeypatch):
    seed = tmp_path / "seed"
    runtime = tmp_path / "runtime"
    (seed / "424").mkdir(parents=True)
    (runtime / "config").mkdir(parents=True)
    (seed / "424" / "考勤-2026-3月份考勤统计表.xlsx").write_bytes(b"template")
    (runtime / "config" / "sunbird-roster.applied").write_text(
        "already-applied\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("XCAGI_SUNBIRD_SEED_ROOT", str(seed))

    applied = apply_sunbird_roster_seed_if_needed(runtime)

    assert applied is False
    assert not (runtime / "424").exists()
    assert (runtime / "config" / "sunbird-roster.applied").read_text() == "already-applied\n"


def test_with_no_window_keeps_explicit_console_requests():
    assert no_console_children.with_no_window(0) == no_console_children.CREATE_NO_WINDOW
    assert no_console_children.with_no_window(0x00000200) == (
        0x00000200 | no_console_children.CREATE_NO_WINDOW
    )
    assert no_console_children.with_no_window(0x00000008) == 0x00000008
    assert no_console_children.with_no_window(0x00000010) == 0x00000010


def test_install_is_skipped_when_children_inherit_a_console(monkeypatch):
    monkeypatch.setattr(no_console_children, "_installed", False)
    monkeypatch.setattr(no_console_children, "needs_no_console_default", lambda: False)

    assert no_console_children.install_no_console_child_defaults() is False


def test_install_is_idempotent(monkeypatch):
    dummy = type("_DummyPopen", (), {"__init__": lambda self, *a, **k: None})
    monkeypatch.setattr(subprocess, "Popen", dummy)
    monkeypatch.setattr(no_console_children, "_installed", False)
    monkeypatch.setattr(no_console_children, "needs_no_console_default", lambda: True)

    assert no_console_children.install_no_console_child_defaults() is True
    patched_init = dummy.__init__

    assert no_console_children.install_no_console_child_defaults() is False
    assert dummy.__init__ is patched_init


def test_install_injects_creationflags_into_real_popen(monkeypatch):
    if sys.platform != "win32":
        pytest.skip("CREATE_NO_WINDOW is Windows-only")
    original_init = subprocess.Popen.__init__
    seen: list[int] = []

    def _spy(self, *args, creationflags=0, **kwargs):
        seen.append(creationflags)
        return original_init(self, *args, creationflags=creationflags, **kwargs)

    monkeypatch.setattr(subprocess.Popen, "__init__", _spy)
    monkeypatch.setattr(no_console_children, "_installed", False)
    monkeypatch.setattr(no_console_children, "needs_no_console_default", lambda: True)

    assert no_console_children.install_no_console_child_defaults() is True

    result = subprocess.run(
        [sys.executable, "-c", "print('ok')"],
        capture_output=True,
        text=True,
        timeout=120,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "ok"
    assert seen == [no_console_children.CREATE_NO_WINDOW]


def test_orm_reuses_explicit_desktop_postgres_profile(tmp_path, monkeypatch):
    import app.db as database

    monkeypatch.setenv("XCAGI_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("XCAGI_DESKTOP_MODE", "1")
    monkeypatch.setenv("DATABASE_URL", "sqlite:///:memory:")
    monkeypatch.setattr(database, "_get_test_db_manager", lambda: None)
    url = "postgresql+psycopg://user:secret@db/company"
    path, _ = save_profile(
        tmp_path, {"mode": "remote", "remote": {"enabled": True, "database_url": url}}
    )
    original = path.read_bytes()
    assert database._get_database_url() == url
    assert path.read_bytes() == original
    assert os.environ["DATABASE_URL"] == url


@pytest.mark.parametrize(
    "raw",
    [
        "{broken",
        "[]",
        '{"mode":"remote","remote":{"enabled":true,"database_url":"invalid-secret"}}',
    ],
)
def test_existing_invalid_database_profile_never_silently_selects_a_new_store(
    tmp_path, monkeypatch, raw
):
    monkeypatch.setenv("DATABASE_URL", "postgresql://user:secret@current/company")
    path = tmp_path / "config" / "database.json"
    path.parent.mkdir()
    path.write_text(raw)
    original = dict(os.environ)
    with pytest.raises(RuntimeError, match="核对") as error:
        apply_database_profile_to_env(tmp_path, local_sqlite_url=sqlite_database_url(tmp_path))
    assert dict(os.environ) == original
    assert path.read_text() == raw
    assert "secret" not in str(error.value)

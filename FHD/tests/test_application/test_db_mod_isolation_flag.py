"""Mod 分库开关与 ORM 路由一致性。"""

from __future__ import annotations

import importlib.util
import os
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[2]
_DB_MOD = _REPO / "app/db/__init__.py"
_spec = importlib.util.spec_from_file_location("db_mod_isolation_test", _DB_MOD)
assert _spec and _spec.loader
db_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(db_mod)


def test_sqlite_mod_suffix_disabled_when_isolated_flag_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XCAGI_MOD_ISOLATED_DATABASES", "0")
    monkeypatch.setenv("DATABASE_URL", "sqlite:///tmp/xcagi.db")
    from app.request_active_mod_ctx import reset_request_active_mod_id, set_request_active_mod_id

    token = set_request_active_mod_id("xcagi-planner-bridge")
    try:
        url = db_mod._database_url_for_active_mod("sqlite:///tmp/xcagi.db")
    finally:
        reset_request_active_mod_id(token)
    assert url == "sqlite:///tmp/xcagi.db"


@pytest.mark.parametrize("adapter", ["orm", "sync"])
@pytest.mark.parametrize(
    "legacy",
    [
        {"XCAGI_MOD_ISOLATED_DATABASES": "1"},
        {"XCAGI_MOD_DATABASE_URLS": '{"sales":"postgresql://u:secret@host/sales"}'},
        {"XCAGI_MOD_DATABASE_URLS": "invalid-json"},
        {"XCAGI_MOD_DATABASE_URL_SALES": "sqlite:///sales.db"},
    ],
)
def test_shared_business_database_refuses_unreconciled_legacy_config(
    monkeypatch, tmp_path, adapter, legacy
):
    from app.infrastructure.db.mod_database_url import resolve_database_url_for_active_mod

    for key, value in legacy.items():
        monkeypatch.setenv(key, value)
    before = dict(os.environ)
    resolve = (
        db_mod._database_url_for_active_mod
        if adapter == "orm"
        else resolve_database_url_for_active_mod
    )
    with pytest.raises(RuntimeError, match="备份.*人工核对") as exc:
        resolve(f"sqlite:///{tmp_path}/xcagi.db")
    assert "secret" not in str(exc.value)
    assert dict(os.environ) == before
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("adapter", ["orm", "sync"])
def test_shared_business_database_preserves_old_mod_file(monkeypatch, tmp_path, adapter):
    from app.infrastructure.db.mod_database_url import resolve_database_url_for_active_mod

    monkeypatch.setenv("XCAGI_MOD_ISOLATED_DATABASES", "0")
    legacy = tmp_path / "xcagi__sales.db"
    legacy.write_bytes(b"original customer data")
    resolve = (
        db_mod._database_url_for_active_mod
        if adapter == "orm"
        else resolve_database_url_for_active_mod
    )
    with pytest.raises(RuntimeError, match="备份.*人工核对"):
        resolve(f"sqlite:///{tmp_path}/xcagi.db")
    assert legacy.read_bytes() == b"original customer data"
    assert not (tmp_path / "xcagi.db").exists()

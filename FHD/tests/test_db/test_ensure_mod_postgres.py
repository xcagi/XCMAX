"""Retired Mod provisioning preserves data and never issues PostgreSQL DDL."""

import os
import runpy
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from app.db.ensure_mod_postgres import ensure_postgres_per_mod_databases


@pytest.mark.parametrize(
    "legacy",
    [
        {"XCAGI_MOD_ISOLATED_DATABASES": "1"},
        {"XCAGI_MOD_ISOLATED_DATABASES": "true"},
        {"XCAGI_MOD_ISOLATED_DATABASES": "yes"},
        {"XCAGI_MOD_ISOLATED_DATABASES": "on"},
        {"XCAGI_MOD_DATABASE_URLS": '{"sales":"postgresql://u:private@db/sales"}'},
        {"XCAGI_MOD_DATABASE_URL_SALES": "postgresql://u:private@db/sales"},
    ],
)
@pytest.mark.parametrize("skip", ["0", "1"])
def test_legacy_configuration_blocks_before_any_database_access(tmp_path, legacy, skip):
    original = tmp_path / "existing-enterprise-data.db"
    original.write_bytes(b"must remain byte-for-byte unchanged")
    with (
        patch.dict(
            os.environ,
            {
                "DATABASE_URL": "postgresql://u:private@db/company",
                "XCAGI_DATA_DIR": str(tmp_path),
                "FHD_SKIP_MOD_DB_CREATE": skip,
                **legacy,
            },
            clear=True,
        ),
        patch(
            "sqlalchemy.create_engine", side_effect=AssertionError("database access is forbidden")
        ) as connect,
        patch(
            "subprocess.run", side_effect=AssertionError("migration subprocess is forbidden")
        ) as migrate,
    ):
        with pytest.raises(RuntimeError, match="人工核对") as error:
            ensure_postgres_per_mod_databases(mod_ids=["sales"], migrate_new=True)
        assert "private" not in str(error.value)
    connect.assert_not_called()
    migrate.assert_not_called()
    assert original.read_bytes() == b"must remain byte-for-byte unchanged"
    assert list(tmp_path.iterdir()) == [original]


def test_retired_provisioning_is_noop_for_shared_enterprise_database(tmp_path):
    with (
        patch.dict(
            os.environ,
            {"DATABASE_URL": "postgresql://u:private@db/company", "XCAGI_DATA_DIR": str(tmp_path)},
            clear=True,
        ),
        patch(
            "sqlalchemy.create_engine", side_effect=AssertionError("CREATE/DROP cannot be issued")
        ) as connect,
        patch("subprocess.run", side_effect=AssertionError("no per-Mod migration")) as migrate,
    ):
        assert ensure_postgres_per_mod_databases(mod_ids=["sales", "erp"], migrate_new=True) == []
    connect.assert_not_called()
    migrate.assert_not_called()
    assert list(tmp_path.iterdir()) == []


def test_existing_legacy_file_is_not_cloned_or_deleted(tmp_path, monkeypatch):
    legacy = tmp_path / "products__sales.db"
    legacy.write_bytes(b"unreconciled customer rows")
    monkeypatch.setenv("XCAGI_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("XCAGI_MOD_ISOLATED_DATABASES", "0")
    with pytest.raises(RuntimeError, match="人工核对"):
        ensure_postgres_per_mod_databases(mod_ids=["sales"])
    assert legacy.read_bytes() == b"unreconciled customer rows"
    assert list(tmp_path.iterdir()) == [legacy]


@pytest.mark.parametrize("script", ["bootstrap_mod_dbs.py", "migrate_mod_dbs.py"])
def test_retired_cli_returns_nonzero_without_touching_data_or_config(
    tmp_path, monkeypatch, capsys, script
):
    monkeypatch.chdir(tmp_path)
    customer = tmp_path / "products__sales.db"
    customer.write_bytes(b"existing customer data")
    configuration = tmp_path / "database.json"
    configuration.write_bytes(b'{"legacy": true}')
    monkeypatch.setenv("DATABASE_URL", "postgresql://u:private@db/company")
    monkeypatch.setenv("XCAGI_MOD_ISOLATED_DATABASES", "1")
    monkeypatch.setattr(sys, "argv", [script, "--recreate", "sales"])
    before = dict(os.environ)
    with (
        patch(
            "sqlalchemy.create_engine", side_effect=AssertionError("no CREATE/DROP connection")
        ) as connect,
        patch("subprocess.run", side_effect=AssertionError("no migration subprocess")) as migrate,
        pytest.raises(SystemExit) as exit_status,
    ):
        runpy.run_path(
            str(Path(__file__).resolve().parents[2] / "scripts" / script), run_name="__main__"
        )
    assert exit_status.value.code == 2
    message = capsys.readouterr().err
    assert "已退役" in message and "人工核对" in message
    assert "private" not in message
    connect.assert_not_called()
    migrate.assert_not_called()
    assert dict(os.environ) == before
    assert customer.read_bytes() == b"existing customer data"
    assert configuration.read_bytes() == b'{"legacy": true}'
    assert set(tmp_path.iterdir()) == {customer, configuration}

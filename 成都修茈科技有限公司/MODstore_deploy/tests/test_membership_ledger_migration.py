"""Existing Alembic upgrades retain original contracts and cash-ledger evidence."""

import importlib.util
from pathlib import Path

import pytest
import sqlalchemy as sa

from alembic import command
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory
from modstore_server.models import Base

ROOT = Path(__file__).resolve().parents[1]
REVISION = "20261130_membership_contracts"


@pytest.fixture
def migration(monkeypatch):
    path = ROOT / "alembic/versions/20261130_membership_contracts.py"
    spec = importlib.util.spec_from_file_location("membership_ledger_migration", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    engine = sa.create_engine("sqlite:///:memory:")
    with engine.begin() as connection:
        monkeypatch.setattr(module, "op", Operations(MigrationContext.configure(connection)))
        yield module, connection
    engine.dispose()


def _legacy_billing(connection):
    for statement in (
        "CREATE TABLE transactions (id INTEGER PRIMARY KEY, user_id INTEGER, "
        "amount NUMERIC(12,2), txn_type VARCHAR(32))",
        "CREATE TABLE plan_templates (id VARCHAR(64) PRIMARY KEY, price NUMERIC(12,2))",
        "CREATE TABLE user_plans (id INTEGER PRIMARY KEY, plan_id VARCHAR(64))",
        "INSERT INTO transactions VALUES (7, 11, 100.25, 'topup')",
        "INSERT INTO plan_templates VALUES ('historical', 29.90)",
        "INSERT INTO user_plans VALUES (9, 'historical')",
    ):
        connection.exec_driver_sql(statement)


def test_revision_extends_only_the_existing_head():
    config = Config()
    config.set_main_option("script_location", str(ROOT / "alembic"))
    scripts = ScriptDirectory.from_config(config)
    assert scripts.get_heads() == [REVISION]
    assert scripts.get_revision(REVISION).down_revision == "20261124_model_concurrency"


def test_legacy_membership_columns_preserve_cash_and_never_infer_contracts(migration):
    module, connection = migration
    _legacy_billing(connection)
    module.upgrade()
    module.upgrade()
    row = connection.execute(sa.text("SELECT * FROM transactions")).mappings().one()
    assert dict(row) == {
        "id": 7,
        "user_id": 11,
        "amount": 100.25,
        "txn_type": "topup",
        "credit_source": "cash",
        "expires_at": None,
        "remaining_amount": None,
        "allocation_json": "{}",
    }
    assert tuple(connection.execute(sa.text("SELECT * FROM plan_templates")).one()) == (
        "historical",
        29.90,
        "",
    )
    assert tuple(connection.execute(sa.text("SELECT * FROM user_plans")).one()) == (
        9,
        "historical",
        "",
        "",
    )
    indexes = sa.inspect(connection).get_indexes("user_plans")
    assert [(index["name"], index["column_names"]) for index in indexes] == [
        ("ix_user_plans_source_order_id", ["source_order_id"])
    ]


def test_partially_migrated_ledger_keeps_existing_sources_and_contracts(migration):
    module, connection = migration
    _legacy_billing(connection)
    connection.exec_driver_sql(
        "ALTER TABLE transactions ADD COLUMN credit_source VARCHAR(16) DEFAULT 'cash'"
    )
    connection.exec_driver_sql("UPDATE transactions SET credit_source='membership'")
    connection.exec_driver_sql("ALTER TABLE user_plans ADD COLUMN membership_contract_json TEXT")
    connection.execute(
        sa.text("UPDATE user_plans SET membership_contract_json=:value"),
        {"value": '{"version":1}'},
    )
    module.upgrade()
    assert connection.scalar(sa.text("SELECT credit_source FROM transactions")) == "membership"
    assert connection.scalar(sa.text("SELECT membership_contract_json FROM user_plans")) == (
        '{"version":1}'
    )
    assert connection.scalar(sa.text("SELECT amount FROM transactions")) == 100.25


def test_new_model_schema_is_unchanged_by_repeat_migration(migration):
    module, connection = migration
    Base.metadata.create_all(connection)
    before = {
        name: sa.inspect(connection).get_columns(name)
        for name in ("transactions", "plan_templates", "user_plans")
    }
    module.upgrade()
    module.upgrade()
    after = {
        name: sa.inspect(connection).get_columns(name)
        for name in ("transactions", "plan_templates", "user_plans")
    }

    # Type objects are newly reflected; compare their SQL and all other metadata.
    def normalize(tables):
        return {
            name: [{**column, "type": str(column["type"])} for column in columns]
            for name, columns in tables.items()
        }

    assert normalize(after) == normalize(before)


def test_module_only_database_does_not_gain_partial_billing_tables(migration):
    module, connection = migration
    connection.exec_driver_sql("CREATE TABLE original_module (id INTEGER PRIMARY KEY)")
    connection.exec_driver_sql("INSERT INTO original_module VALUES (4)")
    module.upgrade()
    assert sa.inspect(connection).get_table_names() == ["original_module"]
    assert connection.scalar(sa.text("SELECT id FROM original_module")) == 4


def test_failed_column_addition_propagates_and_can_resume_without_losing_money(
    migration, monkeypatch
):
    module, connection = migration
    _legacy_billing(connection)
    add_column = module.op.add_column

    def fail_expiry(table, column, **kwargs):
        if column.name == "expires_at":
            raise RuntimeError("synthetic migration failure")
        return add_column(table, column, **kwargs)

    monkeypatch.setattr(module.op, "add_column", fail_expiry)
    with pytest.raises(RuntimeError, match="synthetic migration failure"):
        module.upgrade()
    assert connection.scalar(sa.text("SELECT amount FROM transactions")) == 100.25
    monkeypatch.setattr(module.op, "add_column", add_column)
    module.upgrade()
    assert connection.scalar(sa.text("SELECT credit_source FROM transactions")) == "cash"
    assert connection.scalar(sa.text("SELECT amount FROM transactions")) == 100.25


def test_downgrade_refuses_to_discard_original_financial_evidence(migration):
    module, connection = migration
    _legacy_billing(connection)
    module.upgrade()
    connection.execute(
        sa.text("UPDATE transactions SET allocation_json=:value"),
        {"value": '[{"lot_id":7}]'},
    )
    with pytest.raises(RuntimeError, match="financial_evidence"):
        module.downgrade()
    assert connection.scalar(sa.text("SELECT allocation_json FROM transactions")) == (
        '[{"lot_id":7}]'
    )


@pytest.mark.parametrize("legacy", [False, True], ids=["empty", "legacy"])
def test_original_alembic_cli_persists_revision_and_preserves_rows(tmp_path, monkeypatch, legacy):
    url = f"sqlite:///{tmp_path / 'upgrade.sqlite'}"
    monkeypatch.setenv("MODSTORE_DATABASE_URL", url)
    config = Config()
    config.set_main_option("script_location", str(ROOT / "alembic"))
    config.set_main_option("sqlalchemy.url", url)
    engine = sa.create_engine(url)
    if legacy:
        with engine.begin() as connection:
            _legacy_billing(connection)
        command.stamp(config, "20261124_model_concurrency")
    command.upgrade(config, "head")
    command.upgrade(config, "head")
    with engine.connect() as connection:
        assert connection.scalar(sa.text("SELECT version_num FROM alembic_version")) == REVISION
        assert {
            column["name"] for column in sa.inspect(connection).get_columns("transactions")
        } >= {"credit_source", "expires_at", "remaining_amount", "allocation_json"}
        if legacy:
            assert tuple(
                connection.execute(
                    sa.text("SELECT id, amount, credit_source, remaining_amount FROM transactions")
                ).one()
            ) == (7, 100.25, "cash", None)
            assert (
                connection.scalar(sa.text("SELECT membership_contract_json FROM user_plans")) == ""
            )
    engine.dispose()

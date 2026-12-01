from __future__ import annotations

import importlib.util
import os
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import command
from alembic.config import Config
from scripts.upgrade_database import (
    LEGACY_BASELINE_COLUMNS,
    legacy_baseline_gaps,
    upgrade_database,
)


class _Inspector:
    def __init__(self, columns: dict[str, set[str]]) -> None:
        self.columns = columns

    def get_table_names(self) -> list[str]:
        return list(self.columns)

    def get_columns(self, table_name: str) -> list[dict[str, object]]:
        return [{"name": name} for name in self.columns[table_name]]


def _complete_baseline() -> dict[str, set[str]]:
    return {table: set(columns) for table, columns in LEGACY_BASELINE_COLUMNS.items()}


def test_legacy_baseline_accepts_complete_schema() -> None:
    assert legacy_baseline_gaps(_Inspector(_complete_baseline())) == []


def test_legacy_baseline_fails_closed_for_missing_table_and_column() -> None:
    columns = _complete_baseline()
    columns.pop("employee_trigger_bindings")
    columns["users"].remove("is_enterprise")

    assert legacy_baseline_gaps(_Inspector(columns)) == [
        "users.is_enterprise",
        "employee_trigger_bindings",
    ]


def test_account_lifecycle_backfill_uses_cross_dialect_booleans() -> None:
    migration_path = (
        Path(__file__).resolve().parents[1]
        / "alembic/versions/20260815_account_registration_lifecycle.py"
    )
    spec = importlib.util.spec_from_file_location("account_lifecycle_migration", migration_path)
    assert spec is not None and spec.loader is not None
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    executed: list[object] = []
    migration._columns = lambda: {"account_state", "is_admin", "is_enterprise"}
    migration._indexes = lambda: {"ix_users_account_state"}
    migration.op = SimpleNamespace(execute=executed.append)

    migration.upgrade()

    assert len(executed) == 1
    sql = str(
        executed[0].compile(
            dialect=postgresql.dialect(),
            compile_kwargs={"literal_binds": True},
        )
    )
    assert "users.is_admin IS true" in sql
    assert "users.is_enterprise IS true" in sql


@pytest.fixture(params=["sqlite", "postgresql"])
def membership_database(request, tmp_path, monkeypatch):
    """Use the original migration entry point and a disposable database/schema."""
    admin = None
    schema = ""
    if request.param == "postgresql":
        dsn = os.environ.get("RETORT_TEST_POSTGRES_DSN", "")
        if not dsn:
            pytest.skip("isolated PostgreSQL required")
        original = sa.engine.make_url(dsn)
        admin = sa.create_engine(original, poolclass=sa.pool.NullPool)
        schema = "membership_upgrade_" + uuid4().hex
        with admin.begin() as connection:
            connection.exec_driver_sql(f'CREATE SCHEMA "{schema}"')
        options = (str(original.query.get("options", "")) + f" -csearch_path={schema}").strip()
        url = original.update_query_dict({"options": options})
    else:
        url = sa.engine.make_url(f"sqlite:///{tmp_path / 'membership.sqlite'}")
    engine = sa.create_engine(url, poolclass=sa.pool.NullPool)
    import logging.config

    original_file_config = logging.config.fileConfig
    monkeypatch.setattr(
        logging.config,
        "fileConfig",
        lambda fname, defaults=None, disable_existing_loggers=False, encoding=None: original_file_config(
            fname, defaults=defaults, disable_existing_loggers=False, encoding=encoding
        ),
    )
    root = Path(__file__).resolve().parents[1]
    cfg = Config(str(root / "alembic.ini"))
    cfg.set_main_option("script_location", str(root / "alembic"))
    monkeypatch.setenv("MODSTORE_DATABASE_URL", url.render_as_string(hide_password=False))
    try:
        yield SimpleNamespace(engine=engine, cfg=cfg, config_path=root / "alembic.ini")
    finally:
        engine.dispose()
        if admin is not None:
            try:
                with admin.begin() as connection:
                    connection.exec_driver_sql(f'DROP SCHEMA "{schema}" CASCADE')
            finally:
                admin.dispose()


def _seed_membership_legacy(database, *, stamp=True):
    # Deliberately create the old tables, not current ORM metadata: otherwise
    # create_all would conceal the missing legacy column migration.
    with database.engine.begin() as connection:
        for statement in (
            "CREATE TABLE users (id INTEGER PRIMARY KEY, balance NUMERIC(12,2), preferences TEXT)",
            "CREATE TABLE transactions (id INTEGER PRIMARY KEY, user_id INTEGER, "
            "amount NUMERIC(12,2), txn_type VARCHAR(32), idempotency_key VARCHAR(128))",
            "CREATE TABLE plan_templates (id VARCHAR(64) PRIMARY KEY, name VARCHAR(128), "
            "price NUMERIC(12,2), features_json TEXT, quotas_json TEXT)",
            "CREATE TABLE user_plans (id INTEGER PRIMARY KEY, user_id INTEGER, "
            "plan_id VARCHAR(64), auto_renew BOOLEAN NOT NULL DEFAULT TRUE)",
            "CREATE TABLE payment_fulfilment_receipts (order_no VARCHAR(128) PRIMARY KEY, "
            "payload_sha256 VARCHAR(64), completed_at TIMESTAMP)",
            "INSERT INTO users VALUES (7, 25.50, 'kept-preferences')",
            "INSERT INTO transactions VALUES (9, 7, 19.50, 'charge', 'kept-idempotency')",
            "INSERT INTO plan_templates VALUES ('original', 'Original plan', 99.95, "
            "'[\"kept-feature\"]', '{\"kept-quota\":3}')",
            "INSERT INTO user_plans VALUES (11, 7, 'original', TRUE)",
            "INSERT INTO payment_fulfilment_receipts VALUES "
            "('original-order', 'kept-contract-digest', '2026-11-20 12:00:00')",
        ):
            connection.exec_driver_sql(statement)
    if stamp:
        command.stamp(database.cfg, "20261124_model_concurrency")


def _original_membership_rows(engine):
    columns = {
        "users": "id, balance, preferences",
        "transactions": "id, user_id, amount, txn_type, idempotency_key",
        "plan_templates": "id, name, price, features_json, quotas_json",
        "user_plans": "id, user_id, plan_id, auto_renew",
        "payment_fulfilment_receipts": "order_no, payload_sha256, completed_at",
    }
    with engine.connect() as connection:
        return {
            table: [
                tuple(row) for row in connection.exec_driver_sql(f"SELECT {names} FROM {table}")
            ]
            for table, names in columns.items()
        }


def test_membership_upgrade_preserves_legacy_financial_rows_and_replays(membership_database):
    database = membership_database
    _seed_membership_legacy(database)
    before = _original_membership_rows(database.engine)

    assert upgrade_database(database.config_path) == ("20261130_membership_contracts",)
    assert upgrade_database(database.config_path) == ("20261130_membership_contracts",)

    assert _original_membership_rows(database.engine) == before
    with database.engine.connect() as connection:
        assert connection.exec_driver_sql(
            "SELECT credit_source, expires_at, remaining_amount, allocation_json FROM transactions"
        ).one() == ("cash", None, None, "{}")
        assert (
            connection.exec_driver_sql(
                "SELECT membership_contract_json FROM plan_templates"
            ).scalar_one()
            == ""
        )
        assert connection.exec_driver_sql(
            "SELECT source_order_id, membership_contract_json FROM user_plans"
        ).one() == ("", "")
        assert "ix_user_plans_source_order_id" in {
            index["name"] for index in sa.inspect(connection).get_indexes("user_plans")
        }


def test_membership_upgrade_retains_already_present_contracts(membership_database):
    database = membership_database
    _seed_membership_legacy(database)
    with database.engine.begin() as connection:
        connection.exec_driver_sql("ALTER TABLE transactions ADD COLUMN credit_source VARCHAR(16)")
        connection.exec_driver_sql("UPDATE transactions SET credit_source = 'legacy-source'")
        connection.exec_driver_sql(
            "ALTER TABLE plan_templates ADD COLUMN membership_contract_json TEXT"
        )
        connection.exec_driver_sql(
            'UPDATE plan_templates SET membership_contract_json = \'{"contract":"kept"}\''
        )
        connection.exec_driver_sql("ALTER TABLE user_plans ADD COLUMN source_order_id VARCHAR(64)")
        connection.exec_driver_sql("UPDATE user_plans SET source_order_id = 'original-order'")
        connection.exec_driver_sql(
            "CREATE INDEX ix_user_plans_source_order_id ON user_plans (source_order_id)"
        )
    before = _original_membership_rows(database.engine)

    assert upgrade_database(database.config_path) == ("20261130_membership_contracts",)
    assert _original_membership_rows(database.engine) == before
    with database.engine.connect() as connection:
        assert (
            connection.exec_driver_sql("SELECT credit_source FROM transactions").scalar_one()
            == "legacy-source"
        )
        assert (
            connection.exec_driver_sql(
                "SELECT membership_contract_json FROM plan_templates"
            ).scalar_one()
            == '{"contract":"kept"}'
        )
        assert (
            connection.exec_driver_sql("SELECT source_order_id FROM user_plans").scalar_one()
            == "original-order"
        )
        assert (
            len(
                [
                    index
                    for index in sa.inspect(connection).get_indexes("user_plans")
                    if index["name"] == "ix_user_plans_source_order_id"
                ]
            )
            == 1
        )


def test_membership_upgrade_rejects_unverified_unversioned_schema(membership_database):
    database = membership_database
    _seed_membership_legacy(database, stamp=False)
    before = _original_membership_rows(database.engine)

    with pytest.raises(RuntimeError, match="legacy_schema_baseline_mismatch"):
        upgrade_database(database.config_path)

    assert _original_membership_rows(database.engine) == before
    assert "alembic_version" not in sa.inspect(database.engine).get_table_names()
    assert "credit_source" not in {
        column["name"] for column in sa.inspect(database.engine).get_columns("transactions")
    }


def test_membership_migration_failure_keeps_original_rows_and_can_retry(membership_database):
    database = membership_database
    _seed_membership_legacy(database)
    before = _original_membership_rows(database.engine)
    fired = []

    def fail_mid_migration(_connection, _cursor, statement, _parameters, _context, _many):
        if _connection.engine.url != database.engine.url:
            return
        if "alter table user_plans add column" in statement.lower():
            fired.append(statement)
            raise RuntimeError("injected_membership_migration_failure")

    sa.event.listen(sa.engine.Engine, "before_cursor_execute", fail_mid_migration)
    try:
        with pytest.raises(RuntimeError, match="injected_membership_migration_failure"):
            upgrade_database(database.config_path)
    finally:
        sa.event.remove(sa.engine.Engine, "before_cursor_execute", fail_mid_migration)

    assert fired
    assert _original_membership_rows(database.engine) == before
    with database.engine.connect() as connection:
        assert (
            connection.exec_driver_sql("SELECT version_num FROM alembic_version").scalar_one()
            == "20261124_model_concurrency"
        )
    if database.engine.dialect.name == "postgresql":
        assert "credit_source" not in {
            column["name"] for column in sa.inspect(database.engine).get_columns("transactions")
        }
    assert upgrade_database(database.config_path) == ("20261130_membership_contracts",)
    assert _original_membership_rows(database.engine) == before


def test_membership_downgrade_cannot_drop_financial_evidence(membership_database):
    database = membership_database
    _seed_membership_legacy(database)
    upgrade_database(database.config_path)
    before = _original_membership_rows(database.engine)

    with pytest.raises(RuntimeError, match="would_remove_financial_evidence"):
        command.downgrade(database.cfg, "20261124_model_concurrency")

    assert _original_membership_rows(database.engine) == before
    with database.engine.connect() as connection:
        assert (
            connection.exec_driver_sql("SELECT version_num FROM alembic_version").scalar_one()
            == "20261130_membership_contracts"
        )
        assert "remaining_amount" in {
            column["name"] for column in sa.inspect(connection).get_columns("transactions")
        }

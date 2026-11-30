"""Preservation contracts for the existing migration CLI.

SQLite supplies real source files, target transactions and constraints locally.
Only PostgreSQL metadata/lock statements are adapted; these tests are not PG
acceptance. The opt-in PostgreSQL cases below use a dedicated test database.
"""

from __future__ import annotations

import importlib.util
import os
import sqlite3
import sys
import uuid
from contextlib import contextmanager
from pathlib import Path

import pytest
from sqlalchemy import (
    CHAR,
    JSON,
    Column,
    DateTime,
    Float,
    Integer,
    MetaData,
    Numeric,
    Table,
    Uuid,
    create_engine,
    event,
    inspect,
    select,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.engine import make_url

SCRIPT = Path(__file__).resolve().parents[2] / "scripts/migrate_sqlite_to_postgres.py"
SPEC = importlib.util.spec_from_file_location("sqlite_pg_migration", SCRIPT)
migration = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(migration)
TEST_URL = "postgresql+psycopg://migration:private-password@localhost/migration_test"


class _Result:
    def __init__(self, value):
        self.value = value

    def scalar(self):
        return self.value

    scalar_one = scalar

    def mappings(self):
        return self

    def first(self):
        return self.value


class _Connection:
    def __init__(self, raw, target):
        self.raw = raw
        self.target = target

    def __getattr__(self, key):
        return getattr(self.raw, key)

    def execute(self, statement, parameters=None):
        sql = str(statement)
        self.target.statements.append(sql)
        if "to_regclass(:table_name)" in sql:
            return _Result(inspect(self.raw).has_table(parameters["table_name"]))
        if sql.startswith("TRUNCATE TABLE "):
            # Reproduce the old CLI's destructive behavior in an isolated DB.
            table = sql.removeprefix("TRUNCATE TABLE ").split(" RESTART ")[0]
            return self.raw.exec_driver_sql("DELETE FROM " + table)
        if "pg_catalog.pg_class" in sql and "pg_catalog.pg_trigger" in sql:
            return _Result(self.target.relation)
        if "pg_catalog.pg_sequence" in sql:
            return _Result(self.target.sequence)
        return self.raw.execute(statement, parameters or {})

    def exec_driver_sql(self, sql):
        self.target.statements.append(sql)
        if sql.startswith(("SET ", "LOCK TABLE ", "ALTER SEQUENCE ")):
            return _Result(None)
        return self.raw.exec_driver_sql(sql)


class _Target:
    def __init__(self, path):
        self.engine = create_engine(f"sqlite:///{path}")
        self.statements = []
        self.relation = {
            "relkind": "r",
            "relrowsecurity": False,
            "relispartition": False,
            "inherited": False,
            "user_triggers": False,
        }
        self.sequence = None

    @contextmanager
    def connect(self):
        with self.engine.connect() as conn:
            yield _Connection(conn, self)

    @contextmanager
    def begin(self):
        with self.engine.begin() as conn:
            yield _Connection(conn, self)

    def dispose(self):
        self.engine.dispose()

    def rows(self, table):
        with self.engine.connect() as conn:
            return conn.exec_driver_sql(f'SELECT * FROM "{table}"').all()


@pytest.fixture
def databases(tmp_path, monkeypatch):
    source = tmp_path / "source.sqlite3"
    with sqlite3.connect(source) as conn:
        conn.executescript(
            "CREATE TABLE alpha (id INTEGER PRIMARY KEY, name TEXT);"
            "INSERT INTO alpha VALUES (9, 'private customer row');"
            "CREATE TABLE beta (id INTEGER PRIMARY KEY, name TEXT);"
            "INSERT INTO beta VALUES (10, 'second row');"
        )
    target = _Target(tmp_path / "target.sqlite3")
    with target.engine.begin() as conn:
        conn.exec_driver_sql("CREATE TABLE alpha (id INTEGER PRIMARY KEY, name TEXT)")
        conn.exec_driver_sql("CREATE TABLE beta (id INTEGER PRIMARY KEY, name TEXT)")
    monkeypatch.setattr(migration, "create_engine", lambda *a, **k: target)
    monkeypatch.setattr(migration, "inspect", lambda conn: inspect(conn.raw))

    def run(*args):
        monkeypatch.setattr(
            sys,
            "argv",
            [
                str(SCRIPT),
                "--sqlite-path",
                str(source),
                "--database-url",
                TEST_URL,
                *map(str, args),
            ],
        )
        return migration.main()

    yield source, target, run, tmp_path / "backup.sqlite3"
    target.dispose()


def test_default_invocation_is_read_only(databases):
    source, target, run, backup = databases
    original = source.read_bytes()
    result = run()
    assert target.rows("alpha") == []
    assert target.rows("beta") == []
    assert source.read_bytes() == original and not backup.exists()
    assert not any(
        sql.startswith(("INSERT ", "UPDATE ", "DELETE ", "TRUNCATE ")) for sql in target.statements
    )
    assert result == 0


def test_existing_target_rows_are_preserved(databases):
    _, target, run, _ = databases
    with target.engine.begin() as conn:
        conn.exec_driver_sql("INSERT INTO alpha VALUES (1, 'existing customer')")
    result = run()
    assert target.rows("alpha") == [(1, "existing customer")]
    assert target.rows("beta") == []
    assert result != 0


def test_missing_target_table_is_failure_even_for_empty_source(databases):
    source, target, run, _ = databases
    with sqlite3.connect(source) as conn:
        conn.execute("CREATE TABLE required_empty (id INTEGER)")
    assert run() != 0
    assert target.rows("alpha") == []


def test_failure_in_later_table_cannot_commit_earlier_table(databases, capsys):
    _, target, run, backup = databases
    with target.engine.begin() as conn:
        conn.exec_driver_sql("DROP TABLE beta")
        conn.exec_driver_sql(
            "CREATE TABLE beta (id INTEGER PRIMARY KEY, name TEXT CHECK (name = 'allowed'))"
        )
    assert run("--execute", "--backup-path", backup) != 0
    assert target.rows("alpha") == []
    assert target.rows("beta") == []
    output = capsys.readouterr()
    assert "second row" not in output.out + output.err
    assert "private-password" not in output.out + output.err


def test_schema_drift_is_not_silently_filtered(databases):
    _, target, run, _ = databases
    with target.engine.begin() as conn:
        conn.exec_driver_sql("DROP TABLE beta")
        conn.exec_driver_sql("CREATE TABLE beta (id INTEGER PRIMARY KEY)")
    assert run() != 0
    assert target.rows("alpha") == []


def test_explicit_copy_preserves_source_and_readable_backup(databases, capsys):
    source, target, run, backup = databases
    original = source.read_bytes()
    assert run("--execute", "--backup-path", backup) == 0
    assert target.rows("alpha") == [(9, "private customer row")]
    assert target.rows("beta") == [(10, "second row")]
    assert source.read_bytes() == original
    with sqlite3.connect(backup) as conn:
        assert conn.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        assert conn.execute("SELECT * FROM alpha").fetchall() == target.rows("alpha")
    output = capsys.readouterr()
    assert "private-password" not in output.out + output.err
    assert "private customer row" not in output.out + output.err
    assert not any("TRUNCATE" in sql or "DELETE FROM" in sql for sql in target.statements)


@pytest.mark.skipif(os.name != "posix", reason="Windows file access uses ACLs, not POSIX mode bits")
def test_backup_does_not_relax_private_source_permissions(databases):
    source, _, run, backup = databases
    source.chmod(0o600)
    previous = os.umask(0o022)
    try:
        assert run("--execute", "--backup-path", backup) == 0
    finally:
        os.umask(previous)
    assert backup.stat().st_mode & 0o077 == 0


@pytest.mark.parametrize("mode", ["missing", "existing", "source"])
def test_execution_requires_a_new_independent_backup(databases, mode):
    source, target, run, backup = databases
    backup.write_bytes(b"previous verified backup")
    args = [] if mode == "missing" else ["--backup-path", source if mode == "source" else backup]
    assert run("--execute", *args) == 1
    assert target.statements == []
    assert backup.read_bytes() == b"previous verified backup"


def test_backup_must_be_reopened_successfully_before_target_writes(databases, monkeypatch):
    _, target, run, backup = databases
    connect = sqlite3.connect

    def fail_backup_readback(path, *args, **kwargs):
        if str(path).startswith(backup.resolve().as_uri()):
            raise sqlite3.DatabaseError("unreadable backup containing private information")
        return connect(path, *args, **kwargs)

    monkeypatch.setattr(migration.sqlite3, "connect", fail_backup_readback)
    assert run("--execute", "--backup-path", backup) == 1
    assert target.rows("alpha") == [] and target.rows("beta") == []
    assert backup.exists()  # Retain the newly created evidence for inspection.


@pytest.mark.parametrize(
    "unsafe", ["relrowsecurity", "relispartition", "inherited", "user_triggers"]
)
def test_unsupported_target_semantics_block_before_backup_or_writes(databases, unsafe):
    _, target, run, backup = databases
    target.relation[unsafe] = True
    assert run("--execute", "--backup-path", backup) == 1
    assert target.rows("alpha") == [] and not backup.exists()


def test_cyclic_foreign_keys_are_not_guessed(databases):
    _, target, run, backup = databases
    with target.engine.begin() as conn:
        conn.exec_driver_sql("DROP TABLE alpha")
        conn.exec_driver_sql("DROP TABLE beta")
        conn.exec_driver_sql(
            "CREATE TABLE alpha (id INTEGER PRIMARY KEY, name TEXT REFERENCES beta(name))"
        )
        conn.exec_driver_sql(
            "CREATE TABLE beta (id INTEGER PRIMARY KEY, name TEXT REFERENCES alpha(name))"
        )
    assert run("--execute", "--backup-path", backup) == 1
    assert not backup.exists() and target.rows("alpha") == []


@pytest.mark.parametrize("value,success", [(0, True), (1, True), (2, False), ("false", False)])
def test_boolean_values_cannot_silently_change_meaning(databases, value, success):
    source, target, run, backup = databases
    with sqlite3.connect(source) as conn:
        # TEXT affinity would turn even valid integers into strings; use a real boolean column.
        conn.execute("DROP TABLE beta")
        conn.execute("CREATE TABLE beta (id INTEGER PRIMARY KEY, name BOOLEAN)")
        conn.execute("INSERT INTO beta VALUES (?, ?)", (10, value))
    with target.engine.begin() as conn:
        conn.exec_driver_sql("DROP TABLE beta")
        conn.exec_driver_sql("CREATE TABLE beta (id INTEGER PRIMARY KEY, name BOOLEAN)")
    assert run("--execute", "--backup-path", backup) == (0 if success else 1)
    assert len(target.rows("alpha")) == (1 if success else 0)
    assert target.rows("beta") == ([(10, value)] if success else [])


@pytest.mark.parametrize(
    "raw,expected",
    [
        ('{"nested": [1, true]}', {"nested": [1, True]}),
        ('["a", {"b": 2}]', ["a", {"b": 2}]),
        (None, None),
        ("null", None),
        ('"literal"', "literal"),
        ("1.25", 1.25),
    ],
)
def test_typed_json_preserves_semantics_and_sql_null(databases, raw, expected):
    source, target, run, backup = databases
    with sqlite3.connect(source) as conn:
        conn.execute("UPDATE beta SET name=?", (raw,))
    with target.engine.begin() as conn:
        conn.exec_driver_sql("DROP TABLE beta")
        conn.exec_driver_sql("CREATE TABLE beta (id INTEGER PRIMARY KEY, name JSON)")
    assert run("--execute", "--backup-path", backup) == 0
    table = Table("beta", MetaData(), Column("name", JSON))
    with target.engine.connect() as conn:
        assert conn.execute(select(table.c.name)).scalar_one() == expected
        assert bool(conn.exec_driver_sql("SELECT name IS NULL FROM beta").scalar_one()) is (
            raw is None
        )


@pytest.mark.parametrize("raw", ['{"a": 1, "a": 2}', "NaN", "0.123456789012345678901", "not json"])
def test_lossy_or_invalid_json_blocks_read_only_preflight(databases, raw):
    source, target, run, backup = databases
    with sqlite3.connect(source) as conn:
        conn.execute("UPDATE beta SET name=?", (raw,))
    with target.engine.begin() as conn:
        conn.exec_driver_sql("DROP TABLE beta")
        conn.exec_driver_sql("CREATE TABLE beta (id INTEGER PRIMARY KEY, name JSON)")
    assert run() == 1
    assert target.rows("alpha") == [] and not backup.exists()


@pytest.mark.parametrize(
    "unsupported", [DateTime(), Numeric(18, 6), Float(), ARRAY(Integer), Uuid(), CHAR(8)]
)
def test_unverified_destination_types_block_before_writes(databases, monkeypatch, unsupported):
    _, target, run, backup = databases
    original = migration.inspect

    def reflected_type(conn):
        inspector = original(conn)
        columns = inspector.get_columns

        def get_columns(name, **kwargs):
            definitions = columns(name, **kwargs)
            if name == "beta":
                definitions[1]["type"] = unsupported
            return definitions

        inspector.get_columns = get_columns
        return inspector

    monkeypatch.setattr(migration, "inspect", reflected_type)
    assert run("--execute", "--backup-path", backup) == 1
    assert target.rows("alpha") == [] and not backup.exists()


def test_quoted_identifiers_are_copied_without_sql_interpolation(databases):
    source, target, run, backup = databases
    create = 'CREATE TABLE "odd""table" ("id""number" INTEGER)'
    with sqlite3.connect(source) as conn:
        conn.execute(create)
        conn.execute('INSERT INTO "odd""table" VALUES (7)')
    with target.engine.begin() as conn:
        conn.exec_driver_sql(create)
    assert run("--execute", "--backup-path", backup) == 0
    with target.engine.connect() as conn:
        assert conn.exec_driver_sql('SELECT * FROM "odd""table"').all() == [(7,)]


@pytest.mark.parametrize("change", [{"increment_by": 2}, {"cycle": True}, {"max_value": 9}])
def test_unsafe_sequence_restart_is_rejected(databases, change):
    source, target, _, _ = databases
    target.sequence = {
        "schema_name": "main",
        "sequence_name": "alpha_seq",
        "start_value": 1,
        "min_value": 1,
        "max_value": 100,
        "increment_by": 1,
        "cycle": False,
    }
    target.sequence.update(change)
    table = Table("alpha", MetaData(), Column("id", Integer), schema="main")
    with sqlite3.connect(source) as source_conn, target.connect() as target_conn:
        with pytest.raises(migration.MigrationBlocked):
            migration._sequence_restart(
                source_conn, target_conn, table, {"name": "id", "autoincrement": True}
            )
    assert not any(sql.startswith("ALTER ") for sql in target.statements)


def test_preflight_has_database_read_only_boundary_and_no_target_lock(databases):
    _, target, run, _ = databases
    assert run() == 0
    assert target.statements[0].endswith("READ ONLY")
    assert not any(sql.startswith(("LOCK TABLE", "ALTER ", "CREATE ")) for sql in target.statements)


def test_non_postgresql_destination_fails_before_connect(databases):
    _, target, run, _ = databases
    assert run("--database-url", "sqlite:///:memory:") == 1
    assert target.statements == []


@pytest.fixture
def postgres_migration_db(tmp_path):
    raw = os.getenv("XCAGI_TEST_AGENT_POSTGRES_URL") or os.getenv("XCAGI_TEST_POSTGRES_URL")
    if not raw:
        pytest.skip("BLOCKED: dedicated PostgreSQL service not configured")
    url = make_url(raw)
    if url.get_backend_name() != "postgresql" or not (url.database or "").endswith("_test"):
        pytest.fail("Migration acceptance requires a dedicated PostgreSQL database ending in _test")
    schema = "migration_" + uuid.uuid4().hex
    admin = create_engine(url, hide_parameters=True)
    with admin.begin() as conn:
        conn.exec_driver_sql(f'CREATE SCHEMA "{schema}"')
    scoped_url = url.update_query_dict({"options": f"-c search_path={schema}"})
    target = create_engine(scoped_url, hide_parameters=True)
    source = tmp_path / "source.sqlite3"
    with sqlite3.connect(source) as conn:
        conn.executescript(
            "CREATE TABLE alpha (id INTEGER PRIMARY KEY, name TEXT, payload TEXT, document TEXT);"
            "CREATE TABLE beta (id INTEGER PRIMARY KEY, name TEXT, payload TEXT, document TEXT);"
        )
        conn.execute(
            "INSERT INTO alpha VALUES (?, ?, ?, ?)",
            (9, "first", '{"nested": [1, true]}', '["a", {"b": 2}]'),
        )
        conn.execute("INSERT INTO beta VALUES (?, ?, ?, ?)", (20, "second", None, "null"))
    try:
        with target.begin() as conn:
            conn.exec_driver_sql(
                "CREATE TABLE alpha (id SERIAL PRIMARY KEY, name TEXT, payload JSON, document JSONB)"
            )
            conn.exec_driver_sql(
                "CREATE TABLE beta (id SERIAL PRIMARY KEY, name TEXT, payload JSON, document JSONB)"
            )
        yield source, target, scoped_url, schema, tmp_path / "backup.sqlite3"
    finally:
        target.dispose()
        with admin.begin() as conn:
            conn.exec_driver_sql(f'DROP SCHEMA "{schema}" CASCADE')
        admin.dispose()


class TestPostgresMigration:
    """Selected explicitly by the original Agent PostgreSQL CI job."""

    @staticmethod
    def run_cli(monkeypatch, source, target, url, backup):
        monkeypatch.setattr(migration, "create_engine", lambda *a, **k: target)
        monkeypatch.setattr(
            sys,
            "argv",
            [
                str(SCRIPT),
                "--sqlite-path",
                str(source),
                "--database-url",
                url.render_as_string(hide_password=False),
                "--execute",
                "--backup-path",
                str(backup),
            ],
        )
        return migration.main()

    def test_copy_and_following_generated_ids(self, postgres_migration_db, monkeypatch):
        source, target, url, _, backup = postgres_migration_db
        original = source.read_bytes()
        assert self.run_cli(monkeypatch, source, target, url, backup) == 0
        assert source.read_bytes() == original
        with target.begin() as conn:
            assert conn.execute(text("SELECT * FROM alpha")).all() == [
                (9, "first", {"nested": [1, True]}, ["a", {"b": 2}])
            ]
            assert conn.execute(
                text("SELECT json_typeof(payload), jsonb_typeof(document) FROM alpha")
            ).one() == ("object", "array")
            assert conn.execute(
                text("SELECT payload IS NULL, document IS NULL, jsonb_typeof(document) FROM beta")
            ).one() == (True, False, "null")
            assert (
                conn.execute(
                    text("INSERT INTO alpha (name) VALUES ('next') RETURNING id")
                ).scalar_one()
                == 10
            )
            assert (
                conn.execute(
                    text("INSERT INTO beta (name) VALUES ('next') RETURNING id")
                ).scalar_one()
                == 21
            )
        with sqlite3.connect(backup) as conn:
            assert conn.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
            assert conn.execute("SELECT * FROM beta").fetchall() == [(20, "second", None, "null")]

    @pytest.mark.parametrize("phase", ["later_table", "later_sequence"])
    def test_failure_rolls_back_all_tables_and_sequences(
        self, postgres_migration_db, monkeypatch, phase
    ):
        source, target, url, _, backup = postgres_migration_db
        if phase == "later_table":
            with target.begin() as conn:
                conn.exec_driver_sql("ALTER TABLE beta ADD CHECK (name = 'permitted')")
        alterations = []

        @event.listens_for(target, "before_cursor_execute")
        def fault_after_first_sequence_restart(
            conn, cursor, statement, parameters, context, executemany
        ):
            if statement.startswith("ALTER SEQUENCE "):
                alterations.append(statement)
                if phase == "later_sequence" and len(alterations) == 2:
                    conn.exec_driver_sql("SELECT 1 / 0")  # Real PG error in the same transaction.

        try:
            assert self.run_cli(monkeypatch, source, target, url, backup) == 1
        finally:
            event.remove(target, "before_cursor_execute", fault_after_first_sequence_restart)
        with target.connect() as conn:
            assert conn.execute(text("SELECT * FROM alpha")).all() == []
            assert conn.execute(text("SELECT * FROM beta")).all() == []
            for table in ("alpha", "beta"):
                assert conn.exec_driver_sql(
                    f"SELECT last_value, is_called FROM {table}_id_seq"
                ).one() == (1, False)
        assert len(alterations) == (2 if phase == "later_sequence" else 0)
        assert backup.is_file()

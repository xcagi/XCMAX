"""Preflight SQLite -> PostgreSQL without changing either database by default.

Explicit --execute requires a new --backup-path and an empty target schema.
Stop source/target application writers first; this CLI never switches profiles.
Only ordinary tables, identical column sets, acyclic foreign keys and ordinary
owned increment-one sequences are supported. Values are limited to integers,
variable text, binary, booleans and losslessly decoded JSON/JSONB. Date/time,
decimal/float, arrays and other unverified types block preflight: this is not a
complete customer migration. Unsupported schemas fail closed.
SQLite's backup API and SQLAlchemy's single transaction remain the copy engine.
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from contextlib import closing
from decimal import Decimal
from pathlib import Path

from sqlalchemy import (
    CHAR,
    JSON,
    Boolean,
    Column,
    Integer,
    LargeBinary,
    MetaData,
    String,
    Table,
    create_engine,
    func,
    inspect,
    select,
    text,
)
from sqlalchemy.engine import make_url
from sqlalchemy.exc import SQLAlchemyError

EXCLUDED_TABLES = {"sqlite_sequence", "alembic_version"}


class MigrationBlocked(ValueError):
    """A safe diagnostic code, never a driver error containing rows or a DSN."""


def _quoted(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _sqlite_tables(conn: sqlite3.Connection) -> list[str]:
    return [
        row[0]
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")
        if row[0] not in EXCLUDED_TABLES and not row[0].startswith("sqlite_")
    ]


def _ordinary_table(conn, reference: str) -> None:
    row = (
        conn.execute(
            text("""
            SELECT c.relkind, c.relrowsecurity, c.relispartition,
                EXISTS (SELECT 1 FROM pg_catalog.pg_inherits i
                        WHERE i.inhrelid = c.oid OR i.inhparent = c.oid) AS inherited,
                EXISTS (SELECT 1 FROM pg_catalog.pg_trigger t
                        WHERE t.tgrelid = c.oid AND NOT t.tgisinternal
                        AND t.tgenabled <> 'D') AS user_triggers
            FROM pg_catalog.pg_class c WHERE c.oid = to_regclass(:reference)
        """),
            {"reference": reference},
        )
        .mappings()
        .first()
    )
    if (
        not row
        or row["relkind"] != "r"
        or any(
            row[key] for key in ("relrowsecurity", "relispartition", "inherited", "user_triggers")
        )
    ):
        raise MigrationBlocked("unsupported_target_relation")


def _sequence_restart(source, conn, table, definition):
    if not (
        definition.get("autoincrement")
        or definition.get("identity")
        or "nextval(" in str(definition.get("default") or "")
    ):
        return None
    row = (
        conn.execute(
            text("""
            SELECT n.nspname AS schema_name, c.relname AS sequence_name,
                s.seqstart AS start_value, s.seqmin AS min_value, s.seqmax AS max_value,
                s.seqincrement AS increment_by, s.seqcycle AS cycle
            FROM pg_catalog.pg_sequence s
            JOIN pg_catalog.pg_class c ON c.oid = s.seqrelid
            JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
            WHERE s.seqrelid = CAST(pg_get_serial_sequence(:reference, :column_name) AS regclass)
        """),
            {
                "reference": f"{_quoted(table.schema)}.{_quoted(table.name)}",
                "column_name": definition["name"],
            },
        )
        .mappings()
        .first()
    )
    if not row or row["increment_by"] != 1 or row["cycle"]:
        raise MigrationBlocked("unsupported_target_sequence")
    maximum = source.execute(
        f"SELECT MAX({_quoted(definition['name'])}) FROM {_quoted(table.name)}"
    ).fetchone()[0]
    if maximum is not None and type(maximum) is not int:
        raise MigrationBlocked("non_integer_sequence_values")
    restart = max(row["start_value"], maximum + 1 if maximum is not None else row["start_value"])
    if not row["min_value"] <= restart <= row["max_value"]:
        raise MigrationBlocked("target_sequence_exhausted")
    # RESTART, unlike setval(), participates in the surrounding PG transaction.
    return f"{_quoted(row['schema_name'])}.{_quoted(row['sequence_name'])}", restart


def _preflight(source, conn, *, execute: bool):
    inspector = inspect(conn)
    schema = inspector.default_schema_name
    names = _sqlite_tables(source)
    if not names or not schema:
        raise MigrationBlocked("source_tables_or_target_schema_missing")
    targets = sorted(set(inspector.get_table_names(schema=schema)) - EXCLUDED_TABLES)
    if not set(names).issubset(targets):
        raise MigrationBlocked("required_target_table_missing")
    references = [f"{_quoted(schema)}.{_quoted(name)}" for name in targets]
    if execute:
        conn.exec_driver_sql("LOCK TABLE " + ", ".join(references) + " IN ACCESS EXCLUSIVE MODE")
    for reference in references:
        _ordinary_table(conn, reference)
        if conn.execute(text(f"SELECT EXISTS (SELECT 1 FROM {reference} LIMIT 1)")).scalar():
            raise MigrationBlocked("target_is_not_empty")
    ordered = inspector.get_sorted_table_and_fkc_names(schema=schema)
    if any(name is None and constraints for name, constraints in ordered):
        raise MigrationBlocked("cyclic_foreign_keys_require_controlled_migration")
    plans, sequences = [], []
    for name, _constraints in ordered:
        if name not in names:
            continue
        if any(
            fk["referred_table"] == name for fk in inspector.get_foreign_keys(name, schema=schema)
        ):
            raise MigrationBlocked("cyclic_foreign_keys_require_controlled_migration")
        columns = [
            column[0]
            for column in source.execute(f"SELECT * FROM {_quoted(name)} LIMIT 0").description
        ]
        definitions = inspector.get_columns(name, schema=schema)
        if set(columns) != {column["name"] for column in definitions}:
            raise MigrationBlocked("source_target_columns_differ")
        if any(
            column.get("computed")
            or (column.get("identity") or {}).get("always")
            or not isinstance(column["type"], (Boolean, Integer, String, LargeBinary, JSON))
            or isinstance(column["type"], CHAR)
            for column in definitions
        ):
            raise MigrationBlocked("unsupported_target_columns")
        destination_columns = []
        for column in definitions:
            column_type = column["type"].copy()
            if isinstance(column_type, JSON):
                column_type.none_as_null = True
            destination_columns.append(Column(column["name"], column_type))
        table = Table(
            name,
            MetaData(),
            *destination_columns,
            schema=schema,
        )
        count = sum(len(batch) for batch in _source_rows(source, table))
        plans.append((table, count))
        sequences.extend(
            restart
            for column in definitions
            if (restart := _sequence_restart(source, conn, table, column)) is not None
        )
    if {table.name for table, _ in plans} != set(names):
        raise MigrationBlocked("incomplete_table_plan")
    return plans, sequences


def _backup(source, path: Path, plans) -> None:
    # Exclusive creation prevents replacing an earlier backup, even an empty one.
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    os.close(fd)
    with closing(sqlite3.connect(path)) as backup:
        source.backup(backup)
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as backup:
        if backup.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            raise MigrationBlocked("backup_integrity_check_failed")
        if set(_sqlite_tables(backup)) != {table.name for table, _ in plans} or any(
            backup.execute(f"SELECT COUNT(*) FROM {_quoted(table.name)}").fetchone()[0] != count
            for table, count in plans
        ):
            raise MigrationBlocked("backup_readback_mismatch")


def _json_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise MigrationBlocked("duplicate_json_key")
        result[key] = value
    return result


def _json_value(raw: str):
    try:
        decoded = json.loads(raw, object_pairs_hook=_json_object)
        # Verify numeric meaning before JSON's ordinary float serializer runs.
        exact = json.loads(raw, parse_float=Decimal)
        round_trip = json.loads(json.dumps(decoded, allow_nan=False), parse_float=Decimal)
        if exact != round_trip:
            raise MigrationBlocked("json_numeric_precision_loss")
        return JSON.NULL if decoded is None else decoded
    except (ValueError, TypeError, RecursionError, OverflowError) as exc:
        raise MigrationBlocked("invalid_or_lossy_json_value") from exc


def _source_rows(source, table: Table):
    cursor = source.execute(f"SELECT * FROM {_quoted(table.name)}")
    columns = [column[0] for column in cursor.description]
    while rows := cursor.fetchmany(500):
        payload = [dict(zip(columns, row, strict=True)) for row in rows]
        for row in payload:
            for column in table.columns:
                value = row[column.name]
                if value is None:
                    continue
                if isinstance(column.type, JSON):
                    if not isinstance(value, str):
                        raise MigrationBlocked("json_text_required")
                    row[column.name] = _json_value(value)
                elif isinstance(column.type, Boolean):
                    if type(value) not in (int, bool) or value not in (0, 1):
                        raise MigrationBlocked("invalid_boolean_value")
                    row[column.name] = bool(value)
                elif isinstance(column.type, Integer) and type(value) is not int:
                    raise MigrationBlocked("integer_value_required")
                elif isinstance(column.type, String) and (
                    not isinstance(value, str)
                    or (column.type.length is not None and len(value) > column.type.length)
                ):
                    raise MigrationBlocked("lossless_text_value_required")
                elif isinstance(column.type, LargeBinary) and not isinstance(value, bytes):
                    raise MigrationBlocked("binary_value_required")
        yield payload


def _copy_table(source, conn, table: Table) -> int:
    count = 0
    for payload in _source_rows(source, table):
        conn.execute(table.insert(), payload)
        count += len(payload)
    return count


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sqlite-path", default=os.environ.get("SQLITE_PATH", "data/products.db"))
    parser.add_argument("--database-url", default=os.environ.get("DATABASE_URL", ""))
    parser.add_argument(
        "--execute",
        action="store_true",
        help="Copy only after quiescing application writers; never switches profiles",
    )
    parser.add_argument(
        "--backup-path", help="New SQLite backup file, required with --execute; never overwritten"
    )
    args = parser.parse_args()
    engine = None
    try:
        if not args.database_url or make_url(args.database_url).get_backend_name() != "postgresql":
            raise MigrationBlocked("postgresql_url_required")
        path = Path(args.sqlite_path).resolve(strict=True)
        if not path.is_file():
            raise MigrationBlocked("sqlite_source_file_required")
        backup_path = Path(args.backup_path).resolve() if args.backup_path else None
        if args.execute and (backup_path is None or backup_path == path or backup_path.exists()):
            raise MigrationBlocked("new_distinct_backup_path_required")
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as source:
            source.execute("PRAGMA query_only = ON")
            source.execute("BEGIN")
            if source.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
                raise MigrationBlocked("source_integrity_check_failed")
            engine = create_engine(args.database_url, pool_pre_ping=True, hide_parameters=True)
            with engine.connect() as conn, conn.begin():
                # Read committed observes writes that finish before our table
                # locks. An earlier repeatable snapshot could miss such rows.
                conn.exec_driver_sql(
                    "SET TRANSACTION ISOLATION LEVEL READ COMMITTED"
                    + ("" if args.execute else " READ ONLY")
                )
                conn.exec_driver_sql("SET LOCAL lock_timeout = '5s'")
                plans, sequences = _preflight(source, conn, execute=args.execute)
                if args.execute:
                    _backup(source, backup_path, plans)
                    for table, expected in plans:
                        if (
                            _copy_table(source, conn, table) != expected
                            or conn.scalar(select(func.count()).select_from(table)) != expected
                        ):
                            raise MigrationBlocked("copied_row_count_mismatch")
                    for sequence, restart in sequences:
                        conn.exec_driver_sql(f"ALTER SEQUENCE {sequence} RESTART WITH {restart}")
            phase = (
                "copy committed" if args.execute else "read-only preflight passed; nothing copied"
            )
            print(
                f"[migrate] {phase}; {len(plans)} tables, {sum(count for _, count in plans)} rows"
            )
            print(
                "[migrate] No profile switch. Independently reconcile backup and target before changing DATABASE_URL."
            )
        return 0
    except (OSError, ValueError, sqlite3.Error, SQLAlchemyError, ImportError) as exc:
        code = str(exc) if isinstance(exc, MigrationBlocked) else type(exc).__name__
        print(
            f"[migrate] FAILED: {code}. Preserve source and backup; reconcile target before retrying or switching profiles.",
            file=sys.stderr,
        )
        return 1
    finally:
        if engine is not None:
            engine.dispose()


if __name__ == "__main__":
    raise SystemExit(main())

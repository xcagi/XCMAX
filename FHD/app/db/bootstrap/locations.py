"""Desktop database locations and preservation of legacy SQLite seed files."""

from __future__ import annotations

import json
import os
import sqlite3
from collections.abc import Callable, Iterable, Mapping, MutableMapping, Sequence
from dataclasses import dataclass
from logging import Logger
from pathlib import Path
from typing import Any

from app.db.bootstrap.contracts import SqliteConnection
from app.utils.operational_errors import RECOVERABLE_ERRORS


def desktop_data_root(
    data_dir: str | None, environment: Mapping[str, str], app_data_dir: Callable[[], str]
) -> Path:
    return Path(data_dir or environment.get("XCAGI_DATA_DIR") or app_data_dir()).expanduser()


def create_desktop_business_tables(
    db_path: Path, connect: Callable[[Path], sqlite3.Connection]
) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with connect(db_path) as connection:
        connection.execute("""
            CREATE TABLE IF NOT EXISTS purchase_units (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                unit_name TEXT NOT NULL DEFAULT '', contact_person TEXT,
                contact_phone TEXT, address TEXT, is_active BOOLEAN DEFAULT 1,
                tenant_id INTEGER, unit_code TEXT NOT NULL DEFAULT '',
                created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT DEFAULT CURRENT_TIMESTAMP,
                version INTEGER NOT NULL DEFAULT 1
            )
        """)
        columns = {row[1] for row in connection.execute("PRAGMA table_info(purchase_units)")}
        if "version" not in columns:
            connection.execute(
                "ALTER TABLE purchase_units ADD COLUMN version INTEGER NOT NULL DEFAULT 1"
            )
        connection.execute("""
            CREATE TABLE IF NOT EXISTS products (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL DEFAULT '', model_number TEXT NOT NULL DEFAULT '',
                unit TEXT NOT NULL DEFAULT '', purchase_unit_id INTEGER, tenant_id INTEGER,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT DEFAULT CURRENT_TIMESTAMP
            )
        """)
        connection.commit()


def ensure_desktop_files(root: Path, ensure_tables: Callable[[Path], None]) -> None:
    from app.infrastructure.db.mod_database_url import require_reconciled_mod_databases

    require_reconciled_mod_databases("", root)
    data_root = root / "data"
    data_root.mkdir(parents=True, exist_ok=True)
    candidates = {
        path for directory in (data_root, root) for path in directory.glob("*.db") if path.is_file()
    }
    for path in sorted(candidates or {data_root / "xcagi.db"}):
        ensure_tables(path)


def select_environment(
    *,
    desktop: bool,
    environment: MutableMapping[str, str],
    root: Callable[[], Path],
    ensure_tables: Callable[[str], None],
    refresh_config: Callable[[], None],
) -> str:
    if not desktop:
        return environment.get("DATABASE_URL", "")
    from app.desktop_runtime.db import configure_sqlite_defaults
    from app.fastapi_app.sqlite_paths import is_sqlite_url

    data_root = root() / "data"
    data_root.mkdir(parents=True, exist_ok=True)
    url = configure_sqlite_defaults(data_root.parent)
    environment["DATABASE_URL"] = url
    environment["DATABASE_PATH"] = str(data_root)
    if is_sqlite_url(url):
        ensure_tables(str(data_root.parent))
    try:
        refresh_config()
    except RECOVERABLE_ERRORS:
        pass
    return url


@dataclass(frozen=True)
class DatabaseFiles:
    app_data_dir: Callable[[], str]
    seed_dirs: Callable[[], Iterable[str]]
    sqlite_connect: SqliteConnection
    copy_file: Callable[[str, str], str]
    logger: Logger

    def _create_empty_sqlite(self, path: str) -> None:
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        with self.sqlite_connect(path) as connection:
            connection.commit()

    def initialize(self, db_files: Iterable[str]) -> None:
        from app.infrastructure.db.mod_database_url import require_reconciled_mod_databases

        work_dir = self.app_data_dir()
        require_reconciled_mod_databases("", Path(work_dir))
        os.makedirs(work_dir, exist_ok=True)
        missing: list[str] = []
        for db_file in db_files:
            target = os.path.join(work_dir, db_file)
            if os.path.exists(target):
                continue
            source = next(
                (
                    candidate
                    for directory in self.seed_dirs()
                    if os.path.exists(candidate := os.path.join(directory, db_file))
                ),
                None,
            )
            if source is None:
                if db_file == "error_collection.db":
                    self._create_empty_sqlite(target)
                else:
                    missing.append(db_file)
                continue
            try:
                self.copy_file(source, target)
                with self.sqlite_connect(target) as connection:
                    cursor = connection.cursor()
                    cursor.execute("SELECT name FROM sqlite_master WHERE type='table'")
                    cursor.fetchall()
            except RECOVERABLE_ERRORS as exc:
                self.logger.warning("复制数据库失败 %s -> %s: %s", source, target, exc)
        if missing:
            # 可选种子库缺失是正常部署形态（运行时按需建库），按批次提示一次。
            self.logger.info("未随包提供种子数据库：%s（将由 ORM/运行时创建）", ", ".join(missing))

    def copy_for_mods(self, mod_ids: Sequence[str], db_files: Iterable[str]) -> None:
        """Compatibility hook: retired Mod seed copies must never create another store."""
        from app.infrastructure.db.mod_database_url import require_reconciled_mod_databases

        require_reconciled_mod_databases("", Path(self.app_data_dir()))


def build_mod_seed_plan(work_dir: str, mods: Sequence[object]) -> dict[str, Any]:
    architecture_note_zh = "同一企业的 Mod 共用企业业务数据库；不再按 Mod 创建或选择数据库。检测到旧分库配置或文件时，须先备份、核对并受控迁移，禁止自动复制、合并或删除。扩展声明的种子文件仅供核对，不是另一套运行库。"
    result: list[dict[str, Any]] = []
    for mod in mods:
        mod_id = str(getattr(mod, "id", "") or "").strip()
        if not mod_id:
            continue
        notes = ""
        extra_seeds: list[dict[str, str]] = []
        mod_path = str(getattr(mod, "mod_path", "") or "").strip()
        manifest = os.path.join(mod_path, "manifest.json")
        if mod_path and os.path.isfile(manifest):
            try:
                with open(manifest, encoding="utf-8") as stream:
                    data = json.load(stream)
                database = data.get("database") if isinstance(data.get("database"), dict) else {}
                notes = str(database.get("notes_zh") or data.get("database_notes_zh") or "").strip()
                files = database.get("seed_files") or data.get("database_seed_files") or []
                if isinstance(files, list):
                    for relative in files:
                        relative_path = str(relative or "").strip()
                        if relative_path:
                            extra_seeds.append(
                                {"path": os.path.normpath(os.path.join(mod_path, relative_path))}
                            )
                seed_sql = database.get("seed_sql") or data.get("database_seed_sql")
                if seed_sql:
                    sql_path = os.path.normpath(os.path.join(mod_path, str(seed_sql).strip()))
                    if os.path.isfile(sql_path):
                        extra_seeds.append({"path": sql_path})
            except RECOVERABLE_ERRORS:
                pass
        seeds = [
            {"path": os.path.join(work_dir, "products.db"), "role": "legacy_shared_products"},
            *extra_seeds,
        ]
        result.append({"mod_id": mod_id, "database_notes": notes, "seeds": seeds})
    return {"architecture_note_zh": architecture_note_zh, "mods": result}

"""Enterprise database selection and preservation of unreconciled legacy Mod data."""

from __future__ import annotations

import json
import os
from pathlib import Path

from sqlalchemy.engine import make_url


class UnreconciledModDatabase(RuntimeError):
    """Switching stores would detach customer data that has not been reconciled."""


def require_reconciled_mod_databases(base_url: str, data_root: Path | None = None) -> None:
    error = (
        "检测到尚未核对的旧 Mod 分库配置或持久文件；请先备份并人工核对、受控迁移，"
        "再停用旧分库配置并将已保全旧库归档。已阻止切换企业共享库，未删除或迁移任何数据。"
    )
    if (os.environ.get("XCAGI_MOD_ISOLATED_DATABASES") or "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    } or any(
        key.startswith("XCAGI_MOD_DATABASE_URL_") and value.strip()
        for key, value in os.environ.items()
    ):
        raise UnreconciledModDatabase(error)
    raw_mapping = (os.environ.get("XCAGI_MOD_DATABASE_URLS") or "").strip()
    if raw_mapping:
        try:
            mapping = json.loads(raw_mapping)
        except json.JSONDecodeError as exc:
            raise UnreconciledModDatabase(error) from exc
        if not isinstance(mapping, dict) or any(mapping.values()):
            raise UnreconciledModDatabase(error)

    from app.db.xcmax_sync import _DB_FILENAME as sync_database_filename

    directories: set[Path] = set()
    urls_to_scan = [base_url]
    if data_root is None:
        if os.environ.get("XCAGI_DATA_DIR"):
            data_root = Path(os.environ["XCAGI_DATA_DIR"]).expanduser().resolve()
        urls_to_scan.extend(
            [os.environ.get("DATABASE_URL", ""), os.environ.get("XCAGI_DESKTOP_DATABASE_URL", "")]
        )
    if data_root is not None:
        directories.update((data_root, data_root / "data"))
    for raw_url in urls_to_scan:
        if raw_url and raw_url.lower().startswith("sqlite"):
            database = make_url(raw_url).database
            if database and database != ":memory:":
                directories.add(Path(database).expanduser().parent)
    candidates: set[Path] = set()
    for directory in directories:
        for suffix in ("db", "sqlite", "sqlite3"):
            candidates.update(directory.glob(f"*__*.{suffix}"))
            candidates.update(directory.glob(f"*__*.{suffix}-wal"))
            candidates.update(
                path
                for pattern in (f"*.{suffix}", f"*.{suffix}-wal")
                for path in (directory / "mod_dbs").glob(pattern)
                if path.name.removesuffix("-wal") != sync_database_filename
            )
    for path in candidates:
        if any(item.is_file() and item.stat().st_size for item in (path, Path(f"{path}-wal"))):
            raise UnreconciledModDatabase(error)


def resolve_database_url_for_active_mod(base_url: str) -> str:
    """Keep the old import contract; a Mod can no longer select another business store."""
    if base_url.strip():
        require_reconciled_mod_databases(base_url)
    return base_url


__all__ = ["resolve_database_url_for_active_mod", "require_reconciled_mod_databases"]

"""Compatibility hook for retired automatic per-Mod database provisioning."""

from __future__ import annotations

import os

from app.infrastructure.db.mod_database_url import require_reconciled_mod_databases


def ensure_postgres_per_mod_databases(
    *, mod_ids: list[str] | None = None, migrate_new: bool = True
) -> list[str]:
    """Preserve legacy stores; never create, clone, drop or migrate a Mod database."""
    require_reconciled_mod_databases(os.environ.get("DATABASE_URL", ""))
    return []

"""Desktop runtime helpers for XCAGI.

The desktop build keeps the existing FastAPI + Vue contract intact, but swaps
in local defaults before the application imports database/cache modules.
"""

from __future__ import annotations

from importlib import import_module
from typing import Any

from .desktop_runtime_paths import (
    configure_desktop_environment,
    ensure_desktop_dirs,
    get_desktop_data_dir,
    get_desktop_mode,
    is_desktop_mode,
)

_DATABASE_EXPORTS = (
    "is_valid_remote_database_url",
    "load_or_create_profile",
    "profile_path",
    "redact_database_url",
    "resolve_storage_mode",
    "save_profile",
)
_DEPLOYMENT_EXPORTS = (
    "build_sqlite_to_postgres_sync_plan",
    "default_mode_id",
    "load_database_storage_catalog",
    "load_deployment_catalog",
    "load_or_create_deployment_profile",
    "mode_by_id",
    "resolve_effective_mode_id",
    "save_deployment_profile",
)


def __getattr__(name: str) -> Any:
    if name in _DATABASE_EXPORTS:
        module = import_module(".database_profile", __name__)
    elif name in _DEPLOYMENT_EXPORTS:
        module = import_module(".deployment_modes", __name__)
    else:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(module, name)
    globals()[name] = value
    return value


__all__ = [
    "configure_desktop_environment",
    "ensure_desktop_dirs",
    "get_desktop_data_dir",
    "get_desktop_mode",
    "is_desktop_mode",
    *_DATABASE_EXPORTS,
    *_DEPLOYMENT_EXPORTS,
]

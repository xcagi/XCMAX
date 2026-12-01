"""Desktop runtime helpers for XCAGI.

The desktop build keeps the existing FastAPI + Vue contract intact, but swaps
in local defaults before the application imports database/cache modules.
"""

from __future__ import annotations

from importlib import import_module
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .database_profile import (
        is_valid_remote_database_url,
        load_or_create_profile,
        profile_path,
        redact_database_url,
        resolve_storage_mode,
        save_profile,
    )
    from .deployment_modes import (
        build_sqlite_to_postgres_sync_plan,
        default_mode_id,
        load_database_storage_catalog,
        load_deployment_catalog,
        load_or_create_deployment_profile,
        mode_by_id,
        resolve_effective_mode_id,
        save_deployment_profile,
    )

from .desktop_runtime_paths import (
    configure_desktop_environment,
    ensure_desktop_dirs,
    get_desktop_data_dir,
    get_desktop_mode,
    is_desktop_mode,
)

_DATABASE_NAMES = [
    "is_valid_remote_database_url",
    "load_or_create_profile",
    "profile_path",
    "redact_database_url",
    "resolve_storage_mode",
    "save_profile",
]
_DEPLOYMENT_NAMES = [
    "build_sqlite_to_postgres_sync_plan",
    "default_mode_id",
    "load_database_storage_catalog",
    "load_deployment_catalog",
    "load_or_create_deployment_profile",
    "mode_by_id",
    "resolve_effective_mode_id",
    "save_deployment_profile",
]
_LAZY_EXPORTS = dict.fromkeys(_DATABASE_NAMES, ".database_profile")
_LAZY_EXPORTS.update(dict.fromkeys(_DEPLOYMENT_NAMES, ".deployment_modes"))


def __getattr__(name: str) -> Any:
    module_name = _LAZY_EXPORTS.get(name)
    if module_name is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(import_module(module_name, __name__), name)
    globals()[name] = value
    return value


__all__ = [
    "configure_desktop_environment",
    "ensure_desktop_dirs",
    "get_desktop_data_dir",
    "get_desktop_mode",
    "is_desktop_mode",
    *_LAZY_EXPORTS,
]

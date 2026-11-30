"""Desktop database profile: local SQLite by default, optional remote PostgreSQL."""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from filelock import FileLock

from app.fastapi_app.sqlite_paths import is_sqlite_url

PROFILE_VERSION = 1
DEFAULT_PROFILE: dict[str, Any] = {
    "version": PROFILE_VERSION,
    "mode": "local",
    "remote": {"enabled": False, "database_url": ""},
}

_REMOTE_SCHEMES = {"postgresql", "postgresql+psycopg", "postgres"}
_INVALID_PROFILE = "现有数据库配置无效或无法读取；已停止选库，请先备份并人工核对，原数据未变更。"


def _as_bool(value: Any) -> bool:
    """Coerce a stored value to bool.

    JSON profile may be hand-edited, so ``"false"`` / ``"0"`` / ``"no"`` must
    not be treated as truthy (``bool("false")`` is ``True``).
    """
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return bool(value)


def profile_path(data_root: str | os.PathLike[str]) -> Path:
    return Path(data_root).expanduser().resolve() / "config" / "database.json"


def _normalize_profile(raw: dict[str, Any] | None) -> dict[str, Any]:
    profile = dict(DEFAULT_PROFILE)
    if not isinstance(raw, dict):
        return profile
    if str(raw.get("mode") or "").strip().lower() in {"local", "remote"}:
        profile["mode"] = str(raw["mode"]).strip().lower()
    remote = raw.get("remote")
    if isinstance(remote, dict):
        profile["remote"] = {
            "enabled": _as_bool(remote.get("enabled")),
            "database_url": str(remote.get("database_url") or "").strip(),
        }
    return profile


def load_or_create_profile(data_root: str | os.PathLike[str]) -> tuple[Path, dict[str, Any]]:
    path = profile_path(data_root)
    path.parent.mkdir(parents=True, exist_ok=True)
    if not os.path.lexists(path):
        with FileLock(str(path) + ".lock", timeout=10):
            if not os.path.lexists(path):
                _write_profile(path, DEFAULT_PROFILE)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(_INVALID_PROFILE) from exc
    if not isinstance(raw, dict):
        raise RuntimeError(_INVALID_PROFILE)
    return path, _normalize_profile(raw)


def _write_profile(path: Path, profile: dict[str, Any]) -> None:
    """Publish complete JSON while preserving the old profile on a failed write."""
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, prefix=".database-", delete=False
        ) as stream:
            temporary = Path(stream.name)
            json.dump(profile, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def save_profile(
    data_root: str | os.PathLike[str], profile: dict[str, Any]
) -> tuple[Path, dict[str, Any]]:
    """Validate and persist a desktop database profile."""
    path = profile_path(data_root)
    path.parent.mkdir(parents=True, exist_ok=True)
    normalized = _normalize_profile(profile)
    with FileLock(str(path) + ".lock", timeout=10):
        _write_profile(path, normalized)
    return path, normalized


def is_valid_remote_database_url(url: str) -> bool:
    """Return True when ``url`` is a usable PostgreSQL DSN (has scheme + host)."""
    text = (url or "").strip()
    if not text or is_sqlite_url(text):
        return False
    try:
        parsed = urlparse(text)
    except ValueError:
        return False
    return parsed.scheme in _REMOTE_SCHEMES and bool(parsed.hostname)


def _require_reconciled_mod_databases(data_root: Path, local_sqlite_url: str) -> None:
    from app.infrastructure.db.mod_database_url import require_reconciled_mod_databases

    require_reconciled_mod_databases(local_sqlite_url, data_root)


def apply_database_profile_to_env(
    data_root: str | os.PathLike[str],
    *,
    local_sqlite_url: str,
) -> tuple[Path, dict[str, Any]]:
    """Apply profile to process env. Default is local SQLite; remote only when explicitly enabled."""
    _require_reconciled_mod_databases(Path(data_root).expanduser().resolve(), local_sqlite_url)
    path, profile = load_or_create_profile(data_root)
    remote = profile.get("remote") if isinstance(profile.get("remote"), dict) else {}
    if not isinstance(remote, dict):
        remote = {}
    remote_url = str(remote.get("database_url") or "").strip()
    use_remote = _as_bool(remote.get("enabled"))
    if use_remote and not is_valid_remote_database_url(remote_url):
        raise RuntimeError(_INVALID_PROFILE)
    os.environ["XCAGI_MOD_ISOLATED_DATABASES"] = "0"

    if use_remote:
        os.environ["XCAGI_DESKTOP_KEEP_DATABASE_URL"] = "1"
        os.environ["DATABASE_URL"] = remote_url
        os.environ["VECTOR_DB_URL"] = os.environ.get("XCAGI_DESKTOP_VECTOR_DB_URL") or remote_url
        profile["mode"] = "remote"
    else:
        os.environ.pop("XCAGI_DESKTOP_KEEP_DATABASE_URL", None)
        desktop_db_url = os.environ.get("XCAGI_DESKTOP_DATABASE_URL") or local_sqlite_url
        os.environ["DATABASE_URL"] = desktop_db_url
        os.environ["VECTOR_DB_URL"] = (
            os.environ.get("XCAGI_DESKTOP_VECTOR_DB_URL") or desktop_db_url
        )
        profile["mode"] = "local"

    return path, profile


def resolve_storage_mode(database_url: str | None, profile: dict[str, Any] | None = None) -> str:
    if is_sqlite_url(database_url):
        return "local_sqlite"
    url = str(database_url or "").strip()
    if url and is_valid_remote_database_url(url):
        return "remote_postgresql"
    remote = (profile or {}).get("remote") or {}
    if _as_bool(remote.get("enabled")) and is_valid_remote_database_url(
        str(remote.get("database_url") or "")
    ):
        return "remote_postgresql"
    return "local_sqlite"


def redact_database_url(database_url: str | None) -> str:
    url = str(database_url or "").strip()
    if not url:
        return ""
    if is_sqlite_url(url):
        return url
    try:
        from sqlalchemy.engine import make_url

        return make_url(url).render_as_string(hide_password=True)
    except (ValueError, TypeError, ImportError):
        return url.split("@", 1)[-1] if "@" in url else url

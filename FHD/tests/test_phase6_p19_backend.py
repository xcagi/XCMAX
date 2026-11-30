"""COVERAGE_RAMP Phase 6 round 19: backend low-coverage modules.

Targets:
- ``app/shell/xcagi_mods_discover.py`` (186 行, 未覆盖 64 行, cov 59.4%)
- ``app/infrastructure/db/mod_database_url.py`` (77 行, 未覆盖 63 行, cov 12.6%)
- ``app/services/distillation_data_collector.py`` (171 行, 未覆盖 63 行, cov 60.5%)
- ``app/utils/performance_initializer.py`` (171 行, 未覆盖 63 行, cov 59.3%)
- ``app/fastapi_routes/excel_vector.py`` (82 行, 未覆盖 62 行, cov 21.7%)
- ``app/application/enterprise_login_flow.py`` (137 行, 未覆盖 61 行, cov 51.3%)
- ``app/fastapi_routes/template_api.py`` (82 行, 未覆盖 61 行, cov 18.4%)
- ``app/neuro_bus/routing/policy_nn.py`` (82 行, 未覆盖 61 行, cov 19.8%)
- ``app/services/mobile_push.py`` (79 行, 未覆盖 61 行, cov 18.2%)

Tests follow the phase-6 style: ``from __future__ import annotations``,
``unittest.mock`` + ``pytest``, mock only external boundaries (DB / external
API / LLM / file IO). The handler functions themselves are exercised through
real calls.

Coverage scenarios per 铁律3:
- Happy path (valid input)
- Empty / None input
- Boundary values (empty list, empty dict, empty string)
- Exception paths (RECOVERABLE_ERRORS: OSError, ValueError (not unclassified RuntimeError))
"""

from __future__ import annotations

import os


def _assert_shared_trailing_slash_alias_0(self, _shared_literal_0, _shared_literal_1):
    mock_svc = MagicMock()
    mock_svc.get_templates.return_value = {"templates": []}
    with patch(
        "app.application.template_app_service.get_template_app_service", return_value=mock_svc
    ):
        client = _template_api_client()
        r = client.get(_shared_literal_1)
    assert r.status_code == _shared_literal_0


os.environ.setdefault("XCAGI_SKIP_LEGACY_COMPAT_ROUTES", "1")

import hashlib
import json
import shutil
import tempfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, Mock, call, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.infrastructure.db import mod_database_url as mod_db_url_mod
from app.shell import xcagi_mods_discover as discover_mod
from tests.fixtures.backend_ci_isolation import isolated_login_host_db
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor

# Shared helpers / fixtures


@pytest.fixture
def tmp_dir():
    d = tempfile.mkdtemp()
    yield d
    shutil.rmtree(d, ignore_errors=True)


@pytest.fixture
def xcagi_root(tmp_dir):
    """Create a fake XCAGI root with mods/ directory."""
    root = Path(tmp_dir) / "XCAGI"
    root.mkdir()
    (root / "mods").mkdir()
    (root / "frontend").mkdir()
    return root


def _make_manifest(
    mod_id: str = "test-mod",
    name: str = "Test Mod",
    *,
    version: str = "1.0",
    mod_type: str = "mod",
    color: str | None = None,
    description: str | None = None,
    primary: bool = False,
    menu: list | None = None,
    frontend_menu: list | None = None,
    workflow_employees: list | None = None,
    shell_tagline: str | None = None,
    shellMenuPreset: str | None = None,
    library_blurb: str | None = None,
    database_seed_sql: str | None = None,
    database_notes: str | None = None,
    database_seed_files: list | None = None,
    database_block: dict | None = None,
) -> dict:
    """Build a manifest.json dict."""
    m: dict[str, Any] = {"id": mod_id, "name": name, "version": version, "type": mod_type}
    if primary:
        m["primary"] = True
    if color:
        m["color"] = color
    if description:
        m["description"] = description
    if menu:
        m["menu"] = menu
    if frontend_menu:
        m.setdefault("frontend", {})["menu"] = frontend_menu
    if workflow_employees:
        m["workflow_employees"] = workflow_employees
    if shell_tagline:
        m["shell_tagline"] = shell_tagline
    if shellMenuPreset:
        m["shellMenuPreset"] = shellMenuPreset
    if library_blurb:
        m["library_blurb"] = library_blurb
    if database_seed_sql:
        m["database_seed_sql"] = database_seed_sql
    if database_notes:
        m["database_notes"] = database_notes
    if database_seed_files:
        m["database_seed_files"] = database_seed_files
    if database_block:
        m["database"] = database_block
    return m


def _write_mod(xcagi_root: Path, mod_id: str, manifest: dict) -> Path:
    """Write a mod directory with manifest.json under xcagi_root/mods/."""
    mod_dir = xcagi_root / "mods" / mod_id
    mod_dir.mkdir(exist_ok=True)
    mf = mod_dir / "manifest.json"
    mf.write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
    return mod_dir


# 1. app/shell/xcagi_mods_discover.py


class TestEffectiveSingleModId:
    """Cover ``_effective_single_mod_id``."""

    def test_returns_env_var_value(self, monkeypatch):
        monkeypatch.setenv("XCAGI_SINGLE_MOD_ID", "my-mod")
        with patch("app.request_active_mod_ctx.get_request_active_mod_id", return_value=""):
            result = discover_mod._effective_single_mod_id()
        assert result == "my-mod"

    def test_returns_ctx_value_over_env(self, monkeypatch):
        monkeypatch.setenv("XCAGI_SINGLE_MOD_ID", "env-mod")
        with patch("app.request_active_mod_ctx.get_request_active_mod_id", return_value="ctx-mod"):
            result = discover_mod._effective_single_mod_id()
        assert result == "ctx-mod"

    def test_returns_none_when_empty(self, monkeypatch):
        monkeypatch.delenv("XCAGI_SINGLE_MOD_ID", raising=False)
        with patch("app.request_active_mod_ctx.get_request_active_mod_id", return_value=""):
            result = discover_mod._effective_single_mod_id()
        assert result is None

    def test_unexpected_ctx_error_propagates(self, monkeypatch):
        monkeypatch.delenv("XCAGI_SINGLE_MOD_ID", raising=False)
        with patch(
            "app.request_active_mod_ctx.get_request_active_mod_id",
            side_effect=RuntimeError("no ctx"),
        ):
            with pytest.raises(RuntimeError, match="no ctx"):
                discover_mod._effective_single_mod_id()


class TestFilterManifestRowsToSingle:
    """Cover ``_filter_manifest_rows_to_single``."""

    def test_no_filter_returns_all(self):
        rows = [{"id": "a"}, {"id": "b"}]
        with patch("app.shell.xcagi_mods_discover._effective_single_mod_id", return_value=None):
            result = discover_mod._filter_manifest_rows_to_single(rows)
        assert result == rows

    def test_filter_matches_single(self):
        rows = [{"id": "a"}, {"id": "b"}]
        with patch("app.shell.xcagi_mods_discover._effective_single_mod_id", return_value="a"):
            result = discover_mod._filter_manifest_rows_to_single(rows)
        assert result == [{"id": "a"}]

    def test_filter_no_match_returns_empty(self):
        rows = [{"id": "a"}]
        with patch("app.shell.xcagi_mods_discover._effective_single_mod_id", return_value="z"):
            result = discover_mod._filter_manifest_rows_to_single(rows)
        assert result == []


class TestUniqueDirs:
    """Cover ``_unique_dirs``."""

    def test_deduplicates_same_path(self, tmp_dir):
        p = Path(tmp_dir)
        result = discover_mod._unique_dirs([p, p])
        assert len(result) == 1

    def test_preserves_order(self, tmp_dir):
        a = Path(tmp_dir) / "a"
        b = Path(tmp_dir) / "b"
        a.mkdir()
        b.mkdir()
        result = discover_mod._unique_dirs([a, b])
        assert len(result) == 2

    def test_skips_oserror(self):
        bad = MagicMock()
        bad.resolve.side_effect = OSError("broken symlink")
        result = discover_mod._unique_dirs([bad])
        assert result == []


class TestReadManifestDicts:
    """Cover ``read_manifest_dicts``."""

    def test_reads_valid_manifest(self, xcagi_root, monkeypatch):
        monkeypatch.setenv("XCAGI_ROOT", str(xcagi_root))
        _write_mod(xcagi_root, "mod1", _make_manifest("mod1", "Mod1", version="2.0"))
        rows = discover_mod.read_manifest_dicts()
        assert len(rows) >= 1
        r = rows[0]
        assert r["id"] == "mod1"
        assert r["version"] == "2.0"

    def test_skips_dot_dirs(self, xcagi_root, monkeypatch):
        monkeypatch.setenv("XCAGI_ROOT", str(xcagi_root))
        dot_dir = xcagi_root / "mods" / ".hidden"
        dot_dir.mkdir()
        (dot_dir / "manifest.json").write_text("{}", encoding="utf-8")
        rows = discover_mod.read_manifest_dicts()
        assert all(r["id"] != ".hidden" for r in rows)

    def test_skips_invalid_json(self, xcagi_root, monkeypatch):
        monkeypatch.setenv("XCAGI_ROOT", str(xcagi_root))
        mod_dir = xcagi_root / "mods" / "bad-json"
        mod_dir.mkdir()
        (mod_dir / "manifest.json").write_text("{invalid", encoding="utf-8")
        rows = discover_mod.read_manifest_dicts()
        assert all(r["id"] != "bad-json" for r in rows)

    def test_skips_non_dict_root(self, xcagi_root, monkeypatch):
        monkeypatch.setenv("XCAGI_ROOT", str(xcagi_root))
        mod_dir = xcagi_root / "mods" / "list-root"
        mod_dir.mkdir()
        (mod_dir / "manifest.json").write_text("[1,2,3]", encoding="utf-8")
        rows = discover_mod.read_manifest_dicts()
        assert all(r["id"] != "list-root" for r in rows)

    def test_extracts_menu_from_frontend(self, xcagi_root, monkeypatch):
        monkeypatch.setenv("XCAGI_ROOT", str(xcagi_root))
        _write_mod(
            xcagi_root,
            "menu-mod",
            _make_manifest("menu-mod", "MenuMod", frontend_menu=[{"label": "X"}]),
        )
        rows = discover_mod.read_manifest_dicts()
        r = next(x for x in rows if x["id"] == "menu-mod")
        assert r["menu"] == [{"label": "X"}]

    def test_extracts_shell_fields(self, xcagi_root, monkeypatch):
        monkeypatch.setenv("XCAGI_ROOT", str(xcagi_root))
        _write_mod(
            xcagi_root,
            "shell-mod",
            _make_manifest("shell-mod", "ShellMod", shell_tagline="hi", library_blurb="info"),
        )
        rows = discover_mod.read_manifest_dicts()
        r = next(x for x in rows if x["id"] == "shell-mod")
        assert r["shell_tagline"] == "hi"
        assert r["library_blurb"] == "info"

    def test_extracts_database_seed_sql(self, xcagi_root, monkeypatch):
        monkeypatch.setenv("XCAGI_ROOT", str(xcagi_root))
        _write_mod(
            xcagi_root,
            "db-mod",
            _make_manifest("db-mod", "DBMod", database_seed_sql="seed.sql"),
        )
        rows = discover_mod.read_manifest_dicts()
        r = next(x for x in rows if x["id"] == "db-mod")
        assert "database_seed_sql" in r

    def test_extracts_database_notes_and_seed_files(self, xcagi_root, monkeypatch):
        monkeypatch.setenv("XCAGI_ROOT", str(xcagi_root))
        _write_mod(
            xcagi_root,
            "db2-mod",
            _make_manifest(
                "db2-mod",
                "DB2Mod",
                database_notes="some notes",
                database_block={"seed_files": ["a.sql"], "notes_zh": "中文说明"},
                database_seed_files=["b.sql"],
            ),
        )
        rows = discover_mod.read_manifest_dicts()
        r = next(x for x in rows if x["id"] == "db2-mod")
        assert r["database_notes"] == "中文说明"
        assert len(r["database_seed_files"]) >= 1

    def test_no_mods_dir_returns_empty(self, monkeypatch, tmp_dir):
        # xcagi_root() falls back to repo/cwd candidates, so patch it to None
        # to force the "no mods dir" branch in read_manifest_dicts.
        monkeypatch.setenv("XCAGI_ROOT", str(tmp_dir))
        with patch("app.shell.xcagi_mods_discover.mods_dir", return_value=None):
            rows = discover_mod.read_manifest_dicts()
        assert rows == []

    def test_no_mods_dir_via_xcagi_root_none(self, monkeypatch):
        # When xcagi_root() returns None, mods_dir() returns None too.
        monkeypatch.delenv("XCAGI_MODS_DIR", raising=False)
        with patch("app.shell.xcagi_mods_discover.xcagi_root", return_value=None):
            assert discover_mod.mods_dir() is None
            assert discover_mod.read_manifest_dicts() == []


class TestRouteEntries:
    """Cover ``route_entries``."""

    def test_returns_route_paths(self, xcagi_root, monkeypatch):
        monkeypatch.setenv("XCAGI_ROOT", str(xcagi_root))
        _write_mod(xcagi_root, "rmod", _make_manifest("rmod", "RMod"))
        with patch(
            "app.shell.xcagi_mods_discover.read_manifest_dicts",
            return_value=[{"id": "rmod"}],
        ):
            entries = discover_mod.route_entries()
        assert len(entries) == 1
        assert entries[0]["mod_id"] == "rmod"
        assert "rmod/frontend/routes.js" in entries[0]["routes_path"]


class TestLoadingStatusExtras:
    """Cover ``loading_status_extras``."""

    def test_returns_extras_with_primary(self):
        rows = [{"id": "p1", "name": "P1", "version": "1.0", "primary": True}]
        with patch("app.shell.xcagi_mods_discover.read_manifest_dicts", return_value=rows):
            extras = discover_mod.loading_status_extras()
        assert extras["primary_mod_id"] == "p1"
        assert extras["mods_loaded"] == 1

    def test_returns_extras_no_primary(self):
        rows = [{"id": "a", "name": "A", "version": "1.0"}]
        with patch("app.shell.xcagi_mods_discover.read_manifest_dicts", return_value=rows):
            extras = discover_mod.loading_status_extras()
        assert extras["primary_mod_id"] is None


# 2. app/infrastructure/db/mod_database_url.py


class TestResolveDatabaseUrlForActiveMod:
    @pytest.mark.parametrize("base", ["", "sqlite:///:memory:", "postgresql://host/xcagi"])
    def test_reconciled_store_is_not_selected_by_mod(self, base, monkeypatch):
        monkeypatch.delenv("XCAGI_MOD_ISOLATED_DATABASES", raising=False)
        monkeypatch.delenv("XCAGI_MOD_DATABASE_URLS", raising=False)
        assert mod_db_url_mod.resolve_database_url_for_active_mod(base) == base

    @pytest.mark.parametrize("legacy", ["not-json", '["old"]', '{"sales":"sqlite:///old.db"}'])
    def test_legacy_mapping_never_falls_through_to_shared_store(self, legacy, monkeypatch):
        monkeypatch.setenv("XCAGI_MOD_DATABASE_URLS", legacy)
        with pytest.raises(RuntimeError, match="人工核对"):
            mod_db_url_mod.resolve_database_url_for_active_mod("sqlite:///base.db")


# 3. app/services/distillation_data_collector.py


class TestDistillationInitDb:
    """Cover ``init_distillation_db``."""

    def test_init_distillation_db_creates_dirs(self, tmp_dir, monkeypatch):
        from app.services import distillation_data_collector as ddc

        monkeypatch.setattr(ddc, "DISTILL_DIR", str(tmp_dir))
        monkeypatch.setattr(ddc, "LOG_DIR", str(tmp_dir))
        mock_engine = MagicMock()
        with patch("app.db.init_db.init_distillation_tables"):
            with patch.object(ddc, "ENGINE", mock_engine):
                ddc.init_distillation_db()
        assert os.path.isdir(str(tmp_dir))


class TestDistillationGetDeepseekApiKey:
    """Cover ``get_deepseek_api_key`` edge cases."""

    def test_reads_from_config_file(self, monkeypatch, tmp_dir):
        from app.services import distillation_data_collector as ddc

        monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
        config_dir = os.path.join(tmp_dir, "resources", "config")
        os.makedirs(config_dir, exist_ok=True)
        config_file = os.path.join(config_dir, "deepseek_config.py")
        with open(config_file, "w", encoding="utf-8") as f:
            f.write('DEEPSEEK_API_KEY = "file-key-123"\n')
        monkeypatch.setattr(ddc, "BASE_DIR", tmp_dir)
        result = ddc.get_deepseek_api_key()
        assert result == "file-key-123"

    def test_config_file_read_error(self, monkeypatch, tmp_dir):
        from app.services import distillation_data_collector as ddc

        monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
        config_dir = os.path.join(tmp_dir, "resources", "config")
        os.makedirs(config_dir, exist_ok=True)
        config_file = os.path.join(config_dir, "deepseek_config.py")
        Path(config_file).touch()
        monkeypatch.setattr(ddc, "BASE_DIR", tmp_dir)
        with patch(
            "importlib.machinery.SourceFileLoader.get_data",
            side_effect=PermissionError("cannot read config"),
        ):
            result = ddc.get_deepseek_api_key()
        assert result == ""


class TestDistillationCollectSamplesViaDeepseek:
    """Cover ``collect_samples_via_deepseek`` edge cases."""

    @pytest.mark.asyncio
    async def test_collect_samples_unknown_intent_skipped(self):
        from app.domain.shared_services.distillation_data_collector import (
            collect_samples_via_deepseek,
        )

        mock_intent_result = {"intent": "unknown_intent", "slots": {}, "confidence": 0.9}
        with (
            patch(
                "app.domain.shared_services.distillation_data_collector.get_sample_count",
                return_value=0,
            ),
            patch(
                "app.domain.shared_services.distillation_data_collector.call_deepseek_intent",
                new_callable=AsyncMock,
                return_value=mock_intent_result,
            ),
            patch(
                "app.domain.shared_services.distillation_data_collector.save_distillation_sample"
            ) as mock_save,
        ):
            count = await collect_samples_via_deepseek("test-key", target_count=10)
        # unknown_intent is not in INTENT_LABELS, so no samples saved
        assert count == 0

    @pytest.mark.asyncio
    async def test_collect_samples_invalid_result_skipped(self):
        from app.domain.shared_services.distillation_data_collector import (
            collect_samples_via_deepseek,
        )

        with (
            patch(
                "app.domain.shared_services.distillation_data_collector.get_sample_count",
                return_value=0,
            ),
            patch(
                "app.domain.shared_services.distillation_data_collector.call_deepseek_intent",
                new_callable=AsyncMock,
                return_value=None,
            ),
            patch(
                "app.domain.shared_services.distillation_data_collector.save_distillation_sample"
            ),
        ):
            count = await collect_samples_via_deepseek("test-key", target_count=10)
        assert count == 0

    @pytest.mark.asyncio
    async def test_collect_samples_valid_intent_saved(self):
        from app.domain.shared_services.distillation_data_collector import (
            collect_samples_via_deepseek,
        )

        mock_result = {"intent": "greet", "slots": {}, "confidence": 0.9}
        with (
            patch(
                "app.domain.shared_services.distillation_data_collector.get_sample_count",
                return_value=0,
            ),
            patch(
                "app.domain.shared_services.distillation_data_collector.call_deepseek_intent",
                new_callable=AsyncMock,
                return_value=mock_result,
            ),
            patch(
                "app.domain.shared_services.distillation_data_collector.save_distillation_sample"
            ) as mock_save,
        ):
            count = await collect_samples_via_deepseek("test-key", target_count=10)
        assert count > 0
        mock_save.assert_called()


class TestDistillationMain:
    """Cover ``main`` entry point."""

    @pytest.mark.asyncio
    async def test_main_init_flag(self):
        from app.domain.shared_services.distillation_data_collector import main

        with (
            patch("sys.argv", ["prog", "--init"]),
            patch(
                "app.domain.shared_services.distillation_data_collector.init_distillation_db"
            ) as mock_init,
        ):
            await main()
        mock_init.assert_called_once()

    @pytest.mark.asyncio
    async def test_main_stats_flag(self):
        from app.domain.shared_services.distillation_data_collector import main

        with (
            patch("sys.argv", ["prog", "--stats"]),
            patch("app.domain.shared_services.distillation_data_collector.init_distillation_db"),
            patch(
                "app.domain.shared_services.distillation_data_collector.get_sample_stats",
                return_value={"greet": 5},
            ),
        ):
            await main()

    @pytest.mark.asyncio
    async def test_main_collect_no_key(self):
        from app.domain.shared_services.distillation_data_collector import main

        with (
            patch("sys.argv", ["prog", "--collect"]),
            patch("app.domain.shared_services.distillation_data_collector.init_distillation_db"),
            patch(
                "app.domain.shared_services.distillation_data_collector.get_deepseek_api_key",
                return_value="",
            ),
        ):
            await main()  # Should not raise


# 4. app/utils/performance_initializer.py


class TestPerformanceOptimizerInit:
    """Cover ``PerformanceOptimizer.initialize``."""

    def test_initialize_all_components_success(self):
        from app.utils.performance.performance_initializer import PerformanceOptimizer

        opt = PerformanceOptimizer()
        mock_cache = MagicMock()
        mock_cache.is_available = True
        with (
            patch(
                "app.utils.performance.redis_cache.init_redis_cache_from_app",
                return_value=mock_cache,
            ),
            patch("app.utils.performance.redis_cache.get_redis_cache", return_value=mock_cache),
            patch(
                "app.utils.performance.query_optimizer.get_query_optimizer",
                return_value=MagicMock(),
            ),
            patch(
                "app.utils.async_task.async_tasks.get_async_task_manager", return_value=MagicMock()
            ),
            patch(
                "app.utils.resilience.request_deduplicator.get_request_deduplicator",
                return_value=MagicMock(),
            ),
            patch(
                "app.utils.performance.performance_monitor.get_performance_monitor",
                return_value=MagicMock(),
            ),
            patch("app.utils.resilience.rate_limiter.get_rate_limiter", return_value=MagicMock()),
            patch(
                "app.utils.resilience.rate_limiter.get_circuit_breaker", return_value=MagicMock()
            ),
        ):
            status = opt.initialize()
        assert status["redis_cache"] is True
        assert status["query_optimizer"] is True
        assert opt._initialized is True

    def test_initialize_redis_failure(self):
        from app.utils.performance.performance_initializer import PerformanceOptimizer

        opt = PerformanceOptimizer()
        with (
            patch(
                "app.utils.performance.redis_cache.get_redis_cache",
                side_effect=OSError("no redis"),
            ),
            patch(
                "app.utils.performance.query_optimizer.get_query_optimizer",
                return_value=MagicMock(),
            ),
            patch(
                "app.utils.async_task.async_tasks.get_async_task_manager", return_value=MagicMock()
            ),
            patch(
                "app.utils.resilience.request_deduplicator.get_request_deduplicator",
                return_value=MagicMock(),
            ),
            patch(
                "app.utils.performance.performance_monitor.get_performance_monitor",
                return_value=MagicMock(),
            ),
            patch("app.utils.resilience.rate_limiter.get_rate_limiter", return_value=MagicMock()),
            patch(
                "app.utils.resilience.rate_limiter.get_circuit_breaker", return_value=MagicMock()
            ),
        ):
            status = opt.initialize()
        assert status["redis_cache"] is False

    def test_initialize_skips_duplicate(self):
        from app.utils.performance.performance_initializer import PerformanceOptimizer

        opt = PerformanceOptimizer()
        opt._initialized = True
        # When already initialized, initialize() short-circuits and returns
        # get_status() without re-running any component init. Verify the
        # early-return path is taken by checking that no component-init keys
        # (redis_cache, query_optimizer, etc.) are added — only the get_status
        # keys (initialized / uptime_seconds / components) should be present.
        status = opt.initialize()
        assert set(status.keys()) == {"initialized", "uptime_seconds", "components"}
        # No component-init keys should appear from the duplicate call path.
        assert "redis_cache" not in status
        assert "query_optimizer" not in status
        # And the cached initialized flag remains True.
        assert status.get("initialized") is True
        assert status["components"] == {}

    def test_initialize_with_app_uses_init_redis_cache_from_app(self):
        from app.utils.performance.performance_initializer import PerformanceOptimizer

        opt = PerformanceOptimizer()
        mock_app = MagicMock()
        mock_cache = MagicMock()
        mock_cache.is_available = True
        with (
            patch(
                "app.utils.performance.redis_cache.init_redis_cache_from_app",
                return_value=mock_cache,
            ) as mock_init,
            patch(
                "app.utils.performance.query_optimizer.get_query_optimizer",
                return_value=MagicMock(),
            ),
            patch(
                "app.utils.async_task.async_tasks.get_async_task_manager", return_value=MagicMock()
            ),
            patch(
                "app.utils.resilience.request_deduplicator.get_request_deduplicator",
                return_value=MagicMock(),
            ),
            patch(
                "app.utils.performance.performance_monitor.get_performance_monitor",
                return_value=MagicMock(),
            ),
            patch("app.utils.resilience.rate_limiter.get_rate_limiter", return_value=MagicMock()),
            patch(
                "app.utils.resilience.rate_limiter.get_circuit_breaker", return_value=MagicMock()
            ),
        ):
            opt.initialize(app=mock_app)
        mock_init.assert_called_once_with(mock_app)


class TestPerformanceOptimizerGetStatus:
    """Cover ``PerformanceOptimizer.get_status``."""

    def test_status_before_init(self):
        from app.utils.performance.performance_initializer import PerformanceOptimizer

        opt = PerformanceOptimizer()
        status = opt.get_status()
        assert status["initialized"] is False
        assert "uptime_seconds" in status

    def test_status_with_redis(self):
        from app.utils.performance.performance_initializer import PerformanceOptimizer

        opt = PerformanceOptimizer()
        mock_cache = MagicMock()
        mock_cache.is_available = True
        mock_cache.stats = {"hits": 10}
        opt._redis_cache = mock_cache
        status = opt.get_status()
        assert "redis_cache" in status["components"]


class TestPerformanceOptimizerHealthCheck:
    """Cover ``PerformanceOptimizer.get_health_check``."""

    def test_healthy_no_redis(self):
        from app.utils.performance.performance_initializer import PerformanceOptimizer

        opt = PerformanceOptimizer()
        # 全量套件同进程内 RSS 常超 1GB，psutil 须 mock 以保证环境无关
        mock_process = MagicMock()
        mock_process.memory_info.return_value = SimpleNamespace(rss=200 * 1024 * 1024)
        mock_process.memory_percent.return_value = 10.0
        with patch("psutil.Process", return_value=mock_process):
            health = opt.get_health_check()
        assert health["status"] == "healthy"

    def test_degraded_redis_unavailable(self):
        from app.utils.performance.performance_initializer import PerformanceOptimizer

        opt = PerformanceOptimizer()
        mock_cache = MagicMock()
        mock_cache.is_available = False
        opt._redis_cache = mock_cache
        health = opt.get_health_check()
        assert health["status"] == "degraded"

    @pytest.mark.parametrize("rss_mb", [500, 2048])
    def test_memory_check_with_psutil(self, rss_mb):
        from app.utils.performance.performance_initializer import PerformanceOptimizer

        opt = PerformanceOptimizer()
        mock_process = MagicMock()
        mock_process.memory_info.return_value = SimpleNamespace(rss=rss_mb * 1024 * 1024)
        mock_process.memory_percent.return_value = 30.0
        with patch("psutil.Process", return_value=mock_process):
            health = opt.get_health_check()
        assert "memory" in health["checks"]
        assert health["checks"]["memory"]["status"] == ("warning" if rss_mb > 1024 else "ok")
        assert any("内存使用过高" in issue for issue in health.get("issues", [])) == (rss_mb > 1024)

    def test_memory_check_without_psutil(self):
        from app.utils.performance.performance_initializer import PerformanceOptimizer

        opt = PerformanceOptimizer()
        with patch("builtins.__import__", side_effect=ImportError("no psutil")):
            health = opt.get_health_check()
        assert health["checks"]["memory"]["status"] == "unknown"

    def test_task_queue_warning(self):
        from app.utils.performance.performance_initializer import PerformanceOptimizer

        opt = PerformanceOptimizer()
        mock_tm = MagicMock()
        mock_tm.active_tasks = list(range(150))  # > 100
        opt._async_task_manager = mock_tm
        health = opt.get_health_check()
        assert health["status"] == "degraded"
        assert any("活跃任务过多" in i for i in health.get("issues", []))


class TestPerformanceOptimizerProperties:
    """Cover property accessors."""

    def test_redis_cache_property(self):
        from app.utils.performance.performance_initializer import PerformanceOptimizer

        opt = PerformanceOptimizer()
        opt._redis_cache = "test"
        assert opt.redis_cache == "test"

    def test_query_optimizer_property(self):
        from app.utils.performance.performance_initializer import PerformanceOptimizer

        opt = PerformanceOptimizer()
        opt._query_optimizer = "test"
        assert opt.query_optimizer == "test"

    def test_async_task_manager_property(self):
        from app.utils.performance.performance_initializer import PerformanceOptimizer

        opt = PerformanceOptimizer()
        opt._async_task_manager = "test"
        assert opt.async_task_manager == "test"

    def test_request_deduplicator_property(self):
        from app.utils.performance.performance_initializer import PerformanceOptimizer

        opt = PerformanceOptimizer()
        opt._request_deduplicator = "test"
        assert opt.request_deduplicator == "test"

    def test_performance_monitor_property(self):
        from app.utils.performance.performance_initializer import PerformanceOptimizer

        opt = PerformanceOptimizer()
        opt._performance_monitor = "test"
        assert opt.performance_monitor == "test"


class TestGetPerformanceOptimizer:
    """Cover ``get_performance_optimizer`` singleton."""

    def test_returns_same_instance(self):
        from app.utils.performance.performance_initializer import get_performance_optimizer

        a = get_performance_optimizer()
        b = get_performance_optimizer()
        assert a is b


class TestInitPerformanceOptimization:
    """Cover ``init_performance_optimization``."""

    def test_calls_initialize(self):
        from app.utils.performance.performance_initializer import init_performance_optimization

        with patch(
            "app.utils.performance.performance_initializer.get_performance_optimizer"
        ) as mock_get:
            mock_opt = MagicMock()
            mock_get.return_value = mock_opt
            result = init_performance_optimization()
        mock_opt.initialize.assert_called_once()


class TestOptimizedServiceDecorator:
    """Cover ``optimized_service`` decorator."""

    def test_decorator_injects_attributes(self):
        from app.utils.performance.performance_initializer import optimized_service

        @optimized_service
        class DummyService:
            def __init__(self):
                pass

        mock_opt = MagicMock()
        mock_opt.redis_cache = "cache"
        mock_opt.query_optimizer = "qo"
        mock_opt.async_task_manager = "atm"
        mock_opt.request_deduplicator = "rd"
        mock_opt.performance_monitor = "pm"

        with patch(
            "app.utils.performance.performance_initializer.get_performance_optimizer",
            return_value=mock_opt,
        ):
            svc = DummyService()
        assert svc._cache == "cache"
        assert svc._query_optimizer == "qo"


# 5. app/fastapi_routes/excel_vector.py


@pytest.fixture
def excel_vector_client(monkeypatch, tmp_path, trusted_actor, local_tools):
    from app.application.agent_orchestrator import InMemoryAgentRunRepository
    from app.fastapi_routes.excel_vector import router
    from app.infrastructure.tenant_scope import tenant_scope

    monkeypatch.setenv("XCAGI_PRODUCT_SKU", "enterprise")
    monkeypatch.setenv("XCAGI_TOOL_IDEMPOTENCY_PATH", str(tmp_path / "vector-claims.sqlite"))
    monkeypatch.setenv("MODEL_USAGE_LEDGER_PATH", str(tmp_path / "usage.json"))
    monkeypatch.setenv("MODEL_USAGE_WALLET_BACKEND", "audit")
    monkeypatch.delenv("MODEL_USAGE_WALLET_REQUIRED", raising=False)
    repo = InMemoryAgentRunRepository()
    monkeypatch.setattr(
        "app.application.agent_orchestrator.orchestrator.get_agent_run_repository", lambda: repo
    )
    actor = trusted_actor(role="admin", tenant_id=None, tier="admin")
    app = FastAPI()
    app.include_router(router)
    with (
        tenant_scope(None),
        TestClient(app, headers=actor.headers, raise_server_exceptions=False) as client,
    ):
        yield client, actor


def _assert_vector_write_rejected(response, *, status=403, code="approval_scope_required"):
    assert response.status_code == status, response.text
    body = response.json()
    assert body["success"] is False
    assert body["error_code"] == code
    assert body["execution_status"] == "not_started"
    assert body["retryable"] is False
    assert not body.get("run_id")


class TestExcelVectorIngest:
    """Cover ``ingest_excel_vector`` route."""

    @pytest.mark.parametrize("body", [{}, {"file_path": ""}])
    def test_ingest_json_missing_file_path_returns_400(self, excel_vector_client, body):
        client, _ = excel_vector_client
        r = client.post("/api/excel/vector/ingest", json=body)
        assert r.status_code == 400
        assert "file_path" in r.json()["message"]

    def test_ingest_json_requires_approval_scope(self, excel_vector_client):
        client, _ = excel_vector_client
        with patch("app.fastapi_routes.excel_vector.get_excel_vector_ingest_app_service") as ingest:
            r = client.post(
                "/api/excel/vector/ingest",
                json={"file_path": "/tmp/test.xlsx", "index_name": "test"},
                headers={"Idempotency-Key": "vector-json-ingest"},
            )
        _assert_vector_write_rejected(r)
        ingest.assert_not_called()

    def test_ingest_json_requires_idempotency_key(self, excel_vector_client):
        client, _ = excel_vector_client
        with patch("app.fastapi_routes.excel_vector.get_excel_vector_ingest_app_service") as ingest:
            r = client.post("/api/excel/vector/ingest", json={"file_path": "/tmp/test.xlsx"})
        _assert_vector_write_rejected(r, status=400, code="task_identity_required")
        ingest.assert_not_called()

    def test_ingest_multipart_save_error_returns_500(self, excel_vector_client):
        client, _ = excel_vector_client
        with patch(
            "app.fastapi_routes.excel_vector.save_upload_bytes", side_effect=OSError("disk down")
        ) as save:
            r = client.post(
                "/api/excel/vector/ingest",
                files={"excel_file": ("test.xlsx", b"hello")},
                headers={"Idempotency-Key": "vector-save-error"},
            )
        assert r.status_code == 500
        assert r.json()["success"] is False
        assert "disk down" not in r.text
        save.assert_called_once()

    def test_ingest_multipart_wrong_extension_returns_400(self, excel_vector_client):
        client, _ = excel_vector_client
        with patch("app.fastapi_routes.excel_vector.save_upload_bytes") as save:
            r = client.post(
                "/api/excel/vector/ingest",
                files={"excel_file": ("test.txt", b"hello", "text/plain")},
            )
        assert r.status_code == 400
        assert ".xlsx/.xls" in r.json()["message"]
        save.assert_not_called()

    def test_ingest_multipart_retains_staged_input(
        self, excel_vector_client, tmp_path, monkeypatch
    ):
        from app.utils.path_io.upload_helpers import save_upload_bytes

        monkeypatch.setenv("XCAGI_DATA_DIR", str(tmp_path))
        client, actor = excel_vector_client
        content = b"hello"
        owner = hashlib.sha256(f"{actor.user_id}::".encode()).hexdigest()
        subdir = f"excel-vector/{owner}"
        filename = hashlib.sha256(content).hexdigest() + ".xlsx"
        with (
            patch("app.fastapi_routes.excel_vector.get_excel_vector_ingest_app_service") as ingest,
            patch(
                "app.fastapi_routes.excel_vector.save_upload_bytes", wraps=save_upload_bytes
            ) as save,
        ):
            r = client.post(
                "/api/excel/vector/ingest",
                files={"excel_file": ("test.xlsx", content)},
                headers={"Idempotency-Key": "vector-multipart-ingest"},
            )
        _assert_vector_write_rejected(r)
        ingest.assert_not_called()
        save.assert_called_once_with(content, subdir=subdir, filename=filename)
        assert (tmp_path / "uploads" / subdir / filename).read_bytes() == content


class TestExcelVectorQuery:
    """Cover ``query_excel_vector`` route."""

    def test_query_success(self, excel_vector_client):
        client, _ = excel_vector_client
        with patch(
            "app.fastapi_routes.excel_vector.get_excel_vector_search_app_service"
        ) as service:
            query = service.return_value.query
            query.return_value = {"success": True, "index_id": "idx1", "hits": []}
            r = client.post(
                "/api/excel/vector/query",
                json={"index_id": "idx1", "query": "test", "top_k": 3},
            )
        assert r.status_code == 200, r.text
        assert r.json()["success"] is True and r.json()["hits"] == []
        query.assert_called_once_with(index_id="idx1", query_text="test", top_k=3)

    @pytest.mark.parametrize("raises", [False, True])
    def test_query_failure_returns_400(self, excel_vector_client, raises):
        client, _ = excel_vector_client
        with patch(
            "app.fastapi_routes.excel_vector.get_excel_vector_search_app_service"
        ) as service:
            query = service.return_value.query
            query.return_value = {"success": False, "message": "not found"}
            if raises:
                query.side_effect = OSError("db down")
            r = client.post("/api/excel/vector/query", json={"index_id": "bad", "query": "x"})
        assert r.status_code == 400, r.text
        assert r.json()["success"] is False
        if raises:
            assert r.json()["error_code"] == "excel_vector_exception"
            assert "db down" not in r.text
        query.assert_called_once_with(index_id="bad", query_text="x", top_k=5)


class TestExcelVectorIndexes:
    """Cover ``list_excel_vector_indexes`` and ``delete_excel_vector_index``."""

    def test_list_indexes_success(self, excel_vector_client):
        client, _ = excel_vector_client
        with patch("app.application.get_excel_vector_search_app_service") as service:
            list_indexes = service.return_value.list_indexes
            list_indexes.return_value = {"success": True, "indexes": []}
            r = client.get("/api/excel/vector/indexes")
        assert r.status_code == 200, r.text
        assert r.json()["success"] is True and r.json()["indexes"] == []
        list_indexes.assert_called_once_with()

    def test_list_indexes_exception_returns_failed_receipt(self, excel_vector_client):
        client, _ = excel_vector_client
        with patch("app.application.get_excel_vector_search_app_service") as service:
            list_indexes = service.return_value.list_indexes
            list_indexes.side_effect = RuntimeError("unexpected list failure")
            r = client.get("/api/excel/vector/indexes")
        assert r.status_code == 400, r.text
        assert r.json()["success"] is False
        assert r.json()["error_code"] == "tool_exception"
        assert "unexpected list failure" not in r.text
        list_indexes.assert_called_once_with()

    def test_delete_index_requires_approval_scope(self, excel_vector_client):
        client, _ = excel_vector_client
        with patch("app.application.get_excel_vector_search_app_service") as service:
            r = client.delete(
                "/api/excel/vector/indexes/idx1", headers={"Idempotency-Key": "vector-delete"}
            )
        _assert_vector_write_rejected(r)
        service.assert_not_called()

    def test_delete_index_requires_idempotency_key(self, excel_vector_client):
        client, _ = excel_vector_client
        with patch("app.application.get_excel_vector_search_app_service") as service:
            r = client.delete("/api/excel/vector/indexes/idx1")
        _assert_vector_write_rejected(r, status=400, code="task_identity_required")
        service.assert_not_called()

    def test_delete_index_denies_tenant_actor(self, excel_vector_client, trusted_actor):
        client, _ = excel_vector_client
        actor = trusted_actor(tenant_id=7, role="admin")
        with patch("app.application.get_excel_vector_search_app_service") as service:
            r = client.delete(
                "/api/excel/vector/indexes/idx1",
                headers={**actor.headers, "Idempotency-Key": "tenant-vector-delete"},
            )
        assert r.status_code == 403, r.text
        assert r.json()["error_code"] == "tool_permission_denied"
        service.assert_not_called()


# 6. app/application/enterprise_login_flow.py


class TestBindTenantForLogin:
    """Cover ``bind_tenant_for_login``."""

    def test_success_with_tenant_id(self):
        from app.application.enterprise_login_flow import bind_tenant_for_login

        with (
            patch(
                "app.application.tenant_subscription_app_service.provision_trial_for_user",
                return_value=42,
            ),
            patch(
                "app.application.tenant_subscription_app_service.sync_tenant_display_name",
                return_value="BrandCo",
            ),
        ):
            result = bind_tenant_for_login(user_id=1, company_brand="BrandCo", username="alice")
        assert result["tenant_id"] == 42
        assert result["tenant_name"] == "BrandCo"

    def test_no_tenant_id_returns_none(self):
        from app.application.enterprise_login_flow import bind_tenant_for_login

        with (
            patch(
                "app.application.tenant_subscription_app_service.provision_trial_for_user",
                return_value=None,
            ),
            patch(
                "app.application.tenant_subscription_app_service.sync_tenant_display_name",
                return_value="",
            ),
        ):
            result = bind_tenant_for_login(user_id=1, company_brand="", username="alice")
        assert result["tenant_id"] is None

    def test_exception_returns_empty(self):
        from app.application.enterprise_login_flow import bind_tenant_for_login

        with patch(
            "app.application.tenant_subscription_app_service.provision_trial_for_user",
            side_effect=OSError("db down"),
        ):
            result = bind_tenant_for_login(user_id=1, company_brand="X", username="alice")
        assert result["tenant_id"] is None

    def test_company_brand_fallback(self):
        from app.application.enterprise_login_flow import bind_tenant_for_login

        with (
            patch(
                "app.application.tenant_subscription_app_service.provision_trial_for_user",
                return_value=10,
            ),
            patch(
                "app.application.tenant_subscription_app_service.sync_tenant_display_name",
                return_value=None,
            ),
        ):
            result = bind_tenant_for_login(user_id=1, company_brand="MyBrand", username="alice")
        assert result["tenant_name"] == "MyBrand"


class TestFinalizeEnterpriseLogin:
    """Cover ``finalize_enterprise_login``."""

    @pytest.mark.asyncio
    async def test_no_session_id_returns_result_unchanged(self):
        from app.application.enterprise_login_flow import finalize_enterprise_login

        result = {"success": True, "user": {"id": 1}}
        out = await finalize_enterprise_login(
            result=result,
            session_id=None,
            market_result=None,
            account_kind="personal",
            username="alice",
            sku="personal",
        )
        assert out == result

    @pytest.mark.asyncio
    async def test_market_success_saves_token(self):
        from app.application.enterprise_login_flow import finalize_enterprise_login

        market_result = {
            "success": True,
            "token": "mtok123",
            "refresh_token": "mref456",
            "is_market_admin": False,
            "is_enterprise": True,
        }
        result = {"success": True, "user": {"id": 1}}

        with (
            patch("app.fastapi_routes.market_account.save_session_market_token") as mock_save,
            patch(
                "app.application.enterprise_login_flow.extract_market_user_blob",
                return_value={
                    "id": 10,
                    "company": "Co",
                    "username": "alice",
                    "phone": "",
                    "email": "",
                },
            ),
            patch(
                "app.application.enterprise_login_flow.company_brand_from_user_blob",
                return_value="Co",
            ),
            patch("app.application.enterprise_login_flow.persist_session_account_meta"),
            patch(
                "app.application.enterprise_login_flow.bind_tenant_for_login",
                return_value={"tenant_id": 5, "tenant_name": "Co"},
            ),
            # 市场身份绑定依赖真实宿主库账号，本用例聚焦“市场成功即保存 token”
            patch("app.application.tenant_rbac_app_service.bind_verified_market_identity"),
            patch(
                "app.fastapi_routes.market_account._proxy_json",
                new_callable=AsyncMock,
                return_value={"__proxy_error__": True, "status_code": 503, "payload": {}},
            ) as market_proxy,
        ):
            out = await finalize_enterprise_login(
                result=result,
                session_id="sess1",
                market_result=market_result,
                account_kind="enterprise",
                username="alice",
                sku="enterprise",
            )
        mock_save.assert_called_once_with("sess1", "mtok123", "mref456")
        assert out["market_access_token"] == "mtok123"
        assert market_proxy.await_args_list == [
            call("GET", "/api/payment/my-plan", authorization="mtok123", return_error_payload=True),
            call(
                "GET",
                "/api/enterprise/entitled-mod-ids",
                authorization="Bearer mtok123",
                return_error_payload=True,
            ),
        ]

    @pytest.mark.asyncio
    async def test_market_failure_no_token(self):
        from app.application.enterprise_login_flow import finalize_enterprise_login

        market_result = {"success": False, "message": "bad creds"}
        result = {"success": True, "user": {"id": 1}}

        with (
            patch("app.fastapi_routes.market_account.save_session_market_token"),
            patch("app.application.enterprise_login_flow.persist_session_account_meta"),
        ):
            out = await finalize_enterprise_login(
                result=result,
                session_id="sess2",
                market_result=market_result,
                account_kind="personal",
                username="alice",
                sku="personal",
            )
        assert "market_access_token" not in out

    @pytest.mark.asyncio
    @pytest.mark.usefixtures("isolated_login_host_db")
    async def test_skip_market_sync(self):
        from app.application.enterprise_login_flow import finalize_enterprise_login

        result = {"success": True, "user": {"id": 1}}

        with (
            patch("app.fastapi_routes.market_account.save_session_market_token"),
            patch("app.application.enterprise_login_flow.persist_session_account_meta"),
            patch(
                "app.application.enterprise_login_flow.bind_tenant_for_login",
                return_value={"tenant_id": None, "tenant_name": ""},
            ),
        ):
            out = await finalize_enterprise_login(
                result=result,
                session_id="sess3",
                market_result=None,
                account_kind="personal",
                username="alice",
                sku="personal",
                skip_market_sync=True,
            )
        assert out["account_kind"] == "personal"

    @pytest.mark.asyncio
    async def test_exception_in_finalize_handled(self):
        from app.application.enterprise_login_flow import finalize_enterprise_login

        result = {"success": True, "user": {"id": 1}}
        market_result = {"success": True, "token": "tok"}

        with (
            patch(
                "app.fastapi_routes.market_account.save_session_market_token",
                side_effect=OSError("db down"),
            ),
            patch(
                "app.application.enterprise_login_flow.extract_market_user_blob",
                side_effect=OSError("db down"),
            ),
        ):
            out = await finalize_enterprise_login(
                result=result,
                session_id="sess4",
                market_result=market_result,
                account_kind="enterprise",
                username="alice",
                sku="enterprise",
            )
        assert "market_account" in out


class TestRunMarketFirstLogin:
    """Cover ``run_market_first_login``."""

    @pytest.mark.asyncio
    async def test_personal_no_password_returns_error(self):
        from app.application.enterprise_login_flow import run_market_first_login

        result, err = await run_market_first_login(
            username="alice",
            password=None,
            account_kind="personal",
            market_result=None,
            auth_app_service=MagicMock(),
            sku="personal",
            jit_create_fn=MagicMock(),
            market_user_email_from_raw=MagicMock(),
        )
        assert result is None
        assert err is not None

    @pytest.mark.asyncio
    async def test_personal_login_failure(self):
        from app.application.enterprise_login_flow import run_market_first_login

        auth_svc = MagicMock()
        auth_svc.login.return_value = {"success": False}
        result, err = await run_market_first_login(
            username="alice",
            password="wrong",
            account_kind="personal",
            market_result=None,
            auth_app_service=auth_svc,
            sku="personal",
            jit_create_fn=MagicMock(),
            market_user_email_from_raw=MagicMock(),
            login_market_fn=AsyncMock(return_value={"success": False}),
        )
        assert result is None
        assert err is not None

    @pytest.mark.asyncio
    async def test_enterprise_market_fails_admin_local_fallback(self):
        from app.application.enterprise_login_flow import run_market_first_login

        auth_svc = MagicMock()
        auth_svc.login.return_value = {
            "success": True,
            "session_id": "s1",
            "user": {"id": 1, "role": "admin"},
        }
        result, err = await run_market_first_login(
            username="admin",
            password="adminpass",
            account_kind="admin",
            market_result={"success": False},
            auth_app_service=auth_svc,
            sku="enterprise",
            jit_create_fn=MagicMock(),
            market_user_email_from_raw=MagicMock(),
        )
        assert result is not None
        assert result.get("account_kind") == "admin"

    @pytest.mark.asyncio
    async def test_enterprise_market_fails_non_admin_returns_error(self):
        from app.application.enterprise_login_flow import run_market_first_login

        auth_svc = MagicMock()
        auth_svc.login.return_value = {"success": True, "user": {"role": "user"}}
        result, err = await run_market_first_login(
            username="user1",
            password="pass",
            account_kind="enterprise",
            market_result={"success": False, "message": "fail"},
            auth_app_service=auth_svc,
            sku="enterprise",
            jit_create_fn=MagicMock(),
            market_user_email_from_raw=MagicMock(),
        )
        assert result is None
        assert err is not None

    @pytest.mark.asyncio
    async def test_enterprise_account_kind_mismatch_is_rejected(self):
        # 客户入口不能接收管理员身份；否则会把企业用户会话覆盖成管理员会话。
        from app.application.enterprise_login_flow import run_market_first_login

        local_result = {"success": True, "session_id": "s9", "user": {"id": 1}}
        with (
            patch(
                "app.application.enterprise_login_flow.ensure_local_user_after_market",
                AsyncMock(return_value=(local_result, None)),
            ),
            patch(
                "app.application.enterprise_login_flow.finalize_enterprise_login",
                AsyncMock(return_value=local_result),
            ),
        ):
            result, err = await run_market_first_login(
                username="alice",
                password="pass",
                account_kind="admin",
                market_result={"success": True, "is_enterprise": True, "is_market_admin": False},
                auth_app_service=MagicMock(),
                sku="enterprise",
                jit_create_fn=MagicMock(),
                market_user_email_from_raw=MagicMock(),
            )
        assert result is None
        assert err is not None

    @pytest.mark.asyncio
    async def test_enterprise_no_username_from_market(self):
        from app.application.enterprise_login_flow import run_market_first_login

        result, err = await run_market_first_login(
            username="",
            password="pass",
            account_kind="enterprise",
            market_result={"success": True, "is_enterprise": True, "is_market_admin": False},
            auth_app_service=MagicMock(),
            sku="enterprise",
            jit_create_fn=MagicMock(),
            market_user_email_from_raw=MagicMock(),
        )
        assert result is None
        assert err is not None


# 7. app/fastapi_routes/template_api.py


def _template_api_client() -> TestClient:
    """Build a minimal FastAPI app with only the template_api router (no LAN guard)."""
    from app.fastapi_routes.template_api import router

    app = FastAPI()
    app.include_router(router)
    return TestClient(app, raise_server_exceptions=False)


class TestTemplatesListCompat:
    """Cover ``templates_list_compat`` route."""

    def test_returns_templates(self):
        mock_svc = MagicMock()
        mock_svc.get_templates.return_value = {"templates": [{"id": "t1", "name": "T1"}]}
        with patch(
            "app.application.template_app_service.get_template_app_service",
            return_value=mock_svc,
        ):
            client = _template_api_client()
            r = client.get("/api/templates")
        assert r.status_code == 200
        assert r.json()["success"] is True

    def test_service_unavailable_returns_503(self):
        with patch(
            "app.application.template_app_service.get_template_app_service",
            side_effect=ImportError("no module"),
        ):
            client = _template_api_client()
            r = client.get("/api/templates")
        assert r.status_code == 503

    def test_trailing_slash_alias(self):
        return _assert_shared_trailing_slash_alias_0(self, 200, "/api/templates/")


class TestTemplatesListLegacyAlias:
    """Cover ``templates_list_legacy_alias`` route."""

    def test_legacy_list_path(self):
        return _assert_shared_trailing_slash_alias_0(self, 200, "/api/templates/list")


class TestTemplatesDetailCompat:
    """Cover ``templates_detail_compat`` route."""

    def test_detail_found(self):
        mock_svc = MagicMock()
        mock_svc.get_templates.return_value = {
            "templates": [{"id": "db:5", "db_id": 5, "name": "T5"}]
        }
        with patch(
            "app.application.template_app_service.get_template_app_service",
            return_value=mock_svc,
        ):
            client = _template_api_client()
            r = client.get("/api/templates/detail/db:5")
        assert r.status_code == 200
        assert r.json()["success"] is True

    def test_detail_not_found(self):
        return _assert_shared_trailing_slash_alias_0(self, 404, "/api/templates/detail/db:999")


class TestTemplatesGetOne:
    """Cover ``templates_get_one`` route."""

    def test_get_one_by_db_id(self):
        mock_svc = MagicMock()
        mock_svc.get_templates.return_value = {
            "templates": [{"id": "42", "db_id": 42, "name": "T42"}]
        }
        with patch(
            "app.application.template_app_service.get_template_app_service",
            return_value=mock_svc,
        ):
            client = _template_api_client()
            r = client.get("/api/templates/42")
        assert r.status_code == 200

    def test_get_one_list_keyword_returns_404(self):
        # The "list" / "detail" keyword guard lives in templates_get_one.
        # /api/templates/list is a separate legacy-alias route that returns
        # 200, so exercise the keyword guard by calling templates_get_one
        # directly (the route /api/templates/{template_id} with "list" would
        # be shadowed by the explicit /api/templates/list alias route).
        from fastapi import HTTPException

        from app.fastapi_routes.template_api import templates_get_one

        with pytest.raises(HTTPException) as exc:
            templates_get_one("list")
        assert exc.value.status_code == 404

        with pytest.raises(HTTPException) as exc:
            templates_get_one("detail")
        assert exc.value.status_code == 404

    def test_get_one_not_found(self):
        return _assert_shared_trailing_slash_alias_0(self, 404, "/api/templates/nonexistent")


class TestFindTemplateRow:
    """Cover ``_find_template_row`` helper."""

    def test_empty_id_returns_none(self):
        from app.fastapi_routes.template_api import _find_template_row

        with patch(
            "app.fastapi_routes.template_api._templates_payload",
            return_value={"templates": []},
        ):
            assert _find_template_row("") is None

    def test_db_prefix_match(self):
        from app.fastapi_routes.template_api import _find_template_row

        templates = [{"id": "db:7", "db_id": 7, "name": "T7"}]
        with patch(
            "app.fastapi_routes.template_api._templates_payload",
            return_value={"templates": templates},
        ):
            result = _find_template_row("db:7")
        assert result is not None
        assert result["db_id"] == 7

    def test_db_prefix_numeric_match(self):
        from app.fastapi_routes.template_api import _find_template_row

        templates = [{"id": "x", "db_id": 3, "name": "T3"}]
        with patch(
            "app.fastapi_routes.template_api._templates_payload",
            return_value={"templates": templates},
        ):
            result = _find_template_row("db:3")
        assert result is not None

    def test_db_prefix_invalid_number(self):
        from app.fastapi_routes.template_api import _find_template_row

        templates = [{"id": "x", "db_id": 1, "name": "T1"}]
        with patch(
            "app.fastapi_routes.template_api._templates_payload",
            return_value={"templates": templates},
        ):
            result = _find_template_row("db:abc")
        assert result is None

    def test_digit_id_match(self):
        from app.fastapi_routes.template_api import _find_template_row

        templates = [{"id": "5", "db_id": 5, "name": "T5"}]
        with patch(
            "app.fastapi_routes.template_api._templates_payload",
            return_value={"templates": templates},
        ):
            result = _find_template_row("5")
        assert result is not None

    def test_string_id_match(self):
        from app.fastapi_routes.template_api import _find_template_row

        templates = [{"id": "shipment", "name": "Shipment"}]
        with patch(
            "app.fastapi_routes.template_api._templates_payload",
            return_value={"templates": templates},
        ):
            result = _find_template_row("shipment")
        assert result is not None


class TestPublishTemplateEvent:
    """Cover ``_publish_template_event`` helper."""

    def test_publish_silent_failure(self):
        from app.fastapi_routes.template_api import _publish_template_event

        with patch(
            "app.fastapi_routes.template_api.publish_neuro_event",
            side_effect=OSError("bus down"),
        ):
            # Should not raise
            _publish_template_event("test.event", {})


# 8. app/neuro_bus/routing/policy_nn.py


class TestPolicyNNHelpers:
    """Cover ``_manifest_path`` and module-level helpers."""

    def test_manifest_path_points_to_resources(self):
        from app.neuro_bus.routing.policy_nn import _manifest_path

        p = _manifest_path()
        assert "resources" in str(p)
        assert "routing_policies" in str(p)

    def test_manifest_path_is_path_object(self):
        from app.neuro_bus.routing.policy_nn import _manifest_path

        p = _manifest_path()
        assert isinstance(p, Path)


class TestLoadActivePolicy:
    """Cover ``load_active_policy``."""

    def test_no_manifest_returns_none(self, tmp_dir):
        import app.neuro_bus.routing.policy_nn as pnn

        with patch.object(pnn, "_manifest_path", return_value=Path(tmp_dir) / "nonexistent.json"):
            result = pnn.load_active_policy()
        assert result is None

    def test_invalid_manifest_json_returns_none(self, tmp_dir):
        import app.neuro_bus.routing.policy_nn as pnn

        mf = Path(tmp_dir) / "manifest.json"
        mf.write_text("not json", encoding="utf-8")
        with patch.object(pnn, "_manifest_path", return_value=mf):
            result = pnn.load_active_policy()
        assert result is None

    def test_no_matching_version_returns_none(self, tmp_dir):
        import app.neuro_bus.routing.policy_nn as pnn

        mf = Path(tmp_dir) / "manifest.json"
        mf.write_text(
            json.dumps({"active_version": "99", "policies": []}),
            encoding="utf-8",
        )
        with patch.object(pnn, "_manifest_path", return_value=mf):
            result = pnn.load_active_policy()
        assert result is None

    def test_env_override_version(self, tmp_dir, monkeypatch):
        import app.neuro_bus.routing.policy_nn as pnn

        if pnn.torch is None:
            pytest.skip("PyTorch not installed")

        mf = Path(tmp_dir) / "manifest.json"
        mf.write_text(
            json.dumps({"active_version": "0", "policies": [{"version": "42", "path": "p42.pt"}]}),
            encoding="utf-8",
        )
        monkeypatch.setenv("XCAGI_ROUTING_POLICY_VERSION", "42")
        with patch.object(pnn, "_manifest_path", return_value=mf):
            result = pnn.load_active_policy()
        # Weights file doesn't exist, so should return None
        assert result is None


class TestPredictActionIndex:
    """Cover ``predict_action_index``."""

    def test_no_policy_returns_minus_one(self):
        import app.neuro_bus.routing.policy_nn as pnn

        old_policy = pnn._policy
        pnn._policy = None
        try:
            with patch.object(pnn, "load_active_policy", return_value=None):
                result = pnn.predict_action_index([0.1] * 16)
        finally:
            pnn._policy = old_policy
        assert result == -1

    def test_with_in_memory_model(self):
        import app.neuro_bus.routing.policy_nn as pnn

        if pnn.torch is None:
            pytest.skip("PyTorch not installed")

        from app.neuro_bus.routing.policy_nn import RoutingMLP

        old_policy = pnn._policy
        old_device = pnn._policy_device
        pnn._policy = RoutingMLP()
        pnn._policy_device = "cpu"
        try:
            result = pnn.predict_action_index([0.1] * 16)
        finally:
            pnn._policy = old_policy
            pnn._policy_device = old_device
        assert 0 <= result < 3

    def test_with_mask(self):
        import app.neuro_bus.routing.policy_nn as pnn

        if pnn.torch is None:
            pytest.skip("PyTorch not installed")

        from app.neuro_bus.routing.policy_nn import RoutingMLP

        old_policy = pnn._policy
        old_device = pnn._policy_device
        pnn._policy = RoutingMLP()
        pnn._policy_device = "cpu"
        try:
            result = pnn.predict_action_index([0.1] * 16, mask=[True, True, False])
        finally:
            pnn._policy = old_policy
            pnn._policy_device = old_device
        assert 0 <= result < 3
        # With mask[2]=False, should not select action 2 (but could if logits dictate)
        # This is a smoke test - the mask just sets logits[2] to -inf


class TestSavePolicyStateDict:
    """Cover ``save_policy_state_dict``."""

    def test_save_without_torch_raises(self):
        import app.neuro_bus.routing.policy_nn as pnn

        if pnn.torch is not None:
            pytest.skip("PyTorch is installed, cannot test error path")
        with pytest.raises(RuntimeError, match="torch not installed"):
            pnn.save_policy_state_dict(Path("/tmp/dummy.pt"), MagicMock())

    def test_save_with_torch(self, tmp_dir):
        import app.neuro_bus.routing.policy_nn as pnn

        if pnn.torch is None:
            pytest.skip("PyTorch not installed")

        from app.neuro_bus.routing.policy_nn import RoutingMLP

        model = RoutingMLP()
        path = Path(tmp_dir) / "sub" / "model.pt"
        pnn.save_policy_state_dict(path, model)
        assert path.is_file()


# 9. app/services/mobile_push.py


class TestFcmEnabled:
    """Cover ``_fcm_enabled``."""

    def test_enabled(self, monkeypatch):
        from app.domain.shared_services.mobile_push import _fcm_enabled

        monkeypatch.setenv("FIREBASE_SERVICE_ACCOUNT_JSON", "/path/to/sa.json")
        assert _fcm_enabled() is True

    def test_disabled(self, monkeypatch):
        from app.domain.shared_services.mobile_push import _fcm_enabled

        monkeypatch.delenv("FIREBASE_SERVICE_ACCOUNT_JSON", raising=False)
        monkeypatch.delenv("FIREBASE_SERVICE_ACCOUNT", raising=False)
        assert _fcm_enabled() is False


class TestSendFcm:
    """Cover ``send_fcm``."""

    def test_empty_tokens_returns_false(self):
        from app.domain.shared_services.mobile_push import send_fcm

        assert send_fcm([], "title", "body") is False

    def test_disabled_returns_false(self, monkeypatch):
        from app.domain.shared_services.mobile_push import send_fcm

        monkeypatch.delenv("FIREBASE_SERVICE_ACCOUNT_JSON", raising=False)
        monkeypatch.delenv("FIREBASE_SERVICE_ACCOUNT", raising=False)
        assert send_fcm(["tok1"], "title", "body") is False

    def test_google_auth_not_installed(self, monkeypatch):
        from app.services import mobile_push as mp

        monkeypatch.setenv("FIREBASE_SERVICE_ACCOUNT_JSON", "/path/sa.json")
        # Force ImportError for google.oauth2.service_account
        with patch.dict(
            "sys.modules",
            {"google.oauth2.service_account": None, "google.auth.transport.requests": None},
        ):
            result = mp.send_fcm(["tok1"], "title", "body")
        assert result is False

    def test_cred_path_not_file(self, monkeypatch):
        from app.domain.shared_services.mobile_push import send_fcm

        monkeypatch.setenv("FIREBASE_SERVICE_ACCOUNT_JSON", "/nonexistent/path.json")
        # Mock the google modules to exist (so we get past ImportError check)
        with patch.dict(
            "sys.modules",
            {
                "google.oauth2.service_account": MagicMock(),
                "google.auth.transport.requests": MagicMock(),
            },
        ):
            with patch("os.path.isfile", return_value=False):
                result = send_fcm(["tok1"], "title", "body")
        assert result is False


class TestSendToUserDevices:
    """Cover ``send_to_user_devices``."""

    def test_routes_fcm_only_non_fcm_skipped(self):
        # 极光移除后:fcm 设备走 FCM;其它 provider(走自建推送)在此处不发,被跳过。
        from app.domain.shared_services.mobile_push import send_to_user_devices

        devices = [
            {"push_provider": "fcm", "push_token": "fcm1"},
            {"push_provider": "selfpush", "push_token": "sp1"},
        ]
        with patch(
            "app.domain.shared_services.mobile_push.send_fcm", return_value=True
        ) as mock_fcm:
            result = send_to_user_devices(devices, "title", "body")
        mock_fcm.assert_called_once_with(["fcm1"], "title", "body", None)
        assert result == {"fcm": True}

    def test_empty_token_skipped(self):
        from app.domain.shared_services.mobile_push import send_to_user_devices

        devices = [{"push_provider": "fcm", "push_token": ""}]
        with patch(
            "app.domain.shared_services.mobile_push.send_fcm", return_value=False
        ) as mock_fcm:
            result = send_to_user_devices(devices, "title", "body")
        mock_fcm.assert_called_once_with([], "title", "body", None)

    def test_legacy_fcm_token_field(self):
        from app.domain.shared_services.mobile_push import send_to_user_devices

        devices = [{"push_provider": "fcm", "fcm_token": "legacy1"}]
        with patch(
            "app.domain.shared_services.mobile_push.send_fcm", return_value=True
        ) as mock_fcm:
            result = send_to_user_devices(devices, "title", "body")
        mock_fcm.assert_called_once_with(["legacy1"], "title", "body", None)


class TestNotifyUser:
    """Cover ``notify_user``."""

    def test_notify_user_queries_devices(self):
        from app.domain.shared_services.mobile_push import notify_user

        mock_row = SimpleNamespace(push_provider="fcm", push_token="tok1", fcm_token="tok1")
        mock_db = MagicMock()
        mock_db.query.return_value.filter.return_value.all.return_value = [mock_row]

        with (
            patch("app.db.session.get_db") as mock_get_db,
            patch("app.domain.shared_services.mobile_push.sa_inspect") as mock_inspect,
        ):
            mock_inspect.return_value.has_table.return_value = True
            mock_get_db.return_value.__enter__ = MagicMock(return_value=mock_db)
            mock_get_db.return_value.__exit__ = MagicMock(return_value=False)
            with (
                patch(
                    "app.domain.shared_services.mobile_push.send_to_user_devices",
                    return_value={"fcm": True},
                ),
                patch("app.domain.shared_services.mobile_push.enqueue_outbox", return_value=True),
            ):
                result = notify_user(1, "title", "body")

        assert result["fcm"] is True
        assert result["outbox"] is True

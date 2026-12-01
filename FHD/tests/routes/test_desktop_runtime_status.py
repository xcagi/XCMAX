"""Tests for app.fastapi_routes.desktop_runtime — coverage ramp C3.3-a.

Covers:
* ``GET /api/desktop/status`` happy / corrupt profile / missing dirs.
* ``POST /api/desktop/model/download`` request validation and download call.
"""

from __future__ import annotations

import json
from contextlib import contextmanager as _shared_scope_contextmanager
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.fastapi_routes.desktop_runtime import router
from tests.fixtures.xiaox_qualification import synthetic_qualification


@_shared_scope_contextmanager
def _shared_scope_status_includes_db_recovery_0():
    with (
        patch(
            "app.fastapi_routes.desktop_runtime.ensure_desktop_dirs",
            return_value={
                "root": Path("/tmp/x"),
                "data": Path("/tmp/x/data"),
                "mods": Path("/tmp/x/mods"),
                "models": Path("/tmp/x/models"),
            },
        ),
        patch(
            "app.fastapi_routes.desktop_runtime.load_or_create_profile",
            return_value=(MagicMock(), MagicMock()),
        ),
        patch("app.fastapi_routes.desktop_runtime.resolve_storage_mode", return_value="sqlite"),
        patch("app.fastapi_routes.desktop_runtime.is_desktop_mode", return_value=True),
    ):
        yield None


@pytest.fixture
def client() -> TestClient:
    from unittest.mock import MagicMock

    from app.infrastructure.auth.dependencies import get_logged_in_user

    app = FastAPI()
    app.state.mods_full_load_done = True
    app.state.mods_background_load_scheduled = False
    app.include_router(router)
    app.dependency_overrides[get_logged_in_user] = lambda: MagicMock(id=1, is_active=True)
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture
def anon_client() -> TestClient:
    app = FastAPI()
    app.state.mods_full_load_done = True
    app.state.mods_background_load_scheduled = False
    app.include_router(router)
    with TestClient(app) as test_client:
        yield test_client


def test_runtime_qualification_requires_login_before_any_model_probe(anon_client):
    with patch("app.application.agent_runtime.configuration.get_account_runtime_settings") as setup:
        response = anon_client.post(
            "/api/desktop/agent-runtime/qualification", json={"retry": True}
        )
    assert response.status_code == 401
    setup.assert_not_called()


def test_runtime_qualification_status_requires_login_without_preparing(anon_client):
    with patch("app.application.agent_runtime.configuration.get_account_runtime_settings") as setup:
        response = anon_client.get("/api/desktop/agent-runtime/qualification")
    assert response.status_code == 401
    setup.assert_not_called()


def test_runtime_qualification_status_reads_authenticated_owner_without_model_calls(client):
    public_status = {
        "success": True,
        "runtime": "xiaox",
        "qualification": "in_progress",
        "route": {"route_identity": "current-route"},
        "checks": {},
        "message": "当前账号正在验收",
    }
    with (
        patch(
            "app.application.agent_runtime.configuration.get_account_runtime_status",
            return_value=public_status,
            create=True,
        ) as read_status,
        patch("app.infrastructure.xiaox.qualification.qualify_runtime") as probe,
    ):
        response = client.get("/api/desktop/agent-runtime/qualification?owner=another-account")
    assert response.status_code == 200
    assert response.json() == {**public_status, "managed_by": "account"}
    assert response.headers["cache-control"] == "no-store"
    read_status.assert_called_once_with("1")
    probe.assert_not_called()


def test_runtime_qualification_status_preserves_actionable_configuration_failure(client):
    from app.application.agent_runtime.configuration import RuntimeSetupError

    with patch(
        "app.application.agent_runtime.configuration.get_account_runtime_status",
        side_effect=RuntimeSetupError("runtime_configuration_required", "请核对模型设置"),
        create=True,
    ):
        response = client.get("/api/desktop/agent-runtime/qualification")
    assert response.status_code == 409
    assert response.json() == {
        "success": False,
        "qualification": "blocked",
        "managed_by": "account",
        "error_code": "runtime_configuration_required",
        "message": "请核对模型设置",
        "checks": {},
    }


def test_runtime_qualification_status_does_not_override_operator_configuration(client, monkeypatch):
    monkeypatch.setenv("XCAGI_AGENT_RUNTIME_CONFIG", "/operator/runtime.json")
    settings = object()
    with (
        patch("app.infrastructure.xiaox.policy.runtime_settings", return_value=settings),
        patch(
            "app.application.agent_runtime.configuration.runtime_qualification_status",
            return_value={"success": True, "qualification": "required", "checks": {}},
            create=True,
        ) as read_status,
        patch("app.application.agent_runtime.configuration.get_account_runtime_settings") as setup,
        patch("app.infrastructure.xiaox.qualification.qualify_runtime") as probe,
    ):
        response = client.get("/api/desktop/agent-runtime/qualification")
    assert response.status_code == 200
    assert response.json()["managed_by"] == "deployment"
    assert response.json()["qualification"] == "required"
    read_status.assert_called_once_with(settings)
    setup.assert_not_called()
    probe.assert_not_called()


def test_runtime_qualification_uses_authenticated_owner_and_safe_result(client):
    selected = MagicMock()
    selected.require_qualified.return_value.runtime_identity.return_value = {
        "route_identity": "public-route-id",
        "model": "litellm/team-model",
    }
    with patch(
        "app.application.agent_runtime.configuration.get_account_runtime_settings",
        return_value=selected,
    ) as setup:
        response = client.post(
            "/api/desktop/agent-runtime/qualification", json={"retry": True, "owner": "other-owner"}
        )
    assert response.status_code == 200
    setup.assert_called_once_with("1", retry=True)
    assert response.json()["qualification"] == "passed"
    assert response.json()["route"]["route_identity"] == "public-route-id"


def test_runtime_qualification_failure_remains_actionable(client):
    from app.application.agent_runtime.configuration import RuntimeSetupError

    with patch(
        "app.application.agent_runtime.configuration.get_account_runtime_settings",
        side_effect=RuntimeSetupError("runtime_configuration_required", "请核对模型设置"),
    ):
        response = client.post("/api/desktop/agent-runtime/qualification", json={})
    assert response.status_code == 409
    assert response.json() == {
        "success": False,
        "error_code": "runtime_configuration_required",
        "message": "请核对模型设置",
        "checks": {},
    }


@pytest.mark.parametrize("method", ["get", "post"])
@pytest.mark.parametrize("kind", ["policy", "known", "unknown"])
def test_runtime_qualification_errors_expose_only_public_codes_and_checks(client, method, kind):
    from app.application.agent_runtime.configuration import RuntimeSetupError
    from app.infrastructure.xiaox.policy import RuntimePolicyError

    private = "/private/runtime/secret.json Bearer sensitive-probe-token"
    error = (
        RuntimePolicyError(private)
        if kind == "policy"
        else RuntimeSetupError(
            "runtime_configuration_required" if kind == "known" else private,
            private,
            checks={
                "responses_stream": "PASS",
                "multi_turn_tools": "FAIL",
                "business_receipt_verified": private,
                private: "PASS",
            },
        )
    )
    operation = "get_account_runtime_status" if method == "get" else "get_account_runtime_settings"
    with patch(f"app.application.agent_runtime.configuration.{operation}", side_effect=error):
        response = getattr(client, method)(
            "/api/desktop/agent-runtime/qualification", **({"json": {}} if method == "post" else {})
        )
    assert response.status_code == 409
    assert private not in response.text and "sensitive-probe-token" not in response.text
    assert response.json()["error_code"] == (
        "runtime_configuration_required" if kind == "known" else "runtime_not_qualified"
    )
    assert response.json()["checks"] == (
        {} if kind == "policy" else {"responses_stream": "PASS", "multi_turn_tools": "FAIL"}
    )
    if method == "get":
        assert response.headers["cache-control"] == "no-store"
        assert response.json()["qualification"] == "blocked"


@pytest.mark.parametrize("method", ["GET", "POST"])
def test_runtime_qualification_keeps_internal_policy_diagnostics_private(
    client, monkeypatch, method
):
    from app.infrastructure.xiaox.policy import RuntimePolicyError

    monkeypatch.setenv("XCAGI_AGENT_RUNTIME_CONFIG", "/fixture/operator-runtime.json")
    diagnostic = "internal runtime diagnostic: /fixture/private/account-state.json"
    with patch(
        "app.infrastructure.xiaox.policy.runtime_settings",
        side_effect=RuntimePolicyError(diagnostic),
    ):
        response = client.request(method, "/api/desktop/agent-runtime/qualification", json={})
    assert response.status_code == 409
    assert response.json()["error_code"] == "runtime_not_qualified"
    assert response.json()["message"] == "运行配置尚未通过核验，请检查模型设置或联系部署管理员。"
    assert diagnostic not in response.text


@pytest.mark.parametrize(
    "mode", ["qualified", "single_step_receipt", "missing_receipt", "invalid_config"]
)
def test_runtime_check_honors_explicit_deployment_without_qualifying_account_default(
    client,
    tmp_path,
    monkeypatch,
    mode,
):
    from app.infrastructure.xiaox.policy import (
        CODEX_VERSION,
        QUALIFICATION_CHECKS,
        ModelRoute,
        qualification_host_identity,
    )

    route = ModelRoute(
        "http://127.0.0.1:9876/v1", "operator-model", "enterprise", "local", 32000, 4000
    )
    receipt = tmp_path / "qualification.json"
    if mode in {"qualified", "single_step_receipt"}:
        # Synthetic contract fixture; never a production qualification receipt.
        receipt.write_text(
            json.dumps(
                synthetic_qualification(
                    route,
                    receipt.parent,
                    checks=dict.fromkeys(
                        QUALIFICATION_CHECKS if mode == "qualified" else QUALIFICATION_CHECKS[:-1],
                        "PASS",
                    ),
                )
            )
        )
    config = tmp_path / "runtime.json"
    config.write_text(
        "invalid"
        if mode == "invalid_config"
        else json.dumps(
            {
                "route": {
                    "base_url": route.base_url,
                    "model": route.model,
                    "provider_id": route.provider_id,
                    "upstream_vendor": route.upstream_vendor,
                    "context_window": route.context_window,
                    "max_output_tokens": route.max_output_tokens,
                },
                "runtime_root": str(tmp_path),
                "qualification_file": str(receipt),
            }
        )
    )
    monkeypatch.setenv("XCAGI_AGENT_RUNTIME_CONFIG", str(config))
    original = receipt.read_bytes() if receipt.exists() else None
    with (
        patch("app.application.agent_runtime.configuration.get_account_runtime_settings") as setup,
        patch(
            "app.application.agent_runtime.configuration.get_deployment_runtime_settings"
        ) as operator,
        patch("app.infrastructure.xiaox.qualification.qualify_runtime") as producer,
    ):
        response = client.post("/api/desktop/agent-runtime/qualification", json={"retry": True})
    setup.assert_not_called()
    operator.assert_not_called()
    producer.assert_not_called()
    assert (receipt.read_bytes() if receipt.exists() else None) == original
    assert not receipt.with_name("setup-attempt.json").exists()
    assert response.status_code == (200 if mode == "qualified" else 409)
    if mode == "qualified":
        assert response.json()["route"]["model"] == "operator-model"
    else:
        assert response.json()["success"] is False


class TestDesktopStatus:
    def test_returns_full_status(self, client: TestClient) -> None:
        with (
            patch(
                "app.fastapi_routes.desktop_runtime.ensure_desktop_dirs",
                return_value={
                    "root": Path("/tmp/x"),
                    "data": Path("/tmp/x/data"),
                    "mods": Path("/tmp/x/mods"),
                    "models": Path("/tmp/x/models"),
                },
            ),
            patch(
                "app.fastapi_routes.desktop_runtime.load_or_create_profile",
                return_value=(MagicMock(), MagicMock()),
            ),
            patch("app.fastapi_routes.desktop_runtime.resolve_storage_mode", return_value="sqlite"),
            patch("app.fastapi_routes.desktop_runtime.is_desktop_mode", return_value=True),
            patch(
                "app.fastapi_app.startup_timing.startup_timing_snapshot",
                return_value={"phase1": 1.2},
            ),
        ):
            r = client.get("/api/desktop/status")
        assert r.status_code == 200
        data = r.json()
        assert data["desktopMode"] is True
        assert "startup_timing" in data or "timing" in data or data.get("storageMode") == "sqlite"

    def test_status_no_startup_timing_module(self, client: TestClient) -> None:
        with (
            patch(
                "app.fastapi_routes.desktop_runtime.ensure_desktop_dirs",
                return_value={
                    "root": Path("/tmp/x"),
                    "data": Path("/tmp/x/data"),
                    "mods": Path("/tmp/x/mods"),
                    "models": Path("/tmp/x/models"),
                },
            ),
            patch(
                "app.fastapi_routes.desktop_runtime.load_or_create_profile",
                return_value=(MagicMock(), MagicMock()),
            ),
            patch(
                "app.fastapi_routes.desktop_runtime.resolve_storage_mode", return_value="postgres"
            ),
            patch("app.fastapi_routes.desktop_runtime.is_desktop_mode", return_value=False),
            patch(
                "app.fastapi_app.startup_timing.startup_timing_snapshot",
                side_effect=ImportError("module missing"),
            ),
        ):
            r = client.get("/api/desktop/status")
        assert r.status_code == 200
        data = r.json()
        assert data["desktopMode"] is False

    def test_status_includes_db_recovery_ok_when_env_unset(self, client: TestClient) -> None:
        """未设置 XCAGI_DESKTOP_DB_RECOVERY 时 dbRecovery.action 应为 'ok'。"""
        import os as _os

        _os.environ.pop("XCAGI_DESKTOP_DB_RECOVERY", None)
        with _shared_scope_status_includes_db_recovery_0():
            r = client.get("/api/desktop/status")
        data = r.json()
        assert data["dbRecovery"]["action"] == "ok"
        assert "lastBackup" in data

    def test_status_includes_db_recovery_restored(self, client: TestClient, monkeypatch) -> None:
        """XCAGI_DESKTOP_DB_RECOVERY=restored:xxx 时 dbRecovery 应反映恢复来源。"""
        monkeypatch.setenv("XCAGI_DESKTOP_DB_RECOVERY", "restored:xcagi-v1-20260705.db")
        with _shared_scope_status_includes_db_recovery_0():
            r = client.get("/api/desktop/status")
        data = r.json()
        assert data["dbRecovery"]["action"] == "restored"
        assert data["dbRecovery"]["detail"] == "xcagi-v1-20260705.db"

    def test_status_includes_db_recovery_corrupt_no_backup(
        self, client: TestClient, monkeypatch
    ) -> None:
        """XCAGI_DESKTOP_DB_RECOVERY=corrupt_no_backup 时 dbRecovery.action 应为 'corrupt_no_backup'。"""
        monkeypatch.setenv("XCAGI_DESKTOP_DB_RECOVERY", "corrupt_no_backup")
        with _shared_scope_status_includes_db_recovery_0():
            r = client.get("/api/desktop/status")
        data = r.json()
        assert data["dbRecovery"]["action"] == "corrupt_no_backup"


class TestMobilePairingStatus:
    """``GET /api/desktop/mobile-pairing-status`` — 桌面设置页「移动端连接」绑定状态。"""

    def test_requires_login(self, anon_client: TestClient) -> None:
        r = anon_client.get("/api/desktop/mobile-pairing-status")
        assert r.status_code == 401

    def test_not_paired_when_no_relay_cached(self, client: TestClient) -> None:
        with patch(
            "app.application.facades.mobile_relay_facade.cached_desktop_relay_payload",
            return_value=None,
        ):
            r = client.get("/api/desktop/mobile-pairing-status")
        assert r.status_code == 200
        data = r.json()
        assert data == {"paired": False, "mobileUsername": "", "lastRelaySyncAt": 0}

    def test_paired_with_mobile_username(self, client: TestClient) -> None:
        with patch(
            "app.application.facades.mobile_relay_facade.cached_desktop_relay_payload",
            return_value={
                "paired": True,
                "mobile_username": "李雷",
                "last_relay_sync_at": 1_700_000_000,
            },
        ):
            r = client.get("/api/desktop/mobile-pairing-status")
        assert r.status_code == 200
        data = r.json()
        assert data == {"paired": True, "mobileUsername": "李雷", "lastRelaySyncAt": 1_700_000_000}

    def test_recoverable_error_falls_back_to_not_paired(self, client: TestClient) -> None:
        with patch(
            "app.application.facades.mobile_relay_facade.cached_desktop_relay_payload",
            side_effect=OSError("disk unavailable"),
        ):
            r = client.get("/api/desktop/mobile-pairing-status")
        assert r.status_code == 200
        assert r.json() == {"paired": False, "mobileUsername": "", "lastRelaySyncAt": 0}


class TestDownloadModel:
    def test_support_bundle_requires_login(self, anon_client: TestClient) -> None:
        with patch("app.fastapi_routes.desktop_runtime.is_desktop_mode", return_value=True):
            r = anon_client.get("/api/desktop/support-bundle")
        assert r.status_code == 401

    def test_invalid_request_body(self, client: TestClient) -> None:
        r = client.post("/api/desktop/models/download", json={})
        assert r.status_code == 422
        assert {tuple(error["loc"]) for error in r.json()["detail"]} == {
            ("body", field) for field in ("name", "version", "url", "sha256")
        }

    def test_successful_download_returns_downloaded_asset(self, client: TestClient) -> None:
        with (
            patch("app.fastapi_routes.desktop_runtime.is_desktop_mode", return_value=True),
            patch("app.fastapi_routes.desktop_runtime.download_model") as dl,
        ):
            dl.return_value = "/tmp/model.bin"
            r = client.post(
                "/api/desktop/models/download",
                json={
                    "name": "test-model",
                    "version": "1.0.0",
                    "url": "https://example.com/m.bin",
                    "sha256": "abc123",
                    "size": 1024,
                },
            )
        assert r.status_code == 200, r.text
        assert r.json() == {"success": True, "path": "/tmp/model.bin"}
        dl.assert_called_once()
        asset = dl.call_args.args[0]
        assert (asset.name, asset.version, asset.url, asset.sha256, asset.size) == (
            "test-model",
            "1.0.0",
            "https://example.com/m.bin",
            "abc123",
            1024,
        )


class TestCrashReport:
    def test_json_report_is_saved_without_login(
        self, anon_client: TestClient, tmp_path: Path
    ) -> None:
        dirs = {"root": tmp_path}
        with (
            patch("app.fastapi_routes.desktop_runtime.is_desktop_mode", return_value=True),
            patch(
                "app.fastapi_routes.desktop_runtime.ensure_desktop_dirs",
                return_value=dirs,
            ),
        ):
            response = anon_client.post(
                "/api/desktop/crash-report",
                json={"type": "unhandledRejection", "error": "boom"},
            )

        assert response.status_code == 200
        saved = response.json()["file"]
        payload = json.loads((tmp_path / "crash-reports" / saved).read_text())
        assert payload["error"] == "boom"

    def test_report_rejects_non_desktop_runtime(self, anon_client: TestClient) -> None:
        with patch("app.fastapi_routes.desktop_runtime.is_desktop_mode", return_value=False):
            response = anon_client.post("/api/desktop/crash-report", json={"error": "boom"})
        assert response.status_code == 409

    def test_minidump_report_is_saved(self, anon_client: TestClient, tmp_path: Path) -> None:
        with (
            patch("app.fastapi_routes.desktop_runtime.is_desktop_mode", return_value=True),
            patch(
                "app.fastapi_routes.desktop_runtime.ensure_desktop_dirs",
                return_value={"root": tmp_path},
            ),
        ):
            response = anon_client.post(
                "/api/desktop/crash-report",
                files={"minidump": ("renderer.dmp", b"minidump", "application/octet-stream")},
            )

        assert response.status_code == 200
        saved = response.json()["files"]
        assert len(saved) == 1
        assert (tmp_path / "crash-reports" / saved[0]).read_bytes() == b"minidump"

    def test_report_rejects_unsupported_content_type(
        self, anon_client: TestClient, tmp_path: Path
    ) -> None:
        with (
            patch("app.fastapi_routes.desktop_runtime.is_desktop_mode", return_value=True),
            patch(
                "app.fastapi_routes.desktop_runtime.ensure_desktop_dirs",
                return_value={"root": tmp_path},
            ),
        ):
            response = anon_client.post(
                "/api/desktop/crash-report",
                content=b"boom",
                headers={"content-type": "text/plain"},
            )
        assert response.status_code == 415


class TestCrashReportClientDisconnect:
    def test_disconnect_returns_204_without_raising(self, tmp_path: Path) -> None:
        import asyncio
        from types import SimpleNamespace

        from starlette.requests import ClientDisconnect

        from app.fastapi_routes.desktop_runtime import receive_crash_report

        class _DisconnectingRequest:
            headers = {"content-type": "application/json"}
            client = SimpleNamespace(host="testclient")

            async def body(self):
                raise ClientDisconnect()

        with (
            patch("app.fastapi_routes.desktop_runtime.is_desktop_mode", return_value=True),
            patch(
                "app.fastapi_routes.desktop_runtime.ensure_desktop_dirs",
                return_value={"root": tmp_path},
            ),
        ):
            response = asyncio.run(receive_crash_report(_DisconnectingRequest()))

        assert response.status_code == 204


class TestDesktopDeploymentModes:
    def test_deployment_status_uses_ssot_catalog(
        self, client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("XCAGI_DATA_DIR", str(tmp_path))
        monkeypatch.setenv("XCAGI_DESKTOP_MODE", "1")
        monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'data' / 'xcagi.db'}")

        r = client.get("/api/desktop/deployment")

        assert r.status_code == 200
        data = r.json()
        assert data["success"] is True
        assert data["currentMode"] == "safe"
        assert {item["id"] for item in data["modes"]} >= {
            "absolute_safe",
            "safe",
            "performance",
        }
        assert data["effective"]["databaseMode"] == "local_sqlite"

    def test_mode_change_preserves_existing_postgres_profile(
        self, client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from app.desktop_runtime.database_profile import save_profile

        monkeypatch.setenv("XCAGI_DATA_DIR", str(tmp_path))
        monkeypatch.setenv("XCAGI_DESKTOP_MODE", "1")
        url = "postgresql+psycopg://u:private@db/company"
        path, _ = save_profile(
            tmp_path, {"mode": "remote", "remote": {"enabled": True, "database_url": url}}
        )
        original = path.read_bytes()
        response = client.put("/api/desktop/deployment", json={"mode": "absolute_safe"})
        assert response.status_code == 200
        assert path.read_bytes() == original
        assert response.json()["database"]["storageMode"] == "remote_postgresql"
        assert "private" not in response.text

    def test_performance_mode_keeps_local_database(
        self, client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("XCAGI_DATA_DIR", str(tmp_path))
        monkeypatch.setenv("XCAGI_DESKTOP_MODE", "1")

        r = client.put("/api/desktop/deployment", json={"mode": "performance"})

        assert r.status_code == 200
        assert r.json()["database"]["storageMode"] == "local_sqlite"
        assert r.json()["effective"]["performanceProfile"] == "performance"

    def test_performance_mode_writes_profiles_and_sync_plan(
        self, client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("XCAGI_DATA_DIR", str(tmp_path))
        monkeypatch.setenv("XCAGI_DESKTOP_MODE", "1")
        monkeypatch.delenv("DATABASE_URL", raising=False)
        monkeypatch.delenv("XCAGI_DESKTOP_DATABASE_URL", raising=False)
        pg_url = "postgresql+psycopg://user:secret@127.0.0.1:5432/xcagi"

        r = client.put(
            "/api/desktop/deployment",
            json={
                "mode": "safe",
                "databaseMode": "remote_postgresql",
                "postgresUrl": pg_url,
                "aiMode": "offline",
                "performanceProfile": "balanced",
            },
        )

        assert r.status_code == 200
        data = r.json()
        assert data["success"] is True
        assert data["mode"] == "safe"
        assert data["database"]["storageMode"] == "remote_postgresql"
        assert data["syncPlan"] is None
        assert data["effective"]["aiMode"] == "offline"
        assert data["effective"]["performanceProfile"] == "balanced"
        db_profile = json.loads((tmp_path / "config" / "database.json").read_text())
        deployment_profile = json.loads((tmp_path / "config" / "deployment.json").read_text())
        assert db_profile["mode"] == "remote"
        assert db_profile["remote"]["enabled"] is True
        assert db_profile["remote"]["database_url"] == pg_url
        assert deployment_profile["mode"] == "safe"

    def test_absolute_safe_mode_returns_to_local_sqlite(
        self, client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("XCAGI_DATA_DIR", str(tmp_path))
        monkeypatch.setenv("XCAGI_DESKTOP_MODE", "1")

        r = client.put("/api/desktop/deployment", json={"mode": "absolute_safe"})

        assert r.status_code == 200
        data = r.json()
        assert data["mode"] == "absolute_safe"
        assert data["database"]["storageMode"] == "local_sqlite"
        db_profile = json.loads((tmp_path / "config" / "database.json").read_text())
        assert db_profile["mode"] == "local"
        assert db_profile["remote"]["enabled"] is False


@pytest.mark.parametrize("target", ["local_sqlite", "remote_postgresql"])
def test_database_change_preserves_existing_remote_store(client, tmp_path, monkeypatch, target):
    from app.desktop_runtime.database_profile import save_profile
    from app.desktop_runtime.deployment_modes import save_deployment_profile

    monkeypatch.setenv("XCAGI_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("XCAGI_DESKTOP_MODE", "1")
    path, _ = save_profile(
        tmp_path,
        {
            "mode": "remote",
            "remote": {"enabled": True, "database_url": "postgresql://u:secret@old/company"},
        },
    )
    deployment, _ = save_deployment_profile(tmp_path, "safe")
    before = (path.read_bytes(), deployment.read_bytes())
    payload = {"mode": "absolute_safe", "databaseMode": target}
    if target == "remote_postgresql":
        payload["postgresUrl"] = "postgresql://u:newsecret@new/company"
    response = client.put("/api/desktop/deployment", json=payload)
    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "MIGRATION_REQUIRED"
    assert (path.read_bytes(), deployment.read_bytes()) == before
    assert "secret" not in response.text


def test_sqlite_migration_gate_keeps_data_and_all_profiles(client, tmp_path, monkeypatch):
    from app.desktop_runtime.database_profile import save_profile
    from app.desktop_runtime.deployment_modes import save_deployment_profile

    monkeypatch.setenv("XCAGI_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("XCAGI_DESKTOP_MODE", "1")
    path, _ = save_profile(tmp_path, {"mode": "local"})
    deployment, _ = save_deployment_profile(tmp_path, "safe")
    (tmp_path / "data").mkdir()
    database = tmp_path / "data" / "xcagi.db"
    database.write_bytes(b"existing enterprise data")
    before = (path.read_bytes(), deployment.read_bytes(), database.read_bytes())
    response = client.put(
        "/api/desktop/deployment",
        json={
            "mode": "performance",
            "databaseMode": "remote_postgresql",
            "postgresUrl": "postgresql://u:secret@db/company",
        },
    )
    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "MIGRATION_REQUIRED"
    assert (path.read_bytes(), deployment.read_bytes(), database.read_bytes()) == before


def test_axes_round_trip_does_not_reapply_legacy_preset(client, tmp_path, monkeypatch):
    monkeypatch.setenv("XCAGI_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("XCAGI_DESKTOP_MODE", "1")
    axes = {"networkScope": "lan", "aiMode": "online", "performanceProfile": "performance"}
    response = client.put("/api/desktop/deployment", json={"mode": "absolute_safe", **axes})
    assert response.status_code == 200
    assert client.get("/api/desktop/deployment").json()["effective"].items() >= axes.items()
    response = client.put("/api/desktop/deployment", json={"aiMode": "offline"})
    assert response.status_code == 200
    assert response.json()["effective"] == {
        **axes,
        "aiMode": "offline",
        "databaseMode": "local_sqlite",
    }


def test_legacy_mode_profile_is_read_without_rewrite(client, tmp_path, monkeypatch):
    monkeypatch.setenv("XCAGI_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("XCAGI_DESKTOP_MODE", "1")
    path = tmp_path / "config" / "deployment.json"
    path.parent.mkdir()
    path.write_bytes(b'{"version": 1, "mode": "absolute_safe"}')
    original = path.read_bytes()
    result = client.get("/api/desktop/deployment")
    assert result.status_code == 200
    assert result.json()["effective"]["aiMode"] == "offline"
    assert path.read_bytes() == original


def test_external_sqlite_file_also_requires_reconciled_migration(client, tmp_path, monkeypatch):
    root = tmp_path / "desktop"
    existing = tmp_path / "elsewhere.db"
    existing.write_bytes(b"existing external enterprise data")
    monkeypatch.setenv("XCAGI_DATA_DIR", str(root))
    monkeypatch.setenv("XCAGI_DESKTOP_MODE", "1")
    monkeypatch.setenv("XCAGI_DESKTOP_DATABASE_URL", f"sqlite:///{existing}")
    result = client.put(
        "/api/desktop/deployment",
        json={
            "databaseMode": "remote_postgresql",
            "postgresUrl": "postgresql://user:secret@db/company",
        },
    )
    assert result.status_code == 409
    assert result.json()["detail"]["code"] == "MIGRATION_REQUIRED"
    assert existing.read_bytes() == b"existing external enterprise data"

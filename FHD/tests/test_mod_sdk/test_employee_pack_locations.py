from __future__ import annotations

"""Tests for app.mod_sdk.employee_pack_locations (桌面/管理端员工包搜索根)."""

from pathlib import Path
from unittest.mock import patch

from app.mod_sdk import employee_pack_locations as loc


def _make_mods_tree(tmp_path: Path) -> Path:
    primary = tmp_path / "mods"
    (primary / "_employees").mkdir(parents=True)
    admin = tmp_path / "mods_admin"
    (admin / "_employees" / "daily-orchestrator").mkdir(parents=True)
    return primary


class TestAdminModsRoot:
    def test_env_override_directory(self, tmp_path, monkeypatch):
        admin = tmp_path / "custom_admin"
        admin.mkdir()
        monkeypatch.setenv("XCAGI_ADMIN_MODS_ROOT", str(admin))
        assert loc.admin_mods_root() == admin

    def test_env_override_missing_dir_returns_none(self, tmp_path, monkeypatch):
        monkeypatch.setenv("XCAGI_ADMIN_MODS_ROOT", str(tmp_path / "nope"))
        assert loc.admin_mods_root() is None

    def test_sibling_of_primary_root(self, tmp_path, monkeypatch):
        monkeypatch.delenv("XCAGI_ADMIN_MODS_ROOT", raising=False)
        monkeypatch.delenv("XCAGI_ADMIN_MODS_DIR", raising=False)
        primary = _make_mods_tree(tmp_path)
        assert loc.admin_mods_root(primary) == tmp_path / "mods_admin"


class TestAdminEmployeePackRoot:
    def test_enterprise_plane_hides_admin_packs(self, tmp_path, monkeypatch):
        monkeypatch.delenv("XCAGI_ADMIN_MODS_ROOT", raising=False)
        monkeypatch.delenv("XCAGI_ADMIN_MODS_DIR", raising=False)
        primary = _make_mods_tree(tmp_path)
        with patch(
            "app.mod_sdk.product_plane.is_enterprise_client_plane", return_value=True
        ):
            assert loc.admin_employee_pack_root(primary) is None

    def test_non_enterprise_plane_sees_admin_packs(self, tmp_path, monkeypatch):
        monkeypatch.delenv("XCAGI_ADMIN_MODS_ROOT", raising=False)
        monkeypatch.delenv("XCAGI_ADMIN_MODS_DIR", raising=False)
        primary = _make_mods_tree(tmp_path)
        with patch(
            "app.mod_sdk.product_plane.is_enterprise_client_plane", return_value=False
        ):
            root = loc.admin_employee_pack_root(primary)
        assert root == tmp_path / "mods_admin" / "_employees"
        assert root.is_dir()

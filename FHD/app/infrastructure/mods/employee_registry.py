"""全局 AI 员工包（employee_pack）安装目录：mods/_employees/<pack_id>/。"""

from __future__ import annotations

import json
import logging
import os
import shutil
import tempfile
import zipfile
from datetime import UTC, datetime
from typing import Any

from app.utils.operational_errors import RECOVERABLE_ERRORS

from .artifact_constants import ARTIFACT_EMPLOYEE_PACK, normalize_artifact
from .artifact_package import validate_employee_pack_manifest
from .management.paths import is_package_directory_name, trusted_child_path
from .package import (
    ModPackage,
    ModPackageError,
    ModSignatureError,
    compute_directory_hash,
)

logger = logging.getLogger(__name__)

_EMP_DIR = "_employees"


def employees_root(mods_root: str) -> str:
    return os.path.join(mods_root, _EMP_DIR)


class EmployeeRegistry:
    def __init__(self, mods_root: str):
        self.mods_root = os.path.abspath(mods_root)

    def _root(self) -> str:
        return employees_root(self.mods_root)

    def _pack_roots(self) -> list[str]:
        """本机安装根 + 管理端专用员工根（仅非企业平面可见）。"""
        roots = [self._root()]
        try:
            from app.mod_sdk.employee_pack_locations import admin_employee_pack_root

            admin_root = admin_employee_pack_root(self.mods_root)
            if admin_root is not None:
                resolved = str(admin_root)
                if os.path.abspath(resolved) not in {os.path.abspath(r) for r in roots}:
                    roots.append(resolved)
        except RECOVERABLE_ERRORS:
            logger.debug("admin employee root unavailable", exc_info=True)
        return roots

    def _find_pack_dir(self, pack_id: str) -> str | None:
        for root in self._pack_roots():
            candidate = os.path.join(root, pack_id)
            if os.path.isfile(os.path.join(candidate, "manifest.json")):
                return candidate
        return None

    def list_packs(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        seen: set[str] = set()
        for root in self._pack_roots():
            if not os.path.isdir(root):
                continue
            for name in sorted(os.listdir(root)):
                p = os.path.join(root, name)
                if not os.path.isdir(p):
                    continue
                mf = os.path.join(p, "manifest.json")
                if not os.path.isfile(mf):
                    continue
                try:
                    with open(mf, encoding="utf-8") as f:
                        data = json.load(f)
                except (OSError, json.JSONDecodeError):
                    continue
                if normalize_artifact(data) != ARTIFACT_EMPLOYEE_PACK:
                    continue
                from app.mod_sdk.product_plane import employee_pack_allowed_in_runtime

                pack_id = str(data.get("id") or name).strip() or name
                if pack_id in seen:
                    continue
                if not employee_pack_allowed_in_runtime(pack_id, data):
                    continue
                seen.add(pack_id)
                emp = data.get("employee") if isinstance(data.get("employee"), dict) else {}
                out.append(
                    {
                        "pack_id": pack_id,
                        "id": pack_id,
                        "name": data.get("name", ""),
                        "version": data.get("version", ""),
                        "author": data.get("author", ""),
                        "description": data.get("description", ""),
                        "employee": emp,
                        "xcagi_host_profile": data.get("xcagi_host_profile"),
                    }
                )
        return out

    def list_for_mods_api(self) -> list[dict[str, Any]]:
        """与 ModManager._metadata_to_api_dict 形状兼容，供 /api/mods/ 合并。

        employee_pack（办公 CSV/PPT、宿主基础预装等）**不得**合成 workflow_employees，
        否则会出现在副窗/员工空间，与「Mod 是 Mod、工作流员工是员工」混淆。
        """
        rows: list[dict[str, Any]] = []
        for p in self.list_packs():
            pack_id = str(p.get("id") or p.get("pack_id") or "")
            wf: list[dict[str, Any]] = []
            pack_dir = self._find_pack_dir(pack_id)
            mf = os.path.join(pack_dir, "manifest.json") if pack_dir else ""
            if mf and os.path.isfile(mf):
                try:
                    with open(mf, encoding="utf-8") as f:
                        raw = json.load(f)
                    if isinstance(raw, dict):
                        cfg = raw.get("config") if isinstance(raw.get("config"), dict) else {}
                        if not isinstance(cfg, dict):
                            cfg = {}
                        if cfg.get("host_foundation_pack"):
                            wf = []
                        else:
                            raw_wf = raw.get("workflow_employees")
                            if isinstance(raw_wf, list):
                                wf = [x for x in raw_wf if isinstance(x, dict) and x.get("id")]
                            if not wf:
                                # 市场「AI 员工」包通常只声明单个 employee；补一条工位行，
                                # 否则装完在员工工作台/副窗里永远看不到（办公包由前端规则过滤）。
                                raw_employee = raw.get("employee")
                                emp = raw_employee if isinstance(raw_employee, dict) else {}
                                eid = str(emp.get("id") or "").strip()
                                if eid:
                                    wf = [
                                        {
                                            "id": eid,
                                            "label": str(
                                                emp.get("label") or raw.get("name") or eid
                                            ),
                                        }
                                    ]
                except (OSError, json.JSONDecodeError):
                    wf = []
            rows.append(
                {
                    "id": pack_id,
                    "name": str(p.get("name") or ""),
                    "version": str(p.get("version") or ""),
                    "author": str(p.get("author") or ""),
                    "description": str(p.get("description") or ""),
                    "primary": False,
                    "type": "employee_pack",
                    "menu": [],
                    "workflow_employees": wf,
                    "comms_exports": [],
                }
            )
        return rows

    def install_from_package(
        self,
        package_path: str,
        verify_signature: bool = True,
    ) -> tuple[bool, str]:
        if not os.path.isfile(package_path):
            return False, "文件不存在"
        try:
            with tempfile.TemporaryDirectory() as temp_dir:
                extract_path, manifest = ModPackage.extract_package(
                    package_path, temp_dir, verify_signature=verify_signature
                )
                signature_verified = False
                if verify_signature:
                    with zipfile.ZipFile(package_path, "r") as package_zip:
                        if "META-INF/signature.json" in package_zip.namelist():
                            signature_verified = ModPackage._verify_package_signature(
                                temp_dir, package_zip
                            )
                if normalize_artifact(manifest) != ARTIFACT_EMPLOYEE_PACK:
                    return False, "非 employee_pack 包"
                ve = validate_employee_pack_manifest(manifest)
                if ve:
                    return False, "; ".join(ve)
                scope = str(manifest.get("scope") or "global").strip().lower()
                if scope != "global":
                    return False, "当前仅支持 scope=global 的员工包安装"
                identity = manifest.get("id") or ""
                if not isinstance(identity, str):
                    return False, "非法 pack id"
                pack_id = identity.strip()
                if not pack_id:
                    return False, "缺少 id"
                if not is_package_directory_name(pack_id):
                    return False, "非法 pack id"
                if os.path.islink(self._root()):
                    return False, "员工包目录不能是符号链接"
                os.makedirs(self._root(), exist_ok=True)
                root = trusted_child_path(self.mods_root, _EMP_DIR, directory=True)
                if root is None:
                    return False, "员工包目录无效"
                dest = os.path.join(root, pack_id)
                if os.path.lexists(dest):
                    if trusted_child_path(root, pack_id, directory=True) is None:
                        return False, "员工包目标不是本地目录"
                    shutil.rmtree(dest)
                shutil.copytree(extract_path, dest)
                receipt = {
                    "schema_version": 1,
                    "pack_id": pack_id,
                    "version": str(manifest.get("version") or ""),
                    "signature_verified": bool(signature_verified),
                    "content_sha256": compute_directory_hash(dest),
                    "installed_at": datetime.now(UTC).isoformat(),
                }
                with open(
                    os.path.join(dest, ".xcagi-install-receipt.json"),
                    "w",
                    encoding="utf-8",
                ) as receipt_file:
                    json.dump(receipt, receipt_file, ensure_ascii=False, sort_keys=True)
                logger.info("Installed employee_pack")
                cfg = manifest.get("config") if isinstance(manifest.get("config"), dict) else {}
                if not isinstance(cfg, dict):
                    cfg = {}
                if cfg.get("host_foundation_pack"):
                    from app.mod_sdk.host_foundation import materialize_host_foundation_bridges

                    edition = str(cfg.get("edition") or "generic").strip().lower()
                    if edition not in ("minimal", "generic", "full"):
                        edition = "generic"
                    result = materialize_host_foundation_bridges(edition)
                    if not result.get("ready"):
                        missing = result.get("missing_mod_ids") or []
                        return (
                            False,
                            f"员工包已安装，但宿主 bridge 未齐：{', '.join(missing[:8])}",
                        )
                    return (
                        True,
                        f"宿主基础能力员工包已安装，bridge {result.get('installed_count')}/{result.get('expected_count')} 就绪",
                    )
                try:
                    from app.mod_sdk.employee_runtime import refresh_employee_pack_runtime

                    refresh_employee_pack_runtime(pack_id)
                except RECOVERABLE_ERRORS:
                    logger.warning(
                        "employee pack installed but runtime refresh failed: %s",
                        pack_id,
                        exc_info=True,
                    )
                return True, f"员工包 {pack_id} 安装成功"
        except ModSignatureError as e:
            return False, f"签名验证失败：{e}"
        except ModPackageError as e:
            return False, str(e)
        except RECOVERABLE_ERRORS as e:
            logger.exception("employee pack install failed")
            return False, str(e)

    def uninstall_pack(self, pack_id: str, remove_files: bool = True) -> tuple[bool, str]:
        pack_id = (pack_id or "").strip()
        if not is_package_directory_name(pack_id):
            return False, "非法 pack id"
        root = trusted_child_path(self.mods_root, _EMP_DIR, directory=True)
        dest = trusted_child_path(root, pack_id, directory=True) if root else None
        if dest is None:
            return False, f"员工包未安装：{pack_id}"
        if remove_files:
            shutil.rmtree(dest, ignore_errors=True)
        try:
            from app.mod_sdk.employee_runtime import refresh_employee_pack_runtime

            refresh_employee_pack_runtime()
        except RECOVERABLE_ERRORS:
            logger.warning("employee pack uninstalled but runtime refresh failed", exc_info=True)
        return True, f"员工包 {pack_id} 已卸载"


_registry: dict[str, EmployeeRegistry] = {}


def get_employee_registry(mods_root: str | None = None) -> EmployeeRegistry:
    from .mod_manager import _default_mods_root

    root = mods_root or _default_mods_root()
    key = os.path.abspath(root)
    r = _registry.get(key)
    if r is None:
        r = EmployeeRegistry(key)
        _registry[key] = r
    return r

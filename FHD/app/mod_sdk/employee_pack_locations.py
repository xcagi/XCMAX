"""员工包搜索根：桌面执行平面 vs 管理端专用 mods 根。

企业客户桌面只应看见随安装包交付的 Office 执行员工包；管理端/平台编制员工
（``duty_roster`` 的 areas/departments）放在独立的 ``mods_admin/_employees``
根下，仅非企业平面（管理端 web host）可见，避免其被预装进桌面端。

管理端根默认取“主 mods 根的兄弟目录 ``mods_admin``”，因此临时 mods 根
（如测试目录）不会误扫到仓库内的管理端员工包；可用
``XCAGI_ADMIN_MODS_ROOT`` / ``XCAGI_ADMIN_MODS_DIR`` 覆盖。
"""

from __future__ import annotations

import os
from pathlib import Path

from app.utils.operational_errors import RECOVERABLE_ERRORS

_EMP_DIR = "_employees"
_ADMIN_MODS_DIR_NAME = "mods_admin"


def _repo_root() -> Path:
    # app/mod_sdk/<this>.py -> parents[2] 即 FHD 根目录
    return Path(__file__).resolve().parents[2]


def admin_mods_root(primary_mods_root: str | Path | None = None) -> Path | None:
    """管理端专用 mods 根（环境变量优先，其次主 mods 根的兄弟 ``mods_admin``）。"""
    raw = (
        os.environ.get("XCAGI_ADMIN_MODS_ROOT")
        or os.environ.get("XCAGI_ADMIN_MODS_DIR")
        or ""
    ).strip()
    if raw:
        path = Path(raw).expanduser()
        return path if path.is_dir() else None
    if primary_mods_root:
        candidate = Path(primary_mods_root).expanduser().parent / _ADMIN_MODS_DIR_NAME
    else:
        candidate = _repo_root() / _ADMIN_MODS_DIR_NAME
    return candidate if candidate.is_dir() else None


def admin_employee_pack_root(primary_mods_root: str | Path | None = None) -> Path | None:
    """管理端员工包根目录；企业客户平面下恒为 ``None``。"""
    try:
        from app.mod_sdk.product_plane import is_enterprise_client_plane

        if is_enterprise_client_plane():
            return None
    except RECOVERABLE_ERRORS:
        # 平面判定依赖不可用时按企业平面保守处理，避免泄漏管理端员工包。
        return None
    root = admin_mods_root(primary_mods_root)
    if root is None:
        return None
    employees = root / _EMP_DIR
    return employees if employees.is_dir() else None


__all__ = ["admin_mods_root", "admin_employee_pack_root"]

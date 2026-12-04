"""从会话解析当前租户 ID（RBAC / IM 隔离）。"""

from __future__ import annotations

from typing import Any

from fastapi import Request

from app.infrastructure.auth.dependencies import session_id_from_request
from app.utils.operational_errors import RECOVERABLE_ERRORS


def resolve_tenant_id(request: Request) -> int | None:
    """从 Cookie session → user.tenant_id；admin 平台账号可为空。"""
    sid = session_id_from_request(request)
    if not sid:
        return None
    try:
        from app.application.facades.session_facade import get_session_service

        user = get_session_service().validate_session(sid)
        if user is None:
            return None
        tid = getattr(user, "tenant_id", None)
        return int(tid) if tid is not None else None
    except RECOVERABLE_ERRORS:
        return None


def tenant_id_for_user(user: Any) -> int | None:
    tid = getattr(user, "tenant_id", None)
    return int(tid) if tid is not None else None


def is_platform_admin(user: Any) -> bool:
    """识别可以查看平台级数据的无租户管理账号。"""
    return (
        str(getattr(user, "tier", "") or "").strip().lower() == "admin"
        and str(getattr(user, "role", "") or "").strip().lower() == "admin"
        and getattr(user, "tenant_id", None) is None
    )

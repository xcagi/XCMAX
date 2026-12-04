"""Shared offline boundary for compatibility chat entry points."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from fastapi import Request

from .admission import AdmissionResult, ChatAdmission
from .protocols import ChatTurn, Payload


def resolve_chat_mode(mode: str | None, context: dict[str, Any] | None = None) -> str:
    """Bind the request once to the same authenticated preference used by Settings."""
    from app.infrastructure.llm.client import normalize_mode, requested_mode, resolve_mode

    explicit = normalize_mode(mode) or requested_mode()
    if explicit is not None:
        return explicit
    if context is not None and context.get("_actor_authorization") is not None:
        from app.application.tenant_workspace_prefs import (
            get_owner_preferences,
            workspace_owner_id_from_user,
        )
        from app.infrastructure.auth.agent_mod_scope import _bound_actor

        owner = workspace_owner_id_from_user(_bound_actor(context))
        if owner:
            preferences = get_owner_preferences(owner)
            saved = preferences.get("aiMode") or preferences.get("aiModel")
            if saved:
                # Settings owns legacy-key persistence; chat reads never overwrite
                # a newer choice saved concurrently. Failed reads must not go online.
                return normalize_mode(saved) or "online"
    return resolve_mode()


def is_offline(mode: str | None) -> bool:
    return resolve_chat_mode(mode) == "offline"


def offline_turn(
    request: Request,
    turn: ChatTurn,
    admission: ChatAdmission,
    business: Callable[..., Payload | None],
    *,
    admitted: AdmissionResult | None = None,
) -> Payload:
    """Allow only explicitly classified local reads; never fall back to a legacy writer."""
    admitted = admitted if admitted is not None else admission.check(request, turn)
    if admitted.payload is not None:
        return admitted.payload

    from app.domain.app_pure.chat_business_safety import classify_business_chat_intent

    intent = classify_business_chat_intent(turn.message)
    if intent is None:
        return offline_unavailable_payload()
    if intent.operation not in {"personnel_read", "attendance_read"}:
        message = "离线聊天不再直接执行业务写入、导出或打印。请切换在线模式，或使用对应业务模块。"
        return {
            "success": False,
            "response": message,
            "message": message,
            "execution_state": "not_started",
            "error_code": "runtime_offline_mutation_blocked",
            "data": {
                "action": "offline_response",
                "mode": "offline",
                "model_called": False,
                "operation": intent.operation,
                "error_code": "runtime_offline_mutation_blocked",
            },
        }
    result = business(
        turn.message,
        runtime_context=turn.context,
        user_id=turn.body.user_id,
        request=request,
    )
    if result is not None:
        return result
    return offline_unavailable_payload()


def offline_unavailable_payload() -> Payload:
    return {
        "success": False,
        "response": "当前为离线模式。可使用已授权的本地只读查询；其他聊天任务需要切换到在线模式。",
        "data": {
            "action": "offline_response",
            "mode": "offline",
            "model_called": False,
        },
    }

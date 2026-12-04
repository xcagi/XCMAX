"""Classify employee conversation inputs before canonical runtime admission."""

from __future__ import annotations

from typing import Any


def is_interactive_chat_payload(payload: dict[str, Any]) -> bool:
    mode = str(payload.get("invoke_mode") or payload.get("mode") or "").strip().lower()
    source = str(payload.get("source") or payload.get("client_surface") or "").strip().lower()
    return mode in {"interactive_chat", "chat", "dialog"} and source in {
        "admin_im",
        "mobile_im",
        "employee_im",
        "admin_console",
        "mobile_app",
    }


def is_collaboration_context_payload(payload: dict[str, Any]) -> bool:
    mode = str(payload.get("invoke_mode") or payload.get("mode") or "").strip().lower()
    source = str(payload.get("source") or payload.get("client_surface") or "").strip().lower()
    return mode in {"collaboration_context", "upstream_context"} or source in {
        "employee_collaboration",
        "collaboration",
    }

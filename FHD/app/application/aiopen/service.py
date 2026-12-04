"""AIOPEN transport composition root over the shared capability execution chain."""

from __future__ import annotations

import os
import secrets
import time
import urllib.request
from contextlib import AbstractContextManager
from pathlib import Path
from typing import Any

from starlette.types import ASGIApp

from app.domain.aiopen.principal import ScreenPrincipal
from app.infrastructure.aiopen.cursor_hub import aiopen_cursor_hub
from app.infrastructure.mods.manifest import host_xcagi_version

from .capability_probe import CapabilityProbe
from .catalog import CatalogGuide
from .definitions import (
    _UI_ACTION_TIMEOUTS as _UI_ACTION_TIMEOUTS,
)
from .definitions import (
    _UI_ACTIONS as _UI_ACTIONS,
)
from .definitions import (
    AIOPEN_PRODUCT_NAME as AIOPEN_PRODUCT_NAME,
)
from .definitions import (
    AIOPEN_PRODUCT_TAGLINE as AIOPEN_PRODUCT_TAGLINE,
)
from .definitions import (
    CAPABILITY_ROUTE_PREFIXES as CAPABILITY_ROUTE_PREFIXES,
)
from .definitions import (
    MCP_DEFAULT_PROTOCOL_VERSION as MCP_DEFAULT_PROTOCOL_VERSION,
)
from .definitions import (
    MCP_PROTOCOL_VERSIONS as MCP_PROTOCOL_VERSIONS,
)
from .definitions import (
    MCP_SERVER_NAME as MCP_SERVER_NAME,
)
from .definitions import (
    TOOL_DEFINITIONS as TOOL_DEFINITIONS,
)
from .dispatch import ToolDispatcher
from .generated_tools import operation_call as _operation_call_impl
from .generated_tools import required_scope as _required_scope
from .installation import (
    InstallationComposer,
)
from .installation import (
    build_cursor_deeplink as build_cursor_deeplink,
)
from .installation import (
    build_mcp_remote_config as build_mcp_remote_config,
)
from .installation import (
    build_mcp_url_config as build_mcp_url_config,
)
from .knowledge import knowledge_search as _knowledge_search
from .knowledge import operation_describe as _operation_describe
from .openclaw import OpenClawProxy
from .protocols import InstallationBuilders, UpstreamResponse
from .result_text import format_tool_result_text as format_tool_result_text
from .route_policy import RoutePolicy
from .route_policy import normalize_api_path as normalize_api_path
from .runtime import ApiKeyRegistry, RuntimeState
from .usage import UsageLedger

AIOPEN_STATE: dict[str, Any] = {
    "wechat_open": True,
    "openclaw_base": "http://localhost:28789",
    "whitelist": dict.fromkeys(CAPABILITY_ROUTE_PREFIXES, True),
    "remote_control_enabled": True,
    "runtime_keys": {},
}
_UI_TOOL_TIMEOUT_SECONDS = 10.0


def _env_api_key() -> str:
    return (os.environ.get("AIOPEN_API_KEY") or "").strip()


def _repo_stdio_bridge_path() -> str:
    return str(Path(__file__).resolve().parents[3] / "scripts" / "dev" / "aiopen_mcp_stdio.py")


def _aiopen_storage_path(name: str) -> Path | None:
    """AaaS 控制面数据目录（Key 与调用计量）；不可写时回退纯内存。"""
    import sys

    if "pytest" in sys.modules:
        return None
    try:
        from app.utils.path_io.path_utils import get_app_data_dir

        base = Path(get_app_data_dir()) / "aiopen"
        base.mkdir(parents=True, exist_ok=True)
        return base / name
    except (OSError, ImportError):
        return None


def _upstream_open(
    request: urllib.request.Request, *, timeout: float
) -> AbstractContextManager[UpstreamResponse]:
    response: AbstractContextManager[UpstreamResponse] = urllib.request.urlopen(
        request, timeout=timeout
    )
    return response


_state = RuntimeState(AIOPEN_STATE)
_keys = ApiKeyRegistry(
    _state,
    lambda: _env_api_key(),
    lambda count: secrets.token_urlsafe(count),
    lambda: time.time(),
    storage=lambda: _aiopen_storage_path("keys.json"),
)
_usage = UsageLedger(lambda: _aiopen_storage_path("usage.jsonl"), lambda: time.time())
_policy = RoutePolicy(
    _state, lambda: CAPABILITY_ROUTE_PREFIXES, lambda path: normalize_api_path(path)
)
_installation = InstallationComposer(
    MCP_SERVER_NAME,
    lambda: _repo_stdio_bridge_path(),
    InstallationBuilders(
        url=lambda base, key: build_mcp_url_config(base, key),
        stdio=lambda base, key: build_mcp_stdio_config(base, key),
        remote=lambda base, key: build_mcp_remote_config(base, key),
        deeplink=lambda name, config: build_cursor_deeplink(name, config),
    ),
)
_catalog = CatalogGuide(
    _state,
    lambda: TOOL_DEFINITIONS,
    lambda base: build_mcp_install_bundle(base),
    lambda: aiopen_cursor_hub,
    lambda: host_xcagi_version(),
)
_probe = CapabilityProbe(
    _state,
    lambda: _tool_api_catalog(),
    lambda app, args: _operation_call_impl(app, args),
    lambda: aiopen_cursor_hub,
)
_dispatcher = ToolDispatcher(
    _state,
    lambda: _tool_api_catalog(),
    {
        "knowledge_search": lambda app, args: _knowledge_search(app, args),
        "operation_describe": lambda app, args: _operation_describe(app, args),
        "operation_call": lambda app, args: _operation_call_impl(app, args),
        "chat": lambda app, args: _tool_chat(app, args),
        "capability_loop": lambda app, args: _tool_capability_loop(app, args),
    },
    lambda: aiopen_cursor_hub,
    lambda: _UI_ACTIONS,
    lambda: _UI_TOOL_TIMEOUT_SECONDS,
    lambda: _UI_ACTION_TIMEOUTS,
)
_openclaw = OpenClawProxy(
    lambda: _state.openclaw_base,
    lambda request, *, timeout: _upstream_open(request, timeout=timeout),
)


def _default_capability_whitelist() -> dict[str, bool]:
    return _policy.defaults()


def verify_api_key(provided: str | None) -> bool:
    return _keys.verify(provided)


def generate_api_key(
    label: str = "",
    *,
    principal: ScreenPrincipal | None = None,
    scopes: list[str] | None = None,
    expires_at: float | None = None,
    rate_limit_per_min: int | None = None,
    daily_quota: int | None = None,
    execution_context: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return _keys.generate(
        label,
        principal=principal,
        scopes=scopes,
        expires_at=expires_at,
        rate_limit_per_min=rate_limit_per_min,
        daily_quota=daily_quota,
        execution_context=execution_context,
    )


def authorize_api_key(provided: str | None, tool: str = "") -> dict[str, Any]:
    return _keys.authorize(provided, tool)


def issue_client_key(principal: ScreenPrincipal, *, keep_existing: bool = False) -> dict[str, Any]:
    return _keys.generate(
        "客户端开放智控",
        principal=principal,
        scopes=["ui_sessions", *_UI_ACTIONS],
        expires_at=time.time() + 86400,
        client_key=True,
        keep_existing=keep_existing,
    )


def has_active_client_key(principal: ScreenPrincipal) -> bool:
    return _keys.has_active_client_key(principal)


def revoke_client_key(principal: ScreenPrincipal) -> bool:
    return _keys.revoke_client_key(principal)


def required_operation_scope(app: ASGIApp, tool: str, args: dict[str, Any]) -> str:
    """写操作的 scope 由目标 operation 决定，供路由层做 Key 鉴权。"""
    return _required_scope(app, tool, args)


def record_api_key_use(
    provided: str | None,
    tool: str = "",
    *,
    channel: str,
    ok: bool,
    duration_ms: float,
) -> dict[str, Any]:
    info = _keys.record_use(provided, tool, ok=ok)
    return _usage.record(
        key_preview=str(info.get("key_preview") or ""),
        label=str(info.get("label") or ""),
        tool=tool,
        channel=channel,
        ok=ok,
        duration_ms=duration_ms,
    )


def api_key_usage_summary(days: int = 7) -> dict[str, Any]:
    return _usage.summary(days)


def api_key_usage_recent(limit: int = 100) -> list[dict[str, Any]]:
    return _usage.recent(limit)


def resolve_api_key_principal(provided: str | None) -> ScreenPrincipal | None:
    return _keys.resolve_principal(provided)


def resolve_api_key_execution_context(provided: str | None) -> dict[str, Any] | None:
    return _keys.resolve_execution_context(provided)


def api_key_execution_context_current(context: dict[str, Any]) -> bool:
    return _keys.execution_context_current(context)


def api_key_execution_publication_scope(context: dict[str, Any]) -> AbstractContextManager[bool]:
    return _keys.execution_publication_scope(context)


def api_key_permits_execution(context: dict[str, Any], tool_id: str, action: str) -> bool:
    return _keys.permits_execution(context, tool_id, action)


def revoke_api_key(key: str | None) -> bool:
    return _keys.revoke(key)


def list_api_keys() -> list[dict[str, Any]]:
    return _keys.list_keys()


def build_mcp_stdio_config(base_url: str, api_key: str = "") -> dict[str, Any]:
    return _installation.stdio(base_url, api_key)


def build_mcp_install_bundle(base_url: str, api_key: str = "") -> dict[str, Any]:
    return _installation.bundle(base_url, api_key)


def aiopen_manifest() -> dict[str, Any]:
    return _catalog.manifest()


def build_aiopen_guide(base_url: str) -> dict[str, Any]:
    return _catalog.guide(base_url)


def is_path_whitelisted(path: str, whitelist: dict[str, bool] | None = None) -> bool:
    return _policy.allows(path, whitelist)


def seed_capability_whitelist(*, enable: bool = True, merge: bool = True) -> dict[str, Any]:
    return _policy.seed(enable=enable, merge=merge)


def _tool_api_catalog() -> dict[str, Any]:
    from app.application.capability_catalog import discover_capabilities
    from app.infrastructure.aiopen.principal_context import current_execution_context

    return discover_capabilities(current_execution_context(), include_execution_facts=False)


def _tool_chat(app: ASGIApp, args: dict[str, Any]) -> dict[str, Any]:
    from .generated_tools import execute_message

    return execute_message(args)


def _pick_probe_path(routes: list[dict[str, Any]], preferred: str = "") -> str | None:
    return _policy.pick_probe(routes, preferred, is_path_whitelisted)


def _tool_capability_loop(app: ASGIApp, args: dict[str, Any]) -> dict[str, Any]:
    return _probe.run(app, args)


async def invoke_tool(name: str, args: dict[str, Any] | None, app: ASGIApp) -> dict[str, Any]:
    return await _dispatcher.invoke(name, args, app)


def dispatch_openclaw_chat(
    params: dict[str, Any], runtime_context: dict[str, Any]
) -> dict[str, Any]:
    """Private adapter called after the shared capability permission/approval gates."""
    return _openclaw.chat(
        str(params.get("message") or ""),
        request_id=str(runtime_context.get("idempotency_key") or ""),
        gateway_url=str(params.get("gateway_url") or ""),
    )

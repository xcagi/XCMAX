"""
Mod 员工脚本用的窄 LLM 入口（经 ``app.mod_sdk`` 暴露）。

由 MODstore 生成的 ``mods/<id>/backend/blueprints.py`` 内 ``_call_llm`` 优先调用本模块，
避免 Mod 代码直接依赖 ``app.services.*`` 或 ``modstore_server``。

支持 OpenAI 兼容 Chat Completions：
- 宿主通道通过 ``chat_completion_openai_format`` 调用统一 LLM Provider。
- 可选：设置 ``XCAGI_LLM_PROVIDER`` + ``{PROVIDER}_API_KEY`` + ``{PROVIDER}_BASE_URL``（或内置默认 URL）
  时，对该 URL 直接发起 ``httpx`` 请求（真正切换供应商，而非仅改文案）。
"""

from __future__ import annotations

import logging
import os
from typing import Any

from app.utils.operational_errors import RECOVERABLE_ERRORS

logger = logging.getLogger(__name__)

_DEFAULT_CHAT_URLS: dict[str, str] = {
    "deepseek": "https://api.deepseek.com/v1/chat/completions",
    "openai": "https://api.openai.com/v1/chat/completions",
    "xcauto": "https://xiu-ci.com/v1/chat/completions",
    "xiuci": "https://xiu-ci.com/v1/chat/completions",
}


def _chat_url_from_base_url(base_url: str) -> str:
    base = str(base_url or "").strip().rstrip("/")
    if not base:
        return ""
    if base.endswith("/chat/completions"):
        return base
    if any(base.endswith(f"/v{i}") for i in range(1, 6)):
        return f"{base}/chat/completions"
    return f"{base}/v1/chat/completions"


def _resolve_provider_override() -> dict[str, Any]:
    """若配置了 provider + key（及可选 base_url），则走直连 OpenAI 兼容 API。"""
    provider = os.environ.get("XCAGI_LLM_PROVIDER", "").strip().lower()
    api_key = ""
    base_url: str | None = None
    model: str | None = None

    if provider:
        env_key = f"{provider.upper()}_API_KEY"
        api_key = os.environ.get(env_key, "").strip()
        env_base = f"{provider.upper()}_BASE_URL"
        bu = os.environ.get(env_base, "").strip()
        if bu:
            base_url = bu.rstrip("/")
        model = os.environ.get(f"{provider.upper()}_MODEL", "").strip() or None
    else:
        try:
            from app.infrastructure.llm.providers.credentials import (
                resolve_default_chat_model,
                resolve_default_openai_provider,
                resolve_openai_env_credentials,
            )

            api_key, base_url = resolve_openai_env_credentials()
            provider = resolve_default_openai_provider()
            model = resolve_default_chat_model()
        except RECOVERABLE_ERRORS:
            logger.debug(
                "mod_employee_complete: unified LLM credentials unavailable", exc_info=True
            )

    if not api_key or not provider:
        return {"use_direct": False}

    if not base_url:
        base_url = _DEFAULT_CHAT_URLS.get(provider)
    if not base_url:
        return {
            "use_direct": False,
            "error": f"未设置 {provider.upper()}_BASE_URL，且无内置默认 chat/completions URL",
        }

    chat_url = _chat_url_from_base_url(base_url)

    if not model:
        model = os.environ.get("XCAGI_EMPLOYEE_LLM_MODEL", "").strip() or (
            "xcauto-account"
            if provider in {"xcauto", "xiuci"}
            else "gpt-4o-mini"
            if provider == "openai"
            else "deepseek-chat"
        )

    return {
        "use_direct": True,
        "api_key": api_key,
        "chat_url": chat_url,
        "model": model,
        "provider": provider,
    }


# 仅在原请求被确认尚未发出时，才按优先级尝试其他已配置 provider。
_FALLBACK_PROVIDERS: tuple[str, ...] = (
    "mimo",
    "openai",
    "deepseek",
    "qwen",
    "moonshot",
    "xcauto",
    "xiuci",
)


def _resolve_fallback_overrides(exclude_provider: str = "") -> list[dict[str, Any]]:
    """收集已配置的候选；只有未派发的请求才允许使用下一项。"""
    exclude = (exclude_provider or "").strip().lower()
    out: list[dict[str, Any]] = []
    for prov in _FALLBACK_PROVIDERS:
        if prov == exclude:
            continue
        key = os.environ.get(f"{prov.upper()}_API_KEY", "").strip()
        base = os.environ.get(f"{prov.upper()}_BASE_URL", "").strip()
        if not key or not base:
            continue
        model = (
            os.environ.get(f"{prov.upper()}_MODEL", "").strip()
            or os.environ.get("XCAGI_EMPLOYEE_LLM_MODEL", "").strip()
        )
        if not model:
            continue
        out.append(
            {
                "use_direct": True,
                "api_key": key,
                "chat_url": _chat_url_from_base_url(base.rstrip("/")),
                "model": model,
                "provider": prov,
            }
        )
    return out


def _meter_direct_completion(raw: dict[str, Any], *, cand: dict[str, Any]) -> None:
    """统一 Agent Runtime 计量接缝：mod 直连通道 LLM 用量入账（best-effort）。

    直连 httpx 请求绕过宿主 ``chat_completion``，必须在此显式计量；
    宿主通道 ``chat_completion_openai_format`` 内部已计量，无需重复。
    """
    try:
        from app.application.agent_runtime.pipeline import completion_usage, meter_llm_call

        usage = completion_usage(raw)
        meter_llm_call(
            source="employee_mod_llm",
            model=str(cand.get("model") or ""),
            usage=usage,
            provider=str(cand.get("provider") or ""),
            metadata={
                "channel": "mod_direct",
                "vlm_preferred": bool(cand.get("vlm_preferred")),
            },
        )
    except RECOVERABLE_ERRORS:
        logger.debug("mod direct LLM metering skipped", exc_info=True)


async def _call_openai_compatible_chat(
    messages: list[dict[str, Any]],
    *,
    api_key: str,
    chat_url: str,
    model: str,
    max_tokens: int,
    temperature: float,
    response_format: Any,
) -> dict[str, Any] | None:
    import httpx

    from app.infrastructure.llm.response_completion import strict_json_loads

    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
    payload: dict[str, Any] = {
        "model": model,
        "messages": messages,
        "temperature": float(temperature),
        "max_tokens": int(max_tokens),
    }
    if response_format is not None:
        payload["response_format"] = response_format

    async with httpx.AsyncClient(timeout=httpx.Timeout(120.0, connect=15.0)) as client:
        r = await client.post(chat_url, headers=headers, json=payload)
        r.raise_for_status()
        result = strict_json_loads(r.content)
        if not isinstance(result, dict):
            raise ValueError("Model response must be a JSON object")
        return result


def _unconfirmed_completion(error: str) -> dict[str, Any]:
    """Do not invent a settled original request or permission to issue another."""
    return {
        "success": False,
        "content": "",
        "error": error,
        "error_code": "employee_model_request_unconfirmed",
        "outcome": "unknown",
        "retryable": False,
        "reconciliation_required": True,
    }


def _has_known_usage(raw: Any) -> bool:
    usage = raw.get("usage") if isinstance(raw, dict) else None
    if not isinstance(usage, dict):
        return False
    prompt, output = usage.get("prompt_tokens"), usage.get("completion_tokens")
    if type(prompt) is not int or type(output) is not int or prompt < 0 or output < 0:
        return False
    total = usage.get("total_tokens", prompt + output)
    return type(total) is int and total >= prompt + output


def _prefer_vlm_candidates(
    candidates: list[dict[str, Any]],
    *,
    messages: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """含 image_url 时，把已解析的 VLM 路由插到候选队首。"""
    try:
        from app.application.workflow.multimodal_user_content import messages_have_image_parts
        from app.infrastructure.llm.vlm_route import resolve_vlm_route
    except RECOVERABLE_ERRORS:
        return candidates
    if not messages_have_image_parts(messages):
        return candidates

    route = resolve_vlm_route()
    if not route.get("ok"):
        logger.warning("mod_employee_complete: 消息含图片但未配置 VLM：%s", route.get("message"))
        return candidates

    provider = str(route.get("provider") or "").strip().lower()
    model = str(route.get("model") or "").strip()
    if not provider or not model:
        return candidates

    # 尝试从已有候选里复用同 provider 的 key/url，仅替换 model
    promoted: list[dict[str, Any]] = []
    for cand in candidates:
        if str(cand.get("provider") or "").strip().lower() != provider:
            continue
        row = dict(cand)
        row["model"] = model
        row["vlm_preferred"] = True
        promoted.append(row)
        break

    if not promoted:
        # 构造直连候选（若环境有 key）
        env_key = os.environ.get(f"{provider.upper()}_API_KEY", "").strip()
        if provider in {"openai", "b.ai"} and not env_key:
            env_key = os.environ.get("OPENAI_API_KEY", "").strip()
        if provider == "qwen" and not env_key:
            env_key = (
                os.environ.get("DASHSCOPE_API_KEY", "").strip()
                or os.environ.get("QWEN_API_KEY", "").strip()
            )
        base = os.environ.get(f"{provider.upper()}_BASE_URL", "").strip()
        if provider in {"openai", "b.ai"} and not base:
            base = os.environ.get("OPENAI_BASE_URL", "").strip()
        if provider == "qwen" and not base:
            base = os.environ.get("DASHSCOPE_BASE_URL", "").strip()
        if env_key and base:
            promoted.append(
                {
                    "use_direct": True,
                    "api_key": env_key,
                    "chat_url": _chat_url_from_base_url(base.rstrip("/")),
                    "model": model,
                    "provider": provider,
                    "vlm_preferred": True,
                }
            )

    if not promoted:
        return candidates

    # VLM 优先，其余去重后跟进
    seen = {(str(p.get("provider")), str(p.get("model"))) for p in promoted}
    rest = [c for c in candidates if (str(c.get("provider")), str(c.get("model"))) not in seen]
    # Provider/model names may come from tenant-private routing configuration.
    # Record only that a visual route was selected, never the configured values.
    logger.info("mod_employee_complete: 启用 VLM 路由")
    return promoted + rest


async def mod_employee_complete(
    messages: list[dict[str, Any]],
    *,
    max_tokens: int = 1024,
    temperature: float = 0.2,
    response_format: Any = None,
) -> dict[str, Any]:
    """
    为员工 ``run(payload, ctx)`` 提供单次补全，返回形状与 MODstore ``chat_dispatch`` 对齐::

        {"success": bool, "content": str, "error": str}

    ``response_format`` 若不为 None，会原样传入底层 API（若上游支持）。
    消息含 ``image_url`` 时优先走 ``resolve_vlm_route()`` 视觉模型。
    """
    if not isinstance(messages, list) or not messages:
        return {"success": False, "content": "", "error": "messages 必须为非空列表"}

    from app.infrastructure.llm.client import has_request_llm_client
    from app.infrastructure.llm.retry_policy import is_safe_transport_retry

    owner_bound = has_request_llm_client()
    override = {"use_direct": False} if owner_bound else _resolve_provider_override()
    if override.get("error"):
        return {"success": False, "content": "", "error": str(override["error"])[:500]}

    # Only an unscoped single cognition may select environment routes. A proven
    # pre-dispatch failure can move to the next route; unknown results cannot.
    direct_candidates: list[dict[str, Any]] = []
    primary_provider = str(override.get("provider") or "")
    if override.get("use_direct"):
        direct_candidates.append(override)
    if not owner_bound:
        direct_candidates.extend(_resolve_fallback_overrides(exclude_provider=primary_provider))
        direct_candidates = _prefer_vlm_candidates(direct_candidates, messages=messages)

    for cand in direct_candidates:
        try:
            raw = await _call_openai_compatible_chat(
                messages,
                api_key=str(cand["api_key"]),
                chat_url=str(cand["chat_url"]),
                model=str(cand["model"]),
                max_tokens=max_tokens,
                temperature=temperature,
                response_format=response_format,
            )
        except RECOVERABLE_ERRORS as exc:
            if is_safe_transport_retry(exc):
                continue
            logger.warning(
                "mod employee model request remains unconfirmed (%s)", type(exc).__name__
            )
            return _unconfirmed_completion("原模型请求结果尚未确认，请核对原请求")
        if not _has_known_usage(raw):
            return _unconfirmed_completion("LLM 返回空或用量尚未确认，请核对原请求")
        # A malformed or empty answer can still be billable. Record the original
        # received usage once before parsing content, never only on success.
        assert isinstance(raw, dict)
        _meter_direct_completion(raw, cand=cand)
        parsed = _parse_chat_completions_response(raw)
        if not parsed.get("success"):
            return _unconfirmed_completion(parsed["error"])
        if str(cand.get("provider") or "") != primary_provider or cand.get("vlm_preferred"):
            logger.warning("mod_employee_complete: 使用已选定的备用或视觉通道")
        return parsed
    if direct_candidates:
        logger.warning("mod_employee_complete: 直连请求均未发出，尝试宿主通道")

    svc = None
    if not owner_bound:
        try:
            from app.domain.shared_services.ai_conversation_service import (
                get_ai_conversation_service,
            )
        except ImportError:
            logger.warning(
                "mod_employee_complete: get_ai_conversation_service 不可用", exc_info=True
            )
            return {
                "success": False,
                "content": "",
                "error": "get_ai_conversation_service not available",
            }

        svc = get_ai_conversation_service()
    try:
        from app.infrastructure.llm.providers.registry import get_active_provider

        active_provider = get_active_provider(conversation_service=svc)
    except RECOVERABLE_ERRORS:
        active_provider = None
    if active_provider is None:
        return {
            "success": False,
            "content": "",
            "error": "宿主未配置 OpenAI-compatible/XCauto LLM 凭证，无法为员工调用 LLM",
        }

    kwargs: dict[str, Any] = {}
    if response_format is not None:
        kwargs["response_format"] = response_format
    # 宿主通道：若有 VLM 路由，显式传入 provider/model（服务支持时生效）
    try:
        from app.application.workflow.multimodal_user_content import messages_have_image_parts
        from app.infrastructure.llm.vlm_route import resolve_vlm_route

        if messages_have_image_parts(messages):
            route = resolve_vlm_route()
            if route.get("ok"):
                route_provider = str(route.get("provider") or "")
                if route_provider and route_provider != str(
                    getattr(active_provider, "provider_id", "")
                ):
                    return {
                        "success": False,
                        "content": "",
                        "error": "视觉模型提供方不可用，请检查配置",
                    }
                kwargs["model"] = route.get("model")
    except RECOVERABLE_ERRORS:
        pass

    try:
        from app.infrastructure.llm.invoke import chat_completion_openai_format

        deepseek_raw = await chat_completion_openai_format(
            messages,
            provider=active_provider,
            temperature=float(temperature),
            max_tokens=int(max_tokens),
            **kwargs,
        )
    except RECOVERABLE_ERRORS:
        logger.exception("mod_employee_complete: host provider call failed")
        return _unconfirmed_completion("LLM service unavailable")

    if not _has_known_usage(deepseek_raw):
        return _unconfirmed_completion("LLM 返回空或用量尚未确认，请核对原请求")

    assert isinstance(deepseek_raw, dict)
    parsed = _parse_chat_completions_response(deepseek_raw)
    return parsed if parsed.get("success") else _unconfirmed_completion(parsed["error"])


def _parse_chat_completions_response(raw: dict[str, Any]) -> dict[str, Any]:
    try:
        choices = raw.get("choices")
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
            return {"success": False, "content": "", "error": "LLM 响应缺少 choices"}
        msg = choices[0].get("message")
        if not isinstance(msg, dict):
            return {"success": False, "content": "", "error": "LLM 响应缺少 message.content"}
        content = msg.get("content")
        if not isinstance(content, str) or not content.strip():
            return {"success": False, "content": "", "error": "LLM 响应缺少 message.content"}
        return {"success": True, "content": content, "error": ""}
    except (KeyError, IndexError, TypeError):
        logger.exception("mod_employee_complete: 无法解析 LLM 响应")
        return {"success": False, "content": "", "error": "无法解析 LLM 响应"}

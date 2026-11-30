# mypy: disable-error-code="union-attr"
"""Unified, secret-safe quota and usage snapshots for platform LLM routes."""

from __future__ import annotations

import asyncio
import os
import re
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from fractions import Fraction
from typing import Any, Optional
from urllib.parse import urlsplit, urlunsplit

import httpx
from sqlalchemy import case, func

from modstore_server.llm_key_resolver import (
    is_minimax_token_plan_key,
    normalize_minimax_api_key,
    platform_api_key,
    platform_base_url,
)
from modstore_server.operational_errors import BOUNDARY_ERRORS
from modstore_server.platform_model_config import PlatformApiKey
from modstore_server.platform_model_transport import llm_http_response, redact_key

_BEARER_RE = re.compile(r"(?i)\bbearer\s+[a-z0-9._~+/=-]{8,}")
_API_KEY_RE = re.compile(r"(?i)\b(?:sk|tp)-[a-z0-9_-]{8,}")
_ASSIGNED_SECRET_RE = re.compile(
    r"(?i)\b(api[_-]?key|access[_-]?token|token|secret|password)"
    r"(\s*[:=]\s*)[\"']?([^\s,;\"'}]+)"
)


def scrub_llm_error(value: Any) -> str:
    """Remove credential-shaped values before errors reach APIs or ledgers."""

    text = str(value or "")
    text = _BEARER_RE.sub("Bearer [REDACTED]", text)
    text = _API_KEY_RE.sub("[REDACTED]", text)
    return _ASSIGNED_SECRET_RE.sub(r"\1\2[REDACTED]", text)


def _now_iso() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat()


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, str(default)))
    except ValueError:
        return default


def _minimax_remains_url(base_url: Optional[str] = None, *, use_environment: bool = True) -> str:
    explicit = (
        (os.environ.get("MINIMAX_TOKEN_PLAN_REMAINS_URL") or "").strip() if use_environment else ""
    )
    if explicit:
        return explicit
    base = str(base_url or platform_base_url("minimax") or "").strip()
    parsed = urlsplit(base if "://" in base else f"//{base}")
    hostname = (parsed.hostname or "").lower().rstrip(".")
    if hostname == "minimaxi.com" or hostname.endswith(".minimaxi.com"):
        return "https://www.minimaxi.com/v1/token_plan/remains"
    return "https://www.minimax.io/v1/token_plan/remains"


def _quota_state(remaining_percent: Optional[int]) -> str:
    if remaining_percent is None:
        return "unknown"
    if remaining_percent <= 0:
        return "exhausted"
    warning_percent = max(1, min(_env_int("MODSTORE_LLM_QUOTA_WARNING_PERCENT", 15), 99))
    return "warning" if remaining_percent <= warning_percent else "healthy"


def _safe_int(value: Any, default: int = 0) -> int:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return default


def _bounded_percent(value: Any) -> int | None:
    if value is None or value == "":
        return None
    try:
        return max(0, min(int(float(value)), 100))
    except (TypeError, ValueError):
        return None


def _remaining_from_counts(usage: Any, total: Any) -> int | None:
    total_count = _safe_int(total)
    if total_count <= 0:
        return None
    usage_count = max(0, _safe_int(usage))
    return max(0, min(round((total_count - usage_count) * 100 / total_count), 100))


def _status_is_exhausted(value: Any) -> bool:
    normalized = str(value or "").strip().lower().replace("-", "_")
    return normalized in {
        "exhausted",
        "depleted",
        "used_up",
        "unavailable",
        "disabled",
        "inactive",
    }


def parse_minimax_token_plan_remains(payload: Any) -> dict[str, Any]:
    """Normalize MiniMax's official ``token_plan/remains`` response."""

    envelope = payload if isinstance(payload, dict) else {}
    nested = envelope.get("data") if isinstance(envelope.get("data"), dict) else None
    data = nested or envelope
    base_resp = (
        envelope.get("base_resp")
        if isinstance(envelope.get("base_resp"), dict)
        else data.get("base_resp") if isinstance(data.get("base_resp"), dict) else {}
    )
    status_code = _safe_int(base_resp.get("status_code"))
    if status_code:
        return {
            "state": "error",
            "visibility": "exact",
            "error_code": status_code,
            "error": scrub_llm_error(base_resp.get("status_msg") or "quota api error")[:300],
            "resources": [],
            "remaining_percent": None,
        }

    resources: list[dict[str, Any]] = []
    for row in data.get("model_remains") or []:
        if not isinstance(row, dict):
            continue
        interval_usage = _safe_int(row.get("current_interval_usage_count"))
        interval_total = _safe_int(row.get("current_interval_total_count"))
        weekly_usage = _safe_int(row.get("current_weekly_usage_count"))
        weekly_total = _safe_int(row.get("current_weekly_total_count"))
        interval_percent = _bounded_percent(row.get("current_interval_remaining_percent"))
        weekly_percent = _bounded_percent(row.get("current_weekly_remaining_percent"))
        if interval_percent is None:
            interval_percent = _remaining_from_counts(interval_usage, interval_total)
        if weekly_percent is None:
            weekly_percent = _remaining_from_counts(weekly_usage, weekly_total)
        percents = [value for value in (interval_percent, weekly_percent) if value is not None]
        remaining_percent = min(percents) if percents else None
        if _status_is_exhausted(row.get("current_interval_status")) or (
            _status_is_exhausted(row.get("current_weekly_status"))
        ):
            remaining_percent = 0
        resources.append(
            {
                "resource": str(row.get("model_name") or "unknown"),
                "state": _quota_state(remaining_percent),
                "remaining_percent": remaining_percent,
                "interval_usage": interval_usage,
                "interval_total": interval_total,
                "interval_reset_at_ms": _safe_int(row.get("end_time")),
                "weekly_usage": weekly_usage,
                "weekly_total": weekly_total,
                "weekly_reset_at_ms": _safe_int(row.get("weekly_end_time")),
            }
        )
    general = next(
        (row for row in resources if row["resource"].strip().lower() == "general"),
        None,
    )
    primary = general or (resources[0] if resources else None)
    remaining_percent = primary.get("remaining_percent") if primary else None
    return {
        "state": _quota_state(remaining_percent),
        "visibility": "exact",
        "remaining_percent": remaining_percent,
        "resources": resources,
        "error": "" if resources else "empty quota response",
    }


async def fetch_minimax_token_plan_quota(
    api_key: str,
    *,
    base_url: Optional[str] = None,
    timeout: float = 20.0,
    isolated_http: bool = False,
) -> dict[str, Any]:
    from modstore_server.infrastructure.http_clients import get_external_client

    managed = isinstance(api_key, PlatformApiKey) and api_key.managed
    if isinstance(api_key, PlatformApiKey):
        base_url = api_key.configuration["base_url"]
    if managed:
        host = (urlsplit(base_url or "").hostname or "").lower()
        if not any(
            host == domain or host.endswith("." + domain)
            for domain in ("minimaxi.com", "minimax.io")
        ):
            return {
                "state": "unknown",
                "visibility": "usage_only",
                "remaining_percent": None,
                "resources": [],
                "error": "自定义模型网关不自动调用供应商官方额度接口",
                "source": "platform_configuration",
            }
    url = _minimax_remains_url(base_url, use_environment=not managed)
    try:
        headers = {
            "Authorization": f"Bearer {normalize_minimax_api_key(api_key)}",
            "Content-Type": "application/json",
        }
        if managed:
            import httpx

            async with llm_http_response(
                url,
                api_key,
                headers,
                {},
                timeout=timeout,
                limits=httpx.Limits(),
                method="GET",
            ) as response:
                pass
        elif isolated_http:
            import httpx

            async with httpx.AsyncClient() as client:
                response = await client.get(url, headers=headers, timeout=timeout)
        else:
            response = await get_external_client().get(url, headers=headers, timeout=timeout)
        if response.status_code >= 400:
            return {
                "state": "error",
                "visibility": "exact",
                "remaining_percent": None,
                "resources": [],
                "error": f"http {response.status_code}",
                "source": "minimax_token_plan_remains_api",
            }
        out = parse_minimax_token_plan_remains(redact_key(response.json(), api_key))
        out["source"] = "minimax_token_plan_remains_api"
        return out
    except BOUNDARY_ERRORS as exc:  # noqa: BLE001
        return {
            "state": "error",
            "visibility": "exact",
            "remaining_percent": None,
            "resources": [],
            "error": f"额度查询失败（{type(exc).__name__}）",
            "source": "minimax_token_plan_remains_api",
        }


_XIAOMI_TOKEN_PLAN_HOST = "token-plan-cn.xiaomimimo.com"


def parse_xiaomi_token_plan_quota(payload: Any, *, now: datetime | None = None) -> dict[str, Any]:
    """The official MiMo endpoint reports plan-wide credits in a billing period."""
    if not isinstance(payload, dict) or payload.get("object") != "token_plan":
        raise ValueError("invalid Xiaomi Token Plan response")
    quota, period = payload.get("quota"), payload.get("period")
    if not isinstance(quota, dict) or not isinstance(period, dict):
        raise ValueError("missing Xiaomi Token Plan quota")
    total, used, left = (
        quota.get(field) for field in ("total_credits", "used_credits", "remaining_credits")
    )
    if (
        not isinstance(total, int)
        or isinstance(total, bool)
        or not isinstance(used, int)
        or isinstance(used, bool)
        or not isinstance(left, int)
        or isinstance(left, bool)
    ):
        raise ValueError("inconsistent Xiaomi credits")
    if total <= 0 or used < 0 or left != max(0, total - used):
        raise ValueError("inconsistent Xiaomi credits")
    start = datetime.strptime(period["start_at"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=UTC)
    end = datetime.strptime(period["end_at"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=UTC)
    if not start <= (now or datetime.now(UTC)) < end:
        raise ValueError("Xiaomi quota period not current")
    percent = left * 100 // total
    state = _quota_state(percent)
    return {
        "state": state,
        "visibility": "exact",
        "remaining_percent": percent,
        "resources": [
            {
                "resource": "general",
                "state": state,
                "remaining_percent": percent,
                "total_credits": total,
                "used_credits": used,
                "interval_reset_at_ms": int(end.timestamp() * 1000),
            }
        ],
        "source": "xiaomi_token_plan_api",
        "error": "",
    }


async def fetch_xiaomi_token_plan_quota(api_key: str, *, base_url: str) -> dict[str, Any]:
    """Send a MiMo plan key only to Xiaomi's documented HTTPS quota endpoint."""
    unavailable: dict[str, Any] = {
        "state": "unknown",
        "visibility": "usage_only",
        "remaining_percent": None,
        "resources": [],
        "source": "xiaomi_token_plan_api",
    }
    base = urlsplit(base_url)
    if (
        not api_key.startswith("tp-")
        or base.scheme != "https"
        or base.netloc != _XIAOMI_TOKEN_PLAN_HOST
    ):
        return {**unavailable, "error": "official Xiaomi Token Plan credential unavailable"}
    url = f"https://{_XIAOMI_TOKEN_PLAN_HOST}/v1/platform/token_plan"
    headers = {"api-key": api_key}
    try:
        async with llm_http_response(
            url, api_key, headers, {}, timeout=8, limits=httpx.Limits(), method="GET"
        ) as response:
            if not response.is_success:
                return {**unavailable, "error": f"http {response.status_code}"}
            return parse_xiaomi_token_plan_quota(response.json())
    except (ValueError, TypeError, KeyError, OSError, httpx.HTTPError):
        return {**unavailable, "error": "Xiaomi Token Plan quota unavailable"}


def parse_litellm_proxy_budget(
    user_payload: Any, global_payload: Any, *, now: datetime | None = None
) -> dict[str, Any]:
    """Read the same budget-window aggregate as LiteLLM 1.109.3 admission.

    ``/global/spend.spend`` is a rolling report, not this budget window. Only
    its running ``max_budget`` is used to check the aggregate's configured cap.
    This measures gateway USD headroom, never upstream subscription credits.
    """
    identity = "litellm-proxy-budget"
    if not isinstance(user_payload, dict) or user_payload.get("user_id") != identity:
        raise ValueError("invalid LiteLLM proxy budget identity")
    row = user_payload.get("user_info")
    if (
        not isinstance(row, dict)
        or row.get("user_id") != identity
        or not isinstance(global_payload, dict)
    ):
        raise ValueError("missing LiteLLM proxy budget aggregate")
    values = [row.get("spend"), row.get("max_budget"), global_payload.get("max_budget")]
    if any(type(value) not in (int, float) for value in values):
        raise ValueError("missing LiteLLM budget amounts")
    spend, budget, live_budget = (Decimal(str(value)) for value in values)
    if (
        not all(value.is_finite() for value in (spend, budget, live_budget))
        or budget <= 0
        or spend < 0
        or budget != live_budget
    ):
        raise ValueError("unlimited or inconsistent LiteLLM budget")
    duration, reset_raw = row.get("budget_duration"), row.get("budget_reset_at")
    if (
        not isinstance(duration, str)
        or not re.fullmatch(r"[1-9]\d*(?:s|m|h|d|w|mo)", duration)
        or not isinstance(reset_raw, str)
    ):
        raise ValueError("missing LiteLLM budget window")
    reset = datetime.fromisoformat(reset_raw)
    if reset.tzinfo is None or reset <= (now or datetime.now(UTC)):
        raise ValueError("LiteLLM budget window not current")
    # Floor the percentage: 19.999% must never pass a 20% admission threshold.
    percent = max(0, (Fraction(budget) - Fraction(spend)) * 100 // Fraction(budget))
    state = _quota_state(percent)
    return {
        "state": state,
        "visibility": "exact",
        "remaining_percent": percent,
        "resources": [
            {
                "resource": "general",
                "state": state,
                "remaining_percent": percent,
                "scope": "gateway_budget",
                "unit": "USD",
                "max_budget": str(budget),
                "spend": str(spend),
                "budget_duration": duration,
                "budget_reset_at": reset.isoformat(),
            }
        ],
        "source": "litellm_proxy_budget_api",
        "error": "",
    }


async def fetch_litellm_proxy_budget(api_key: str, *, base_url: str) -> dict[str, Any]:
    """Read the configured gateway only; no generation or budget mutation."""
    unavailable: dict[str, Any] = {
        "state": "unknown",
        "visibility": "usage_only",
        "remaining_percent": None,
        "resources": [],
        "source": "litellm_proxy_budget_api",
    }
    if isinstance(api_key, PlatformApiKey):
        base_url = api_key.configuration["base_url"]
    try:
        base = urlsplit(base_url)
        if (
            not api_key
            or base.scheme not in {"http", "https"}
            or not base.hostname
            or base.username
            or base.password
            or base.query
            or base.fragment
        ):
            raise ValueError("missing LiteLLM budget endpoint")
        path = base.path.rstrip("/").removesuffix("/v1")
        root = urlunsplit((base.scheme, base.netloc, path, "", ""))
        payloads = []
        for endpoint in ("/global/spend", "/user/info?user_id=litellm-proxy-budget"):
            async with llm_http_response(
                root + endpoint,
                api_key,
                {"Authorization": f"Bearer {api_key}"},
                {},
                timeout=8,
                limits=httpx.Limits(),
                method="GET",
            ) as response:
                if not response.is_success:
                    return {
                        **unavailable,
                        "error": f"LiteLLM proxy budget http {response.status_code}",
                    }
                payloads.append(response.json())
        return parse_litellm_proxy_budget(payloads[1], payloads[0])
    except (ValueError, TypeError, KeyError, OSError, httpx.HTTPError):
        return {**unavailable, "error": "LiteLLM proxy budget unavailable or incomplete"}


def classify_probe_result(result: dict[str, Any]) -> str:
    if result.get("ok"):
        return "healthy"
    status = result.get("status")
    error = scrub_llm_error(result.get("error")).lower()
    if status in (402, 403) and any(x in error for x in ("balance", "credit", "quota")):
        return "exhausted"
    if status == 429 and any(
        x in error for x in ("quota exhausted", "usage limit", "insufficient", "limit exceeded")
    ):
        return "exhausted"
    if status == 429:
        return "warning"
    return "error"


def _local_usage_by_provider(hours: int = 24) -> dict[str, dict[str, Any]]:
    from modstore_server.models import LlmCallLog, get_session_factory

    cutoff = datetime.now(UTC) - timedelta(hours=max(1, hours))
    sf = get_session_factory()
    with sf() as session:
        rows = (
            session.query(
                LlmCallLog.provider,
                func.count(LlmCallLog.id),
                func.sum(LlmCallLog.total_tokens),
                func.sum(LlmCallLog.charge_amount),
                func.sum(case((LlmCallLog.status == "failed", 1), else_=0)),
            )
            .filter(LlmCallLog.created_at >= cutoff)
            .group_by(LlmCallLog.provider)
            .all()
        )
    return {
        str(provider): {
            "window_hours": max(1, hours),
            "calls": int(calls or 0),
            "tokens": int(tokens or 0),
            "charge_amount": float(charge or 0),
            "failed_calls": int(failed or 0),
        }
        for provider, calls, tokens, charge, failed in rows
    }


def _model_feedback(catalog: dict[str, Any]) -> dict[str, Any]:
    """Read platform billing observations; no prompt, tenant or credential leaves SQL."""
    from modstore_server.models import LlmCallLog, get_session_factory

    candidates = list(
        dict.fromkeys(
            (str(block.get("provider") or ""), str(model))
            for block in catalog.get("providers") or []
            if isinstance(block, dict) and block.get("configured")
            for model in block.get("runtime_models") or []
            if str(model)
        )
    )
    feedback: dict[str, Any] = {
        "source": "platform_billed_call_logs",
        "window_hours": 24,
        "pending_request_coverage": "not_measured",
        "semantic_quality": None,
        "semantic_quality_reason": "independent_task_outcomes_not_in_call_log",
        "models": [],
        "truncated": len(candidates) > 500,
    }
    if not candidates:
        return {**feedback, "ok": True}
    try:
        with get_session_factory()() as session:
            # Recovery may append another observation for the same wallet hold.
            # Count each account's physical call once; conflicting terminal logs
            # remain unclassified rather than inflating either score.
            calls = (
                session.query(
                    LlmCallLog.provider,
                    LlmCallLog.model,
                    func.max(case((LlmCallLog.status == "success", 1), else_=0)).label("success"),
                    func.max(case((LlmCallLog.status == "failed", 1), else_=0)).label("failed"),
                    func.max(LlmCallLog.created_at).label("last_at"),
                )
                .filter(
                    LlmCallLog.created_at >= datetime.now(UTC) - timedelta(hours=24),
                    LlmCallLog.provider.in_({provider for provider, _model in candidates}),
                    LlmCallLog.hold_no != "",
                    ~LlmCallLog.hold_no.like("byok-%"),
                )
                .group_by(
                    LlmCallLog.provider, LlmCallLog.model, LlmCallLog.user_id, LlmCallLog.hold_no
                )
                .subquery()
            )
            rows = (
                session.query(
                    calls.c.provider,
                    calls.c.model,
                    func.count(),
                    func.sum(case(((calls.c.success == 1) & (calls.c.failed == 0), 1), else_=0)),
                    func.sum(case(((calls.c.failed == 1) & (calls.c.success == 0), 1), else_=0)),
                    func.max(calls.c.last_at),
                )
                .group_by(calls.c.provider, calls.c.model)
                .order_by(calls.c.provider, calls.c.model)
                .limit(501)
                .all()
            )
    except BOUNDARY_ERRORS as exc:
        return {**feedback, "ok": False, "reason": type(exc).__name__}
    truncated = bool(feedback["truncated"] or len(rows) > 500)
    observed = {(str(row[0]), str(row[1])): row[2:] for row in rows[:500]}
    for provider, model in candidates[:500]:
        calls, successes, failures, last = observed.get((provider, model), (0, 0, 0, None))
        successes, failures = int(successes or 0), int(failures or 0)
        settled = successes + failures
        missing = (provider, model) not in observed
        feedback["models"].append(
            {
                "provider": provider,
                "model": model,
                "calls": int(calls or 0) if not (missing and truncated) else None,
                "settled_calls": settled,
                "unresolved_calls": int(calls or 0) - settled,
                "response_reliability_score": (
                    round(successes * 100 / settled, 2) if settled else None
                ),
                "activity": (
                    "observed"
                    if not missing
                    else "unknown" if truncated else "no_billed_calls_in_window"
                ),
                "last_observed_at": last.isoformat() if last else None,
            }
        )
    return {**feedback, "ok": True, "truncated": truncated}


async def platform_quota_snapshot(
    *,
    live_probe: bool = False,
    catalog: Optional[dict[str, Any]] = None,
    isolated_http: bool = False,
) -> dict[str, Any]:
    """Return exact provider quota when available, otherwise explicit inference."""

    from modstore_server.llm_runtime_route import (
        platform_model_catalog,
        probe_runtime_route,
    )
    from modstore_server.services.llm import _BENCH_DEFAULT_MODELS

    model_catalog = catalog or await platform_model_catalog(refresh=False)
    try:
        local_usage = _local_usage_by_provider(24)
    except BOUNDARY_ERRORS as exc:  # noqa: BLE001
        local_usage = {"_error": {"error": scrub_llm_error(f"{type(exc).__name__}: {exc}")[:200]}}

    providers: list[dict[str, Any]] = []
    for block in model_catalog.get("providers") or []:
        if not isinstance(block, dict) or not block.get("configured"):
            continue
        provider = str(block.get("provider") or "")
        key = platform_api_key(provider) or ""
        quota: dict[str, Any]
        if provider == "litellm":
            quota = await fetch_litellm_proxy_budget(
                key, base_url=platform_base_url(provider) or ""
            )
        elif provider == "minimax" and is_minimax_token_plan_key(key):
            options: dict[str, Any] = {"base_url": platform_base_url(provider)}
            if isolated_http:
                options["isolated_http"] = True
            quota = await fetch_minimax_token_plan_quota(key, **options)
        elif provider == "xiaomi":
            base_url = (
                key.configuration["base_url"]
                if isinstance(key, PlatformApiKey)
                else platform_base_url(provider) or ""
            )
            quota = await fetch_xiaomi_token_plan_quota(key, base_url=base_url)
        else:
            quota = {
                "state": "unknown",
                "visibility": "usage_only",
                "remaining_percent": None,
                "resources": [],
                "error": "provider does not expose a supported remaining-quota API",
                "source": "local_usage_and_live_probe",
            }

        runtime_models = [str(x) for x in block.get("runtime_models") or [] if str(x)]
        preferred = _BENCH_DEFAULT_MODELS.get(provider, "")
        probe_model = (
            preferred
            if preferred in runtime_models
            else (runtime_models[0] if runtime_models else "")
        )
        probe: dict[str, Any] | None = None
        if live_probe and probe_model:
            probe = await probe_runtime_route(provider, probe_model)
            probe_state = classify_probe_result(probe)
            if probe_state in {"exhausted", "warning", "error"}:
                quota["state"] = probe_state
                quota["inferred_from_probe"] = True
            elif quota.get("state") == "unknown":
                quota["state"] = "healthy"
                quota["inferred_from_probe"] = True
        safe_probe = None
        if isinstance(probe, dict):
            safe_probe = dict(probe)
            safe_probe["error"] = scrub_llm_error(safe_probe.get("error"))[:500]
        providers.append(
            {
                "provider": provider,
                "configured": True,
                "state": quota.get("state"),
                "visibility": quota.get("visibility"),
                "remaining_percent": quota.get("remaining_percent"),
                "resources": quota.get("resources") or [],
                "source": quota.get("source"),
                "error": scrub_llm_error(quota.get("error"))[:500],
                "probe_model": probe_model,
                "probe": safe_probe,
                "local_usage_24h": local_usage.get(provider)
                or {
                    "window_hours": 24,
                    "calls": 0,
                    "tokens": 0,
                    "charge_amount": 0.0,
                    "failed_calls": 0,
                },
            }
        )

    feedback = await asyncio.to_thread(_model_feedback, model_catalog)
    return {
        "ok": True,
        "checked_at": _now_iso(),
        "live_probe": bool(live_probe),
        "model_feedback": feedback,
        "providers": providers,
        "healthy_providers": [
            row["provider"] for row in providers if row.get("state") == "healthy"
        ],
        "exhausted_providers": [
            row["provider"] for row in providers if row.get("state") == "exhausted"
        ],
        "policy": "exact_quota_then_live_probe_then_local_usage",
    }


__all__ = [
    "classify_probe_result",
    "fetch_litellm_proxy_budget",
    "fetch_minimax_token_plan_quota",
    "parse_litellm_proxy_budget",
    "parse_minimax_token_plan_remains",
    "platform_quota_snapshot",
    "scrub_llm_error",
]

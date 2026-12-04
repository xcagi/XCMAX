# mypy: disable-error-code="arg-type"
"""Single-provider billed LLM chat execution without failover."""

from __future__ import annotations

import json
import logging
import re
from decimal import Decimal
from typing import Any, Optional

from fastapi import HTTPException, Request
from sqlalchemy.orm import Session

from modstore_server import llm_client_requests as ledger
from modstore_server.db.llm_chat import LlmClientRequest
from modstore_server.llm_billing import (
    JavaWalletClient,
    WalletHold,
    authorization_header,
    calculate_charge,
    enforce_risk_limits,
    estimate_preauthorization,
    new_request_id,
    rate_usage,
    save_failure_log,
    save_success_log,
    usage_from_response,
)
from modstore_server.llm_billing_recovery import complete_receipt, recover_receipt
from modstore_server.llm_billing_values import reported_token_dimensions
from modstore_server.llm_chat_proxy import chat_dispatch
from modstore_server.llm_key_resolver import (
    OAI_COMPAT_OPENAI_STYLE_PROVIDERS,
    ChatRouteSnapshot,
    is_minimax_token_plan_key,
    resolve_chat_route_snapshot,
)
from modstore_server.llm_model_gates import assert_llm_chat_allowed
from modstore_server.models import User
from modstore_server.multimodal_llm import (
    messages_use_openai_multipart_content,
    redact_message_content_for_storage,
    validate_multimodal_payload_size,
)
from modstore_server.operational_errors import RECOVERABLE_ERRORS

logger = logging.getLogger(__name__)


def validate_response_format(value: dict[str, Any] | None) -> dict[str, Any] | None:
    """Validate the explicit OpenAI format without rewriting its schema or mode."""
    if value is None:
        return None
    from jsonschema import SchemaError
    from jsonschema.validators import validator_for

    try:
        json.dumps(value, allow_nan=False)
        if value == {"type": "json_object"}:
            return value
        if set(value) != {"type", "json_schema"} or value["type"] != "json_schema":
            raise ValueError
        definition = value["json_schema"]
        if (
            not isinstance(definition, dict)
            or set(definition) - {"name", "schema", "strict", "description"}
            or not isinstance(definition.get("name"), str)
            or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", definition["name"])
            or not isinstance(definition.get("schema"), dict)
            or ("strict" in definition and not isinstance(definition["strict"], bool))
            or ("description" in definition and not isinstance(definition["description"], str))
        ):
            raise ValueError
        validator_for(definition["schema"]).check_schema(definition["schema"])
    except (TypeError, ValueError, SchemaError) as exc:
        raise ValueError("response_format 必须是有效的 json_object 或 json_schema") from exc
    return value


async def run_billed_llm_chat_once(
    request: Request,
    db: Session,
    user: User,
    *,
    provider: str,
    model: str,
    messages: list[dict[str, Any]],
    max_tokens: Optional[int] = None,
    response_format: dict[str, Any] | None = None,
    conversation_id: Optional[int] = None,
    route_snapshot: ChatRouteSnapshot | None = None,
    upstream_timeout_s: Optional[float] = None,
    billing_row: LlmClientRequest | None = None,
    attempt_index: int = 0,
) -> dict[str, Any]:
    """Execute one attempt and attach its actual route to every final receipt."""
    route = route_snapshot or resolve_chat_route_snapshot(db, user.id, provider, model)
    try:
        return await _execute_billed_chat(
            request,
            db,
            user,
            route,
            messages,
            max_tokens,
            conversation_id,
            upstream_timeout_s,
            billing_row,
            attempt_index,
            response_format,
        )
    except HTTPException as exc:
        raise HTTPException(
            exc.status_code,
            failed_chat_route_detail(route, exc.detail),
            headers=exc.headers,
        ) from exc
    except RECOVERABLE_ERRORS as exc:
        raise HTTPException(502, failed_chat_route_detail(route, str(exc))) from exc


def failed_chat_route_detail(route: ChatRouteSnapshot, detail: Any) -> dict[str, Any]:
    """Keep existing error/reconciliation fields without serializing credentials."""
    fields = {"message", "error", "code", "recovery", "request_id", "hold_no", "status"}
    payload = (
        {key: value for key, value in detail.items() if key in fields}
        if isinstance(detail, dict)
        else {"message": str(detail)}
    )
    message = str(payload.get("message") or payload.get("error") or "模型调用失败")
    for name in ("message", "error"):
        value = str(payload.get(name) or message)
        for private in (route.api_key, route.base_url):
            if private:
                value = value.replace(private, "[REDACTED]")
        payload[name] = value
    return {**payload, **route.public_metadata(), "route_state": "failed"}


async def _execute_billed_chat(
    request: Request,
    db: Session,
    user: User,
    route: ChatRouteSnapshot,
    messages: list[dict[str, Any]],
    max_tokens: Optional[int],
    conversation_id: Optional[int],
    upstream_timeout_s: Optional[float] = None,
    billing_row: LlmClientRequest | None = None,
    attempt_index: int = 0,
    response_format: dict[str, Any] | None = None,
) -> dict[str, Any]:
    provider, model = route.provider, route.model
    api_key, key_source = route.api_key, route.key_source
    is_byok = key_source == "user_override"
    base = route.base_url if provider in OAI_COMPAT_OPENAI_STYLE_PROVIDERS else None
    if response_format is not None and (
        provider not in OAI_COMPAT_OPENAI_STYLE_PROVIDERS
        or (provider == "minimax" and is_minimax_token_plan_key(api_key))
    ):
        raise HTTPException(422, "当前供应商协议不支持原生 response_format，未发起模型调用")
    if not messages:
        raise HTTPException(400, "messages 不能为空")
    size_error = validate_multimodal_payload_size(messages)
    if size_error:
        raise HTTPException(400, size_error)
    if (
        messages_use_openai_multipart_content(messages)
        and provider not in OAI_COMPAT_OPENAI_STYLE_PROVIDERS
    ):
        raise HTTPException(
            400,
            "多模态消息仅支持 OpenAI 兼容供应商（含 SiliconFlow、DashScope 等 chat/completions 网关）；"
            "请更换 provider 或改发纯文本。",
        )
    from modstore_server.llm_operation_routes import (
        enforce_vision_operation,
        model_runtime_messages,
        personal_provider_quota,
    )

    await enforce_vision_operation(user.id, route, messages, session=db)
    model = model.strip()
    if getattr(request.state, "llm_pat_user_id", None) is not None:
        await assert_llm_chat_allowed(db, int(user.id), provider, model, is_byok=is_byok)
    request_id = (
        f"{ledger.attempt_request_id(int(user.id), billing_row.client_request_id, billing_row.attempts)}-{attempt_index}"
        if billing_row is not None
        else new_request_id()
    )
    enforce_risk_limits(db, user.id, provider, model, messages, request)
    wallet = (
        JavaWalletClient(request=request, verify_receipt=True)
        if billing_row is not None
        else JavaWalletClient(request=request)
    )
    # Provider billing can be uncertain even when the platform wallet is not
    # involved. Use the same request ownership as the streaming/Responses path.
    journaled = billing_row is not None
    auth = authorization_header(request)
    upstream_messages = model_runtime_messages(route, messages, max_tokens)
    if is_byok:
        if getattr(request.state, "llm_pat_user_id", None) is not None:
            wallet.validate_pat(authorization_header(request))
        hold = WalletHold(hold_no=f"byok-{request_id}", amount=Decimal("0"), enabled=False)
        if journaled:
            ledger.mark_settling(db, billing_row)
    else:
        preauth_amount = estimate_preauthorization(
            db, provider, model, upstream_messages, max_tokens
        )
        if journaled and billing_row is not None:
            ledger.mark_settling(db, billing_row)
        try:
            hold = await wallet.preauthorize(
                authorization_header(request),
                preauth_amount,
                provider,
                model,
                request_id,
            )
        except HTTPException as exc:
            if journaled and billing_row is not None:
                if exc.status_code in {400, 401, 402, 403, 422, 429}:
                    ledger.confirmed_no_charge(db, billing_row)
                else:
                    raise HTTPException(
                        409,
                        {
                            "message": "模型预授权状态待核对",
                            "request_id": request_id,
                        },
                    ) from exc
            elif (
                getattr(request.state, "llm_pat_user_id", None) is not None
                and exc.status_code >= 500
            ):
                raise HTTPException(
                    409,
                    {
                        "message": "模型预授权状态待核对",
                        "request_id": request_id,
                    },
                ) from exc
            raise
    charge = Decimal("0")
    upstream_started = False
    definite_rejection = False
    settlement_started = False
    try:
        remaining_percent = await personal_provider_quota(route)
        upstream_started = True
        result = await chat_dispatch(
            provider,
            api_key=api_key,
            base_url=base,
            model=model,
            messages=model_runtime_messages(
                route, messages, max_tokens, hold, remaining_percent=remaining_percent
            ),
            max_tokens=max_tokens,
            response_format=response_format,
            forbid_reasoning_fallback=True,
            total_timeout_s=upstream_timeout_s,
        )
        if not result.get("ok"):
            error = result.get("error") or "upstream error"
            status = result.get("status")
            try:
                status_code = int(status) if status is not None else None
            except (TypeError, ValueError):
                status_code = None
            definite_rejection = status_code in {400, 401, 402, 403, 404, 422, 429}
            save_failure_log(
                db,
                user_id=user.id,
                provider=provider,
                model=model,
                error=str(error),
                hold_no=hold.hold_no,
            )
            if journaled and billing_row is not None and definite_rejection:
                await wallet.release(auth, hold, "model provider rejected request", request_id)
                ledger.confirmed_no_charge(db, billing_row)
            raise HTTPException(status_code or 502, str(error))
        content = result.get("content", "")
        usage = usage_from_response(result.get("usage") or {}, messages, content)
        pricing = None
        if not is_byok:
            if journaled:
                charge, pricing = rate_usage(db, provider, model, usage)
            else:
                charge = calculate_charge(db, provider, model, usage)
        receipt = {
            "ok": True,
            "content": content,
            "finish_reason": result.get("finish_reason"),
            "conversation_id": conversation_id,
            "usage": usage.__dict__,
            "usage_details": reported_token_dimensions(result.get("usage")),
            "charge_amount": float(charge),
            "pricing": pricing,
            "hold_no": hold.hold_no,
            **route.public_metadata(),
            "route_state": "completed",
            "operation": "chat",
            "billed": not is_byok,
            "request_id": request_id,
        }
        if journaled and billing_row is not None:
            receipt["_history"] = [
                {
                    "role": message.get("role"),
                    "content": redact_message_content_for_storage(message.get("content")),
                }
                for message in messages
                if message.get("role") in {"user", "assistant", "system"}
            ]
            ledger.prepare_settlement(db, billing_row, receipt)
        if not is_byok:
            settlement_started = hold.enabled
            await wallet.settle(auth, hold, charge, request_id)
        if journaled and billing_row is not None:
            return complete_receipt(db, billing_row, receipt, save_chat=save_success_log)
        receipt["conversation_id"] = save_success_log(
            db,
            user_id=user.id,
            provider=provider,
            model=model,
            messages=messages,
            content=content,
            usage=usage,
            charge=charge,
            hold_no=hold.hold_no,
            conversation_id=conversation_id,
        )
        return receipt
    except HTTPException as exc:
        if journaled and billing_row is not None:
            if billing_row.state == "processing":
                raise
            if settlement_started:
                db.rollback()
                recovered = await recover_receipt(
                    db,
                    int(user.id),
                    billing_row.client_request_id,
                    auth,
                    operation="chat",
                    request=request,
                )
                if recovered is not None:
                    return recovered
        if (
            settlement_started
            or journaled
            or (
                upstream_started
                and (
                    not definite_rejection
                    or getattr(request.state, "llm_pat_user_id", None) is not None
                )
            )
        ):
            logger.error(
                "LLM settlement needs reconciliation request_id=%s hold=%s",
                request_id,
                hold.hold_no,
            )
            raise HTTPException(
                409,
                {
                    "message": "模型请求已发送，计费状态待核对",
                    "error": str(exc.detail),
                    "request_id": request_id,
                    "hold_no": hold.hold_no,
                },
            ) from exc
        try:
            await wallet.release(authorization_header(request), hold, str(exc.detail), request_id)
        except RECOVERABLE_ERRORS:
            logger.exception("failed to release LLM wallet hold")
        raise
    except RECOVERABLE_ERRORS as exc:
        if journaled and billing_row is not None:
            if billing_row.state == "processing":
                raise
            if settlement_started:
                db.rollback()
                recovered = await recover_receipt(
                    db,
                    int(user.id),
                    billing_row.client_request_id,
                    auth,
                    operation="chat",
                    request=request,
                )
                if recovered is not None:
                    return recovered
        if settlement_started or journaled or (upstream_started and not definite_rejection):
            logger.error(
                "LLM settlement needs reconciliation request_id=%s hold=%s",
                request_id,
                hold.hold_no,
            )
            raise HTTPException(
                409,
                {
                    "message": "模型请求已发送，计费状态待核对",
                    "request_id": request_id,
                    "hold_no": hold.hold_no,
                },
            ) from exc
        try:
            save_failure_log(
                db,
                user_id=user.id,
                provider=provider,
                model=model,
                error=str(exc),
                hold_no=hold.hold_no,
            )
            await wallet.release(authorization_header(request), hold, str(exc), request_id)
        except RECOVERABLE_ERRORS:
            logger.exception("failed to release LLM wallet hold after unexpected error")
        raise

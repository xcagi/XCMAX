# mypy: disable-error-code="assignment"
"""配额检查与消耗工具。"""

from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Optional, cast

from fastapi import HTTPException

from modstore_server.eventing import new_event
from modstore_server.eventing.global_bus import neuro_bus
from modstore_server.models import Quota


def _month_reset() -> datetime:
    now = datetime.now(UTC)
    return now + timedelta(days=30)


def _as_utc_aware(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt


def get_quota(session, user_id: int, quota_type: str) -> Optional[Quota]:
    row = (
        session.query(Quota)
        .filter(Quota.user_id == user_id, Quota.quota_type == quota_type)
        .first()
    )
    reset_at = _as_utc_aware(row.reset_at) if row else None
    if row and reset_at and reset_at <= datetime.now(UTC):
        row.used = 0
        row.reset_at = _month_reset()
        session.add(row)
        session.commit()
    return cast(Optional[Quota], row)


def require_quota(session, user_id: int, quota_type: str, amount: int = 1) -> Quota:
    row = get_quota(session, user_id, quota_type)
    if not row:
        raise HTTPException(403, f"缺少配额: {quota_type}")
    if row.total >= 0 and row.used + amount > row.total:
        raise HTTPException(403, f"配额不足: {quota_type}")
    return row


def _money(value: Decimal | float | int | str) -> Decimal:
    return Decimal(str(value or "0")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def require_llm_credit(session, user_id: int, amount: int = 1) -> str:
    """LLM 准入：钱包余额足够即可。

    计次配额 ``llm_calls`` 已退役。按 token 计费优先使用有效会员周期赠额，再使用原钱包。
    ``PAYMENT_BACKEND=java``
    时由 Java 钱包(HTTP 用户请求带登录态)结算，这里放行。
    """
    min_charge = _money(os.environ.get("COSER_DEFAULT_MIN_CHARGE", "0.02"))
    if (os.environ.get("PAYMENT_BACKEND") or "").strip().lower() == "java":
        return "java_wallet"
    from modstore_server.membership_wallet import preview_balances

    available = preview_balances(session, user_id)["ai_available"]
    if available >= min_charge:
        return "wallet"
    raise HTTPException(402, f"余额不足，需要 ¥{min_charge}，当前 ¥{available}")


def consume_llm_credit(
    session,
    user_id: int,
    amount: int = 1,
    *,
    charge: Decimal | float | int | str | None = None,
    request_id: str | None = None,
) -> str:
    """按 token 计算的 ¥ 金额从钱包扣费（计次配额已退役，统一钱包计费）。

    ``charge`` 为按 token 算出的 ¥ 金额（``llm_billing.calculate_charge``）；缺省或低于
    ``COSER_DEFAULT_MIN_CHARGE`` 时按最低收。``PAYMENT_BACKEND=java`` 时交由 Java 钱包结算。
    """
    min_charge = _money(os.environ.get("COSER_DEFAULT_MIN_CHARGE", "0.02"))
    amount_yuan = _money(charge) if charge is not None else min_charge
    if amount_yuan < min_charge:
        amount_yuan = min_charge
    if (os.environ.get("PAYMENT_BACKEND") or "").strip().lower() == "java":
        return "java_wallet"
    from modstore_server.membership_wallet import charge_ai

    try:
        charge_ai(session, user_id, amount_yuan, request_id=request_id)
    except ValueError as exc:
        raise HTTPException(402 if "insufficient" in str(exc) else 409, str(exc)) from exc
    session.commit()
    return "wallet"


def consume_quota(session, user_id: int, quota_type: str, amount: int = 1) -> Quota:
    row = require_quota(session, user_id, quota_type, amount)
    row.used += amount
    if not row.reset_at:
        row.reset_at = _month_reset()
    session.add(row)
    session.commit()
    if quota_type.startswith("llm") or quota_type in {"tokens", "llm_tokens"}:
        neuro_bus.publish(
            new_event(
                "llm.quota_consumed",
                producer="quota",
                subject_id=str(user_id),
                payload={
                    "user_id": user_id,
                    "quota_type": quota_type,
                    "amount": amount,
                    "used": row.used,
                    "total": row.total,
                },
            )
        )
    return row

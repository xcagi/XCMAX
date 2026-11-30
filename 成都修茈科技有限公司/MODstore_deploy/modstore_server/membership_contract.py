"""Versioned membership terms on the existing order/entitlement ledger.

No SKU is enabled here. Empty template/order metadata retains its original
contract; only server-owned, explicitly approved terms select this version.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy.orm import Session

from modstore_server.account_license_plans import is_account_license_plan_id
from modstore_server.models import Entitlement, PlanTemplate, User, UserPlan

VERSION = "xcagi.membership.v1"


def utc_naive(value: datetime) -> datetime:
    return value.astimezone(UTC).replace(tzinfo=None) if value.tzinfo else value


def cents(value: Any) -> int:
    amount = Decimal(str(value))
    if (
        not amount.is_finite()
        or amount < 0
        or amount != amount.quantize(Decimal("0.01"))
    ):
        raise ValueError("invalid membership amount")
    return int(amount * 100)


def read_contract(raw: str | dict | None) -> dict[str, Any] | None:
    if raw is None or raw == "" or raw == {}:
        return None
    try:
        value = json.loads(raw) if isinstance(raw, str) else dict(raw)
    except (ValueError, TypeError) as exc:
        raise ValueError("invalid membership contract") from exc
    if not isinstance(value, dict):
        raise ValueError("invalid membership contract")
    if (
        value.get("version") != VERSION
        or value.get("approved") is not True
        or not isinstance(value.get("approval_ref"), str)
        or not 1 <= len(value["approval_ref"].strip()) <= 128
        or type(value.get("level")) is not int
        or not 2 <= value["level"] <= 6
        or type(value.get("monthly_price_cents")) is not int
        or not 0 < value["monthly_price_cents"] <= 999999999999
        or value.get("period_days") != 30
        or value.get("allowance_multiplier") != 2
    ):
        raise ValueError("membership contract is unapproved or unsupported")
    return value


def lock_account(session: Session, user_id: int) -> None:
    # UPDATE also serializes SQLite writers; SELECT FOR UPDATE alone does not.
    # Do not flush a caller's pending wallet mutation before taking the owner lock.
    with session.no_autoflush:
        count = (
            session.query(User)
            .filter(User.id == user_id)
            .update({User.account_state: User.account_state}, synchronize_session=False)
        )
    if count != 1:
        raise ValueError("membership owner missing")


def periods(session: Session, user_id: int, now: datetime) -> list[UserPlan]:
    now = utc_naive(now)
    return [
        row
        for row in session.query(UserPlan)
        .filter_by(user_id=user_id, is_active=True)
        .order_by(UserPlan.started_at, UserPlan.id)
        .all()
        if not is_account_license_plan_id(row.plan_id)
        and (row.expires_at is None or utc_naive(row.expires_at) > now)
    ]


def quote_membership(
    session: Session, user_id: int, plan: PlanTemplate, *, now: datetime | None = None
) -> dict[str, Any] | None:
    contract = read_contract(plan.membership_contract_json)
    if contract is None:
        return None
    if (
        is_account_license_plan_id(plan.id)
        or cents(plan.price) != contract["monthly_price_cents"]
    ):
        raise ValueError("membership contract does not match catalog price")
    at = utc_naive(now or datetime.now(UTC))
    current = periods(session, user_id, at)
    action, amount, previous = "purchase", contract["monthly_price_cents"], ""
    if current:
        old = read_contract(current[0].membership_contract_json)
        if old is None:
            raise ValueError("legacy membership migration requires reviewed settlement")
        if any(read_contract(row.membership_contract_json) is None for row in current):
            raise ValueError("mixed membership contracts require reconciliation")
        if contract["level"] < old["level"]:
            raise ValueError("active membership cannot be downgraded")
        if contract["level"] == old["level"]:
            if any(row.plan_id != plan.id for row in current):
                raise ValueError(
                    "same-level plan replacement requires reviewed settlement"
                )
            action = "renew"
        else:
            if len(current) != 1 or utc_naive(current[0].started_at) > at:
                raise ValueError(
                    "prepaid membership upgrade requires reviewed settlement"
                )
            action, previous = "upgrade", current[0].source_order_id
            amount -= old["monthly_price_cents"]
            if not previous or amount <= 0:
                raise ValueError(
                    "membership upgrade price requires reviewed settlement"
                )
    return {
        **contract,
        "user_id": user_id,
        "plan_id": plan.id,
        "action": action,
        "charged_cents": amount,
        "previous_order_id": previous,
    }


def activate_membership(
    session: Session,
    *,
    user_id: int,
    plan_id: str,
    order_no: str,
    amount: Any,
    snapshot: dict[str, Any],
    now: datetime,
) -> UserPlan:
    contract = read_contract(snapshot)
    if (
        contract is None
        or contract.get("user_id") != user_id
        or contract.get("plan_id") != plan_id
        or type(contract.get("charged_cents")) is not int
        or contract["charged_cents"] != cents(amount)
        or not order_no
        or len(order_no) > 64
    ):
        raise ValueError("membership order contract mismatch")
    lock_account(session, user_id)
    prior = session.query(UserPlan).filter_by(source_order_id=order_no).first()
    encoded = json.dumps(contract, sort_keys=True, separators=(",", ":"))
    if prior is not None:
        if prior.user_id != user_id or prior.membership_contract_json != encoded:
            raise ValueError("membership order identity conflict")
        return prior
    at = utc_naive(now)
    current = periods(session, user_id, at)
    action = contract.get("action")
    start = at
    if action == "purchase":
        if current or contract["charged_cents"] != contract["monthly_price_cents"]:
            raise ValueError("membership purchase changed; reconciliation required")
    elif action == "renew":
        if contract["charged_cents"] != contract["monthly_price_cents"]:
            raise ValueError("membership renewal amount mismatch")
        for row in current:
            existing = read_contract(row.membership_contract_json)
            if row.plan_id != plan_id or existing is None or row.expires_at is None:
                raise ValueError("membership renewal changed; reconciliation required")
            if existing["level"] != contract["level"]:
                raise ValueError("membership renewal level mismatch")
            start = max(start, utc_naive(row.expires_at))
    elif action == "upgrade":
        if len(current) != 1 or current[0].source_order_id != contract.get(
            "previous_order_id"
        ):
            raise ValueError("membership upgrade changed; reconciliation required")
        old = read_contract(current[0].membership_contract_json)
        if (
            old is None
            or utc_naive(current[0].started_at) > at
            or old["level"] >= contract["level"]
            or contract["charged_cents"]
            != contract["monthly_price_cents"] - old["monthly_price_cents"]
        ):
            raise ValueError("membership upgrade contract mismatch")
        from modstore_server.membership_wallet import revoke_period_allowance

        revoke_period_allowance(
            session, user_id, current[0].source_order_id, at, "upgrade"
        )
        current[0].is_active = False
        session.query(Entitlement).filter_by(
            user_id=user_id,
            source_order_id=current[0].source_order_id,
            entitlement_type="plan",
        ).update({"is_active": False}, synchronize_session=False)
    else:
        raise ValueError("unsupported membership action")
    row = UserPlan(
        user_id=user_id,
        plan_id=plan_id,
        source_order_id=order_no,
        membership_contract_json=encoded,
        started_at=start,
        expires_at=start + timedelta(days=30),
        is_active=True,
        auto_renew=False,
    )
    session.add(row)
    session.add(
        Entitlement(
            user_id=user_id,
            entitlement_type="plan",
            source_order_id=order_no,
            metadata_json=json.dumps(
                {"plan_id": plan_id, "membership_contract": contract}
            ),
            granted_at=at,
            expires_at=row.expires_at,
            is_active=True,
        )
    )
    session.flush()
    from modstore_server.membership_wallet import refresh_period_allowances

    refresh_period_allowances(session, user_id, at)
    return row


def revoke_membership(
    session: Session, user_id: int, order_no: str, now: datetime
) -> bool:
    """Remove only this approved contract's unused grant; never debit cash."""
    lock_account(session, user_id)
    row = (
        session.query(UserPlan)
        .filter_by(user_id=user_id, source_order_id=order_no)
        .first()
    )
    if row is None or read_contract(row.membership_contract_json) is None:
        return False
    from modstore_server.membership_wallet import revoke_period_allowance

    revoke_period_allowance(session, user_id, order_no, now, "refund")
    row.is_active = False
    session.query(Entitlement).filter_by(
        user_id=user_id, source_order_id=order_no
    ).update({"is_active": False}, synchronize_session=False)
    return True


def membership_rights(
    session: Session, user_id: int, row: UserPlan | None, *, now: datetime | None = None
) -> dict:
    """Authenticated projection, checked against the original entitlement."""
    result = dict(
        subscription_level=None,
        contract_version=None,
        owner_user_id=user_id,
        authorization_status="none" if row is None else "legacy",
        source_order_id=None,
        valid_from=None,
        valid_until=None,
    )
    if row is None or not row.membership_contract_json:
        return result
    result["authorization_status"] = "unverified"
    try:
        contract = read_contract(row.membership_contract_json)
    except ValueError:
        return result
    at = utc_naive(now or datetime.now(UTC))
    if (
        contract is None
        or row.user_id != user_id
        or not row.is_active
        or contract.get("user_id") != user_id
        or contract.get("plan_id") != row.plan_id
        or not row.source_order_id
        or row.started_at is None
        or row.expires_at is None
        or not utc_naive(row.started_at) <= at < utc_naive(row.expires_at)
    ):
        return result
    entitlement = (
        session.query(Entitlement)
        .filter_by(
            user_id=user_id,
            source_order_id=row.source_order_id,
            entitlement_type="plan",
            is_active=True,
        )
        .first()
    )
    if (
        entitlement is None
        or entitlement.expires_at is None
        or utc_naive(entitlement.expires_at) <= at
    ):
        return result
    try:
        saved = json.loads(entitlement.metadata_json or "{}")
    except (ValueError, TypeError):
        return result
    if (
        not isinstance(saved, dict)
        or saved.get("membership_contract") != contract
        or saved.get("plan_id") != row.plan_id
    ):
        return result
    result.update(
        subscription_level=contract["level"],
        contract_version=VERSION,
        authorization_status="active",
        source_order_id=row.source_order_id,
        valid_from=utc_naive(row.started_at).isoformat() + "Z",
        valid_until=utc_naive(row.expires_at).isoformat() + "Z",
    )
    return result

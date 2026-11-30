"""Source allocation for approved membership credits in the existing wallet ledger.

Wallet.balance remains permanent/legacy money. Membership grant transactions
form expiring lots; allocation receipts let refunds restore the original source.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy.orm import Session

from modstore_server.membership_contract import (
    cents,
    lock_account,
    read_contract,
    utc_naive,
)
from modstore_server.models import Transaction, UserPlan, Wallet

ZERO = Decimal("0.00")


def _amount(value: Any) -> Decimal:
    return Decimal(cents(value)) / 100


def _wallet(session: Session, user_id: int) -> Wallet:
    lock_account(session, user_id)
    row = (
        session.query(Wallet)
        .filter_by(user_id=user_id)
        .with_for_update()
        .populate_existing()
        .first()
    )
    if row is None:
        row = Wallet(user_id=user_id, balance=ZERO)
        session.add(row)
        session.flush()
    return row


def _find(session: Session, user_id: int, key: str) -> Transaction | None:
    return (
        session.query(Transaction)
        .filter_by(user_id=user_id, idempotency_key=key)
        .first()
    )


def _grant_key(user_id: int, order_no: str) -> str:
    return f"member:grant:{user_id}:{order_no}"


def _close_grant(
    session: Session, grant: Transaction, at: datetime, reason: str
) -> None:
    key = f"member:close:{grant.id}"
    if _find(session, grant.user_id, key) is not None:
        return
    remaining = _amount(grant.remaining_amount or ZERO)
    grant.remaining_amount = ZERO
    # Closing the lot prevents an in-flight hold release from reviving it.
    grant.expires_at = min(utc_naive(grant.expires_at), at) if grant.expires_at else at
    session.add(
        Transaction(
            user_id=grant.user_id,
            amount=-remaining,
            txn_type="membership_" + reason,
            credit_source="membership",
            idempotency_key=key,
            status="completed",
            description="Unused membership allowance closed",
            allocation_json=json.dumps({"grant_id": grant.id, "reason": reason}),
            created_at=at,
        )
    )


def refresh_period_allowances(
    session: Session, user_id: int, now: datetime | None = None
) -> None:
    at = utc_naive(now or datetime.now(UTC))
    lock_account(session, user_id)
    grants = (
        session.query(Transaction)
        .filter_by(
            user_id=user_id, txn_type="membership_allowance", credit_source="membership"
        )
        .all()
    )
    active = session.query(UserPlan).filter_by(user_id=user_id, is_active=True).all()
    sources = {row.source_order_id for row in active if row.membership_contract_json}
    for grant in grants:
        evidence = json.loads(grant.allocation_json)
        if evidence.get("source_order_id") not in sources:
            _close_grant(session, grant, at, "revoke")
        elif grant.expires_at is None or utc_naive(grant.expires_at) <= at:
            _close_grant(session, grant, at, "expiry")
    for row in active:
        if not row.membership_contract_json:
            continue
        contract = read_contract(row.membership_contract_json)
        if contract and (
            contract.get("user_id") != user_id or contract.get("plan_id") != row.plan_id
        ):
            raise ValueError("membership period owner or plan mismatch")
        if (
            contract is None
            or not row.source_order_id
            or row.started_at is None
            or row.expires_at is None
            or utc_naive(row.started_at) > at
            or utc_naive(row.expires_at) <= at
        ):
            continue
        key = _grant_key(user_id, row.source_order_id)
        amount = Decimal(contract["monthly_price_cents"] * 2) / 100
        existing = _find(session, user_id, key)
        if existing is not None:
            if (
                existing.txn_type != "membership_allowance"
                or existing.credit_source != "membership"
                or existing.amount != amount
            ):
                raise ValueError("membership allowance identity conflict")
            continue
        session.add(
            Transaction(
                user_id=user_id,
                amount=amount,
                remaining_amount=amount,
                txn_type="membership_allowance",
                credit_source="membership",
                expires_at=utc_naive(row.expires_at),
                idempotency_key=key,
                description="Approved membership period AI allowance",
                status="completed",
                allocation_json=json.dumps(
                    {"source_order_id": row.source_order_id, "contract": contract}
                ),
                created_at=at,
            )
        )
    session.flush()


def revoke_period_allowance(
    session: Session, user_id: int, order_no: str, now: datetime, reason: str
) -> None:
    if reason not in {"upgrade", "refund"}:
        raise ValueError("invalid membership revocation")
    lock_account(session, user_id)
    grant = _find(session, user_id, _grant_key(user_id, order_no))
    if grant is not None:
        _close_grant(session, grant, utc_naive(now), reason)


def _available_grants(
    session: Session, user_id: int, at: datetime
) -> list[Transaction]:
    return (
        session.query(Transaction)
        .filter(
            Transaction.user_id == user_id,
            Transaction.txn_type == "membership_allowance",
            Transaction.credit_source == "membership",
            Transaction.expires_at > at,
            Transaction.remaining_amount > 0,
        )
        .order_by(Transaction.expires_at, Transaction.id)
        .all()
    )


def balances(
    session: Session, user_id: int, now: datetime | None = None
) -> dict[str, Decimal]:
    at = utc_naive(now or datetime.now(UTC))
    wallet = _wallet(session, user_id)
    refresh_period_allowances(session, user_id, at)
    allowance = sum(
        (_amount(g.remaining_amount) for g in _available_grants(session, user_id, at)),
        ZERO,
    )
    cash = _amount(wallet.balance or ZERO)
    return {"cash": cash, "membership": allowance, "ai_available": cash + allowance}


def preview_balances(
    session: Session, user_id: int, now: datetime | None = None
) -> dict[str, Decimal]:
    """Advisory admission only: no grant, flush, write lock or transaction boundary.

    The model call may outlive this read. Settlement must re-read and lock the
    wallet through charge_ai, including balances changed by older wallet routes.
    """
    at = utc_naive(now or datetime.now(UTC))
    allowance = ZERO
    with session.no_autoflush:
        cash = _amount(
            session.query(Wallet.balance).filter_by(user_id=user_id).scalar() or ZERO
        )
        rows = (
            session.query(
                UserPlan.plan_id,
                UserPlan.source_order_id,
                UserPlan.membership_contract_json,
                UserPlan.started_at,
                UserPlan.expires_at,
            )
            .filter_by(user_id=user_id, is_active=True)
            .all()
        )
        for row in rows:
            if not row.membership_contract_json:
                continue
            contract = read_contract(row.membership_contract_json)
            if (
                contract is None
                or contract.get("user_id") != user_id
                or contract.get("plan_id") != row.plan_id
            ):
                raise ValueError("membership period owner or plan mismatch")
            if (
                not row.source_order_id
                or row.started_at is None
                or row.expires_at is None
                or not utc_naive(row.started_at) <= at < utc_naive(row.expires_at)
            ):
                continue
            amount = Decimal(contract["monthly_price_cents"] * 2) / 100
            grant = (
                session.query(
                    Transaction.txn_type,
                    Transaction.credit_source,
                    Transaction.amount,
                    Transaction.remaining_amount,
                    Transaction.expires_at,
                )
                .filter_by(
                    user_id=user_id,
                    idempotency_key=_grant_key(user_id, row.source_order_id),
                )
                .first()
            )
            if grant is None:
                allowance += amount
            elif (
                grant.txn_type != "membership_allowance"
                or grant.credit_source != "membership"
                or grant.amount != amount
            ):
                raise ValueError("membership allowance identity conflict")
            elif grant.expires_at is not None and utc_naive(grant.expires_at) > at:
                allowance += _amount(grant.remaining_amount or ZERO)
    return {"cash": cash, "membership": allowance, "ai_available": cash + allowance}


def charge_ai(
    session: Session,
    user_id: int,
    amount: Any,
    *,
    request_id: str | None = None,
    now: datetime | None = None,
) -> Transaction:
    at = utc_naive(now or datetime.now(UTC))
    value = _amount(amount)
    if value <= 0:
        raise ValueError("AI charge must be positive")
    token = request_id or uuid.uuid4().hex
    if not isinstance(token, str) or not 1 <= len(token) <= 80:
        raise ValueError("invalid AI charge identity")
    key = f"member:charge:{user_id}:{token}"
    wallet = _wallet(session, user_id)
    existing = _find(session, user_id, key)
    if existing is not None:
        if existing.amount != -value or existing.txn_type != "llm_wallet_charge":
            raise ValueError("AI charge identity conflict")
        return existing
    available = balances(session, user_id, at)
    if available["ai_available"] < value:
        raise ValueError("insufficient AI credit")
    outstanding, allocations = value, []
    for grant in _available_grants(session, user_id, at):
        take = min(outstanding, _amount(grant.remaining_amount))
        if not take:
            break
        grant.remaining_amount -= take
        allocations.append({"id": grant.id, "amount": str(take)})
        outstanding -= take
    wallet.balance = _amount(wallet.balance or ZERO) - outstanding
    wallet.updated_at = at
    receipt = Transaction(
        user_id=user_id,
        amount=-value,
        remaining_amount=value,
        txn_type="llm_wallet_charge",
        credit_source="mixed",
        status="completed",
        idempotency_key=key,
        description="AI consumption by original funding source",
        allocation_json=json.dumps({"cash": str(outstanding), "grants": allocations}),
        created_at=at,
    )
    session.add(receipt)
    session.flush()
    return receipt


def refund_ai(
    session: Session,
    user_id: int,
    debit_id: int,
    amount: Any,
    *,
    request_id: str,
    now: datetime | None = None,
) -> Transaction:
    """Release unused reservation to its original lot, never convert it to cash."""
    at, value = utc_naive(now or datetime.now(UTC)), _amount(amount)
    if value <= 0 or not isinstance(request_id, str) or not 1 <= len(request_id) <= 80:
        raise ValueError("invalid AI release")
    wallet = _wallet(session, user_id)
    refresh_period_allowances(session, user_id, at)
    key = f"member:release:{user_id}:{request_id}"
    existing = _find(session, user_id, key)
    if existing is not None:
        saved = json.loads(existing.allocation_json)
        if existing.amount != value or saved.get("debit_id") != debit_id:
            raise ValueError("AI release identity conflict")
        return existing
    debit = session.get(Transaction, debit_id)
    if (
        debit is None
        or debit.user_id != user_id
        or debit.txn_type != "llm_wallet_charge"
        or debit.credit_source != "mixed"
        or debit.remaining_amount is None
        or _amount(debit.remaining_amount) < value
    ):
        raise ValueError("AI release does not match the original allocation")
    source = json.loads(debit.allocation_json)
    # Cash was spent last: refund it first, leaving expiring credits consumed first.
    pieces = [{"id": None, "amount": source["cash"]}, *reversed(source["grants"])]
    skip, left, lost, restored = -debit.amount - debit.remaining_amount, value, ZERO, []
    for piece in pieces:
        eligible = _amount(piece["amount"])
        ignored = min(skip, eligible)
        skip -= ignored
        take = min(left, eligible - ignored)
        if take <= 0:
            continue
        if piece["id"] is None:
            wallet.balance = _amount(wallet.balance or ZERO) + take
        else:
            grant = session.get(Transaction, piece["id"])
            if (
                grant is None
                or grant.user_id != user_id
                or grant.expires_at is None
                or grant.txn_type != "membership_allowance"
                or grant.credit_source != "membership"
            ):
                raise ValueError("AI allocation source missing")
            if utc_naive(grant.expires_at) > at:
                restored_amount = _amount(grant.remaining_amount or ZERO) + take
                if restored_amount > grant.amount:
                    raise ValueError("AI release exceeds original grant")
                grant.remaining_amount = restored_amount
            else:
                lost += take
        restored.append({"id": piece["id"], "amount": str(take)})
        left -= take
    if left:
        raise ValueError("AI allocation does not reconcile")
    debit.remaining_amount -= value
    receipt = Transaction(
        user_id=user_id,
        amount=value,
        txn_type="llm_wallet_release",
        credit_source="mixed",
        idempotency_key=key,
        status="completed",
        created_at=at,
        description="AI release to original source; expired allowance is not cash",
        allocation_json=json.dumps(
            {"debit_id": debit_id, "restored": restored, "expired": str(lost)}
        ),
    )
    session.add(receipt)
    session.flush()
    return receipt

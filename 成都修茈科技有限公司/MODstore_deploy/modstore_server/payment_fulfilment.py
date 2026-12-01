# mypy: disable-error-code="arg-type, assignment"
"""按订单类型拆分的履约策略（item / plan / wallet）。

原 ``api.payment_routes._fulfill_paid_order`` 是 280+ 行的单函数，混杂了：

- 选订单类型 + 决定 description / txn_type
- 幂等检查（按类型用不同表 / 字段）
- 真正的履约写入（Purchase / Entitlement / UserPlan / Quota / Wallet / Transaction）
- 共享的 XP 入账 + 事件发布 + 自动部署

本模块把"按类型差异化的部分"抽成 :class:`_FulfilStrategy` 子类，
共享的部分留在 ``api.payment_routes._fulfill_paid_order`` 主函数里。三类策略与原
分支行为严格一一对应，便于回归（见 ``tests/test_payment_*``）。
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from modstore_server.account_license_plans import (
    account_license_plan,
    account_license_priority,
    is_account_license_plan_id,
)
from modstore_server.models import (
    AuthorEarning,
    CatalogItem,
    Entitlement,
    PaymentFulfilmentReceipt,
    PlanTemplate,
    Purchase,
    Quota,
    Transaction,
    User,
    UserMod,
    UserPlan,
    Wallet,
)
from modstore_server.operational_errors import BOUNDARY_ERRORS
from modstore_server.payment_common import _plan_quotas

_PLATFORM_FEE_RATE: float = float(os.environ.get("PLATFORM_FEE_RATE", "0.30"))

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------- context


@dataclass
class FulfilContext:
    """所有履约策略需要的最小信息（只读）。"""

    out_trade_no: str
    user_id: int
    total_amount: float
    item_id: int
    plan_id: str
    kind: str
    order: dict[str, Any]


# ---------------------------------------------------------------- base


class FulfilStrategy(ABC):
    """履约策略接口。子类只关注"按类型不同的部分"。"""

    @property
    @abstractmethod
    def name(self) -> str:
        """策略名（用于日志）。"""

    @abstractmethod
    def description_and_txn_type(self, ctx: FulfilContext) -> tuple[str, str]:
        """返回 ``(description, txn_type)``——用于 Transaction 行 / 日志。"""

    @abstractmethod
    def is_already_fulfilled(self, session: Session, ctx: FulfilContext) -> bool:
        """幂等检查：是否已经发放过权益（避免重复回调时双发）。"""

    @abstractmethod
    def fulfill(
        self,
        session: Session,
        ctx: FulfilContext,
        *,
        now: datetime,
        description: str,
        txn_type: str,
    ) -> None:
        """真正的履约写入。调用方负责 commit + 标记 fulfilled。"""


# ---------------------------------------------------------------- item


class ItemFulfilStrategy(FulfilStrategy):
    """商品购买：写 Purchase + Entitlement，员工类商品额外加 employee_count 配额。"""

    name = "item"

    def description_and_txn_type(self, ctx: FulfilContext) -> tuple[str, str]:
        return f"商品购买 ({ctx.out_trade_no})", "item_purchase"

    def is_already_fulfilled(self, session: Session, ctx: FulfilContext) -> bool:
        return (
            session.query(Entitlement)
            .filter(
                Entitlement.source_order_id == ctx.out_trade_no,
                Entitlement.user_id == ctx.user_id,
                Entitlement.catalog_id == ctx.item_id,
            )
            .first()
            is not None
        )

    def fulfill(
        self,
        session: Session,
        ctx: FulfilContext,
        *,
        now: datetime,
        description: str,
        txn_type: str,
    ) -> None:
        item = session.query(CatalogItem).filter(CatalogItem.id == ctx.item_id).first()
        if not item:
            raise ValueError("payment catalog item no longer exists")
        exists = (
            session.query(Purchase)
            .filter(Purchase.user_id == ctx.user_id, Purchase.catalog_id == ctx.item_id)
            .first()
        )
        if not exists:
            session.add(
                Purchase(
                    user_id=ctx.user_id,
                    catalog_id=ctx.item_id,
                    amount=ctx.total_amount,
                )
            )
        ent_type = "employee" if (item.artifact or "") == "employee_pack" else "mod"
        session.add(
            Entitlement(
                user_id=ctx.user_id,
                catalog_id=ctx.item_id,
                entitlement_type=ent_type,
                source_order_id=ctx.out_trade_no,
                metadata_json='{"source":"payment"}',
                granted_at=now,
                is_active=True,
            )
        )
        # Desktop entitlement SSOT reads user_mods (not Entitlement table).
        # Bridge payment → entitled-mod-ids so install/catalog sync works.
        mod_id = str(getattr(item, "pkg_id", "") or "").strip()
        if mod_id:
            already_um = (
                session.query(UserMod)
                .filter(UserMod.user_id == ctx.user_id, UserMod.mod_id == mod_id)
                .first()
            )
            if not already_um:
                session.add(UserMod(user_id=ctx.user_id, mod_id=mod_id))
        if ent_type == "employee":
            q = (
                session.query(Quota)
                .filter(Quota.user_id == ctx.user_id, Quota.quota_type == "employee_count")
                .first()
            )
            if not q:
                q = Quota(user_id=ctx.user_id, quota_type="employee_count", total=1, used=0)
            else:
                q.total = int(q.total or 0) + 1
            session.add(q)

        # 写入作者分润记录（仅当商品有关联作者且价格 > 0 时）
        if item.author_id and ctx.total_amount > 0:
            gross = float(ctx.total_amount)
            net = round(gross * (1.0 - _PLATFORM_FEE_RATE), 2)
            already = (
                session.query(AuthorEarning)
                .filter(AuthorEarning.order_id == ctx.out_trade_no)
                .first()
            )
            if not already:
                session.add(
                    AuthorEarning(
                        order_id=ctx.out_trade_no,
                        author_id=item.author_id,
                        item_id=item.id,
                        gross=gross,
                        platform_fee_rate=_PLATFORM_FEE_RATE,
                        net=net,
                        status="pending",
                    )
                )


def credit_plan_allowance(
    session: Session,
    *,
    user_id: int,
    amount: Decimal,
    txn_type: str,
    description: str,
    now: datetime,
    idempotency_key: str = "",
) -> None:
    wallet = session.query(Wallet).filter(Wallet.user_id == user_id).with_for_update().first()
    if wallet is None:
        wallet = Wallet(user_id=user_id, balance=0)
        session.add(wallet)
    wallet.balance = Decimal(wallet.balance or 0) + amount
    wallet.updated_at = now
    session.add(
        Transaction(
            user_id=user_id,
            amount=amount,
            txn_type=txn_type,
            status="completed",
            description=description,
            idempotency_key=idempotency_key,
        )
    )


# ---------------------------------------------------------------- plan


class PlanFulfilStrategy(FulfilStrategy):
    """Fulfil the purchased plan while retaining permanent software grants.

    Only usage memberships receive paid-price wallet credit; software uses
    its explicitly published allowance (zero for permanent licenses).
    """

    name = "plan"

    def description_and_txn_type(self, ctx: FulfilContext) -> tuple[str, str]:
        subject = ctx.order.get("subject", "")
        return f"套餐「{subject}」({ctx.out_trade_no})", "plan_purchase"

    def is_already_fulfilled(self, session: Session, ctx: FulfilContext) -> bool:
        return (
            session.query(Entitlement)
            .filter(
                Entitlement.source_order_id == ctx.out_trade_no,
                Entitlement.entitlement_type == "plan",
                Entitlement.user_id == ctx.user_id,
            )
            .first()
            is not None
        )

    def fulfill(
        self,
        session: Session,
        ctx: FulfilContext,
        *,
        now: datetime,
        description: str,
        txn_type: str,
    ) -> None:
        plan = session.query(PlanTemplate).filter(PlanTemplate.id == ctx.plan_id).first()
        if not plan:
            raise ValueError("payment plan no longer exists")

        user = session.query(User).filter(User.id == ctx.user_id).first()
        if user is None:
            raise ValueError("payment owner no longer exists")

        if ctx.order.get("membership_contract") is not None:
            from modstore_server.membership_contract import activate_membership

            activate_membership(
                session,
                user_id=ctx.user_id,
                plan_id=ctx.plan_id,
                order_no=ctx.out_trade_no,
                amount=ctx.order["total_amount"],
                snapshot=ctx.order["membership_contract"],
                now=now,
            )
            return

        is_license = is_account_license_plan_id(plan.id)
        active_rows = (
            session.query(UserPlan)
            .filter(UserPlan.user_id == ctx.user_id, UserPlan.is_active.is_(True))
            .all()
        )
        for active_row in active_rows:
            if is_account_license_plan_id(active_row.plan_id) is is_license:
                if is_license and account_license_priority(active_row.plan_id)[0] == 2:
                    continue
                active_row.is_active = False
                session.add(active_row)
        license_meta = account_license_plan(plan.id) or {}
        duration_days = int(license_meta.get("duration_days") or 0)
        expires = (
            now + timedelta(days=duration_days)
            if is_license and duration_days > 0
            else (None if is_license else now + timedelta(days=30))
        )
        session.add(
            UserPlan(
                user_id=ctx.user_id,
                plan_id=plan.id,
                started_at=now,
                expires_at=expires,
                is_active=True,
            )
        )
        from modstore_server.account_lifecycle import mark_active_after_plan

        mark_active_after_plan(user, plan_id=plan.id, session=session)
        session.add(
            Entitlement(
                user_id=ctx.user_id,
                catalog_id=None,
                entitlement_type="plan",
                source_order_id=ctx.out_trade_no,
                metadata_json=f'{{"plan_id":"{plan.id}"}}',
                granted_at=now,
                expires_at=expires,
                is_active=True,
            )
        )

        for quota_type, total in _plan_quotas(plan).items():
            row = (
                session.query(Quota)
                .filter(Quota.user_id == ctx.user_id, Quota.quota_type == quota_type)
                .first()
            )
            if not row:
                row = Quota(user_id=ctx.user_id, quota_type=quota_type, total=total, used=0)
            else:
                row.total = total
                row.used = 0
            row.reset_at = now + timedelta(days=30)
            session.add(row)

        # 额度会员按实付价赠送余额；账号授权只按明示 quota_cents 发放。
        try:
            grant_yuan = (
                int(license_meta.get("quota_cents") or 0) // 100
                if is_license
                else int(
                    Decimal(str(ctx.total_amount)).quantize(Decimal(1), rounding=ROUND_HALF_UP)
                )
            )
        except BOUNDARY_ERRORS:
            grant_yuan = int(round(float(ctx.total_amount or 0)))
        if grant_yuan > 0:
            credit_plan_allowance(
                session,
                user_id=ctx.user_id,
                amount=Decimal(grant_yuan),
                txn_type="account_license_quota" if is_license else "plan_membership_tokens",
                description=(
                    f"账号授权随单 AI 额度(元) ({ctx.out_trade_no})"
                    if is_license
                    else f"会员随单：按实付价取整的 LLM 可用余额(元) ({ctx.out_trade_no})"
                ),
                now=now,
            )


# ---------------------------------------------------------------- wallet / recharge


class WalletFulfilStrategy(FulfilStrategy):
    """钱包充值（kind="wallet"）和未分类支付宝入账（fallback）共享同一履约逻辑。"""

    name = "wallet"

    def description_and_txn_type(self, ctx: FulfilContext) -> tuple[str, str]:
        if ctx.kind == "wallet":
            return f"钱包充值 (订单 {ctx.out_trade_no})", "alipay_wallet"
        return f"支付宝入账 ({ctx.out_trade_no})", "alipay_recharge"

    def is_already_fulfilled(self, session: Session, ctx: FulfilContext) -> bool:
        descriptions = (
            f"钱包充值 (订单 {ctx.out_trade_no})",
            f"支付宝入账 ({ctx.out_trade_no})",
        )
        rows = (
            session.query(Transaction)
            .filter(
                Transaction.user_id == ctx.user_id,
                Transaction.description.in_(descriptions),
                Transaction.txn_type.in_(("alipay_wallet", "alipay_recharge")),
                Transaction.status == "completed",
            )
            .all()
        )
        if len(rows) > 1 or (
            rows and Decimal(str(rows[0].amount)) != Decimal(str(ctx.total_amount))
        ):
            raise ValueError("legacy payment ledger requires reconciliation")
        return bool(rows)

    def fulfill(
        self,
        session: Session,
        ctx: FulfilContext,
        *,
        now: datetime,
        description: str,
        txn_type: str,
    ) -> None:
        from decimal import Decimal

        wallet = (
            session.query(Wallet).filter(Wallet.user_id == ctx.user_id).with_for_update().first()
        )
        if not wallet:
            wallet = Wallet(user_id=ctx.user_id, balance=Decimal(0))
            session.add(wallet)
            session.flush()
        amount = Decimal(str(ctx.total_amount))
        wallet.balance += amount
        wallet.updated_at = now
        session.add(
            Transaction(
                user_id=ctx.user_id,
                amount=float(amount),
                txn_type=txn_type,
                status="completed",
                description=description,
            )
        )


# ---------------------------------------------------------------- factory


def select_strategy(ctx: FulfilContext) -> FulfilStrategy:
    """决定该订单走哪个策略。决策顺序与原 ``_fulfill_paid_order`` 完全一致。"""
    if ctx.item_id:
        return ItemFulfilStrategy()
    if ctx.plan_id or ctx.kind == "plan":
        return PlanFulfilStrategy()
    return WalletFulfilStrategy()


def fulfill_order_atomic(
    order_no: str, order: dict[str, Any], factory: sessionmaker[Session]
) -> None:
    """Claim and fulfil in one SQL transaction; JSON is only a repairable view.

    A committed receipt is the durable idempotency boundary. A legacy JSON-only
    success without ledger proof is held for reconciliation, not silently passed
    or blindly credited a second time. Unique-key contention is resolved only
    against a committed receipt with the exact same owner and financial payload.
    """
    if not order_no or len(order_no) > 128:
        raise ValueError("invalid payment order identity")
    if order.get("status") != "paid":
        raise ValueError("only a verified paid order may be fulfilled")
    amount = Decimal(str(order.get("total_amount")))
    if (
        not amount.is_finite()
        or amount < 0
        or amount > Decimal("9999999999.99")
        or amount != amount.quantize(Decimal("0.01"))
    ):
        raise ValueError("invalid payment amount")
    ctx = FulfilContext(
        out_trade_no=order_no,
        user_id=int(order.get("user_id") or 0),
        total_amount=float(amount),
        item_id=int(order.get("item_id") or 0),
        plan_id=str(order.get("plan_id") or "").strip(),
        kind=str(order.get("order_kind") or "").strip(),
        order=dict(order),
    )
    identity = [
        ctx.user_id,
        str(amount.quantize(Decimal("0.01"))),
        ctx.item_id,
        ctx.plan_id,
        ctx.kind,
    ]
    if "membership_contract" in order:
        identity.append(
            json.dumps(order["membership_contract"], sort_keys=True, separators=(",", ":"))
        )
    fingerprint = hashlib.sha256(json.dumps(identity, ensure_ascii=False).encode()).hexdigest()
    strategy = select_strategy(ctx)
    with factory() as session:
        try:
            receipt = session.get(PaymentFulfilmentReceipt, order_no)
            if receipt is not None:
                if receipt.payload_sha256 != fingerprint:
                    raise ValueError("payment identity reused with a different payload")
                return
            session.add(PaymentFulfilmentReceipt(order_no=order_no, payload_sha256=fingerprint))
            session.flush()  # Unique key arbitration precedes any financial effect.
            owner = session.query(User).filter(User.id == ctx.user_id).first()
            if owner is None:
                raise ValueError("payment owner no longer exists")
            from modstore_server.membership_contract import lock_account

            # Serialize the owner before Wallet without a PostgreSQL key-changing
            # lock that would block legacy wallet writers' user foreign keys.
            lock_account(session, ctx.user_id)
            already = strategy.is_already_fulfilled(session, ctx)
            if order.get("fulfilled") and not already:
                raise ValueError("legacy JSON success has no ledger proof; reconciliation required")
            if not already:
                description, txn_type = strategy.description_and_txn_type(ctx)
                strategy.fulfill(
                    session,
                    ctx,
                    now=datetime.now(UTC),
                    description=description,
                    txn_type=txn_type,
                )
            session.commit()
        except IntegrityError:
            session.rollback()
            receipt = session.get(PaymentFulfilmentReceipt, order_no)
            if receipt is None or receipt.payload_sha256 != fingerprint:
                raise


__all__ = [
    "FulfilContext",
    "FulfilStrategy",
    "ItemFulfilStrategy",
    "PlanFulfilStrategy",
    "WalletFulfilStrategy",
    "select_strategy",
    "fulfill_order_atomic",
]

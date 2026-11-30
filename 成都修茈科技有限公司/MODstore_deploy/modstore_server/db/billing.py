"""会员套餐、配额、开票与作者结算。"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

from sqlalchemy import (
    Boolean,
    Column,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from modstore_server.db.db_base import Base


class PaymentFulfilmentReceipt(Base):
    """Committed with the financial effects, never with the JSON projection."""

    __tablename__ = "payment_fulfilment_receipts"

    order_no = Column(String(128), primary_key=True)
    payload_sha256 = Column(String(64), nullable=False)
    completed_at = Column(DateTime, nullable=False, default=lambda: datetime.now(UTC))


class PlanTemplate(Base):
    __tablename__ = "plan_templates"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    description: Mapped[str] = mapped_column(Text, default="", nullable=True)
    price: Mapped[Decimal] = mapped_column(Numeric(12, 2), default=0.0, nullable=True)
    features_json: Mapped[str] = mapped_column(Text, default="[]", nullable=True)
    quotas_json: Mapped[str] = mapped_column(Text, default="{}", nullable=True)
    # Empty means the historical contract. Never infer a new contract from a name.
    membership_contract_json: Mapped[str] = mapped_column(Text, default="", nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=lambda: datetime.now(UTC), nullable=True
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime,
        default=lambda: datetime.now(UTC),
        onupdate=lambda: datetime.now(UTC),
        nullable=True,
    )


class PersonalPlanAllowanceClaim(Base):
    """A reserved promotion, separate from either wallet's financial ledger."""

    __tablename__ = "personal_plan_allowance_claims"
    __table_args__ = (
        UniqueConstraint("plan_id", "identity_sha256", name="uq_personal_allowance_identity"),
    )

    plan_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("plan_templates.id"), primary_key=True
    )
    user_id: Mapped[int] = mapped_column(Integer, ForeignKey("users.id"), primary_key=True)
    identity_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    backend: Mapped[str] = mapped_column(String(8), nullable=False)
    amount_cents: Mapped[int] = mapped_column(Integer, nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(128), unique=True, nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending")
    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, default=lambda: datetime.now(UTC)
    )
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class UserPlan(Base):
    __tablename__ = "user_plans"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id"), nullable=False, index=True
    )
    plan_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("plan_templates.id"), nullable=False, index=True
    )
    source_order_id: Mapped[str] = mapped_column(String(64), default="", index=True, nullable=True)
    membership_contract_json: Mapped[str] = mapped_column(Text, default="", nullable=True)
    started_at: Mapped[datetime] = mapped_column(
        DateTime, default=lambda: datetime.now(UTC), nullable=True
    )
    expires_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, index=True, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=lambda: datetime.now(UTC), nullable=True
    )
    auto_renew: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    renewal_fail_reason: Mapped[str] = mapped_column(Text, default="", nullable=True)


class Quota(Base):
    __tablename__ = "quotas"
    __table_args__ = (UniqueConstraint("user_id", "quota_type", name="uq_user_quota_type"),)

    id = Column(Integer, primary_key=True, autoincrement=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    quota_type = Column(String(64), nullable=False, index=True)
    total = Column(Integer, default=0)
    used = Column(Integer, default=0)
    reset_at = Column(DateTime, nullable=True)
    updated_at = Column(
        DateTime,
        default=lambda: datetime.now(UTC),
        onupdate=lambda: datetime.now(UTC),
    )


class Entitlement(Base):
    __tablename__ = "entitlements"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id"), nullable=False, index=True
    )
    catalog_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("catalog_items.id"), nullable=True, index=True
    )
    entitlement_type: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    source_order_id: Mapped[str] = mapped_column(String(64), default="", index=True, nullable=True)
    metadata_json: Mapped[str] = mapped_column(Text, default="{}", nullable=True)
    granted_at: Mapped[datetime] = mapped_column(
        DateTime, default=lambda: datetime.now(UTC), nullable=True
    )
    expires_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, index=True, nullable=True)


class RefundRequest(Base):
    __tablename__ = "refund_requests"

    id = Column(Integer, primary_key=True, autoincrement=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    order_no = Column(String(64), nullable=False, index=True)
    amount = Column(Numeric(12, 2), nullable=False)
    reason = Column(Text, nullable=False)
    status = Column(String(16), default="pending", index=True)
    admin_note = Column(Text, default="")
    created_at = Column(DateTime, default=lambda: datetime.now(UTC))
    updated_at = Column(
        DateTime,
        default=lambda: datetime.now(UTC),
        onupdate=lambda: datetime.now(UTC),
    )


class LlmBillingSettings(Base):
    """单行全局 LLM 计费参数（id=1）；缺省时回退环境变量。"""

    __tablename__ = "llm_billing_settings"

    id = Column(Integer, primary_key=True, autoincrement=True)
    service_fee_multiplier = Column(Numeric(8, 4), nullable=True)
    default_input_price_per_1k = Column(Numeric(12, 6), nullable=True)
    default_output_price_per_1k = Column(Numeric(12, 6), nullable=True)
    default_min_charge = Column(Numeric(12, 2), nullable=True)
    official_markup_multiplier = Column(Numeric(8, 4), nullable=True)
    updated_at = Column(
        DateTime,
        default=lambda: datetime.now(UTC),
        onupdate=lambda: datetime.now(UTC),
    )


class AiModelPrice(Base):
    __tablename__ = "ai_model_prices"
    __table_args__ = (UniqueConstraint("provider", "model", name="uq_ai_model_price"),)

    id = Column(Integer, primary_key=True, autoincrement=True)
    provider = Column(String(64), nullable=False, index=True)
    model = Column(String(256), nullable=False, index=True)
    label = Column(String(256), default="")
    input_price_per_1k = Column(Numeric(12, 6), default=0.0)
    output_price_per_1k = Column(Numeric(12, 6), default=0.0)
    min_charge = Column(Numeric(12, 2), default=0.01)
    official_input_price_per_1k = Column(Numeric(12, 6), nullable=True)
    official_output_price_per_1k = Column(Numeric(12, 6), nullable=True)
    official_min_charge = Column(Numeric(12, 2), nullable=True)
    official_source = Column(String(512), default="")
    official_synced_at = Column(DateTime, nullable=True)
    enabled = Column(Boolean, default=True, index=True)
    updated_at = Column(
        DateTime,
        default=lambda: datetime.now(UTC),
        onupdate=lambda: datetime.now(UTC),
    )


class LlmModelCapability(Base):
    __tablename__ = "llm_model_capabilities"
    __table_args__ = (UniqueConstraint("provider", "model", name="uq_llm_model_cap"),)

    id = Column(Integer, primary_key=True, autoincrement=True)
    provider = Column(String(64), nullable=False, index=True)
    model = Column(String(256), nullable=False, index=True)
    l1_status = Column(String(32), default="pending", index=True)
    l1_score = Column(Float, nullable=True)
    l1_at = Column(DateTime, nullable=True)
    l1_flags_json = Column(Text, default="{}")
    l1_error = Column(Text, default="")
    effective_category = Column(String(32), default="")
    taxonomy_source = Column(String(32), default="heuristic")
    l3_status = Column(String(32), default="none", index=True)
    l3_notes = Column(Text, default="")
    l3_reviewer_id = Column(Integer, ForeignKey("users.id"), nullable=True)
    l3_at = Column(DateTime, nullable=True)
    cs_ticket_id = Column(Integer, nullable=True, index=True)
    created_at = Column(DateTime, default=lambda: datetime.now(UTC))
    updated_at = Column(
        DateTime,
        default=lambda: datetime.now(UTC),
        onupdate=lambda: datetime.now(UTC),
    )


class AuthorEarning(Base):
    __tablename__ = "author_earnings"
    __table_args__ = (UniqueConstraint("order_id", name="uq_author_earning_order"),)

    id = Column(Integer, primary_key=True, autoincrement=True)
    order_id = Column(String(64), nullable=False, index=True)
    author_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    item_id = Column(Integer, ForeignKey("catalog_items.id"), nullable=True, index=True)
    gross = Column(Numeric(12, 2), nullable=False)
    platform_fee_rate = Column(Numeric(5, 4), nullable=False, default=0.30)
    net = Column(Numeric(12, 2), nullable=False)
    status = Column(String(16), default="pending", index=True)
    created_at = Column(DateTime, default=lambda: datetime.now(UTC), index=True)
    settled_at = Column(DateTime, nullable=True)


class AuthorWithdrawal(Base):
    __tablename__ = "author_withdrawals"

    id = Column(Integer, primary_key=True, autoincrement=True)
    author_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    amount = Column(Numeric(12, 2), nullable=False)
    status = Column(String(16), default="pending", index=True)
    admin_note = Column(Text, default="")
    created_at = Column(DateTime, default=lambda: datetime.now(UTC), index=True)
    processed_at = Column(DateTime, nullable=True)


class GrayRelease(Base):
    """灰度发布配置：某 catalog 商品某版本按比例/标签放量（阶段 9 MOD 商店后台）。"""

    __tablename__ = "gray_releases"
    __table_args__ = (
        UniqueConstraint("catalog_id", "version", name="uq_gray_release_item_version"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    catalog_id = Column(Integer, ForeignKey("catalog_items.id"), nullable=False, index=True)
    version = Column(String(64), nullable=False, index=True)
    # 放量比例 0.0-1.0（基于 user_id 哈希分桶）。
    rollout_percent = Column(Float, default=0.0)
    # 显式允许的用户标签/分组（JSON 数组），命中即可见，不受比例限制。
    allow_tags_json = Column(Text, default="[]")
    status = Column(
        String(16), default="active", index=True
    )  # active / paused / promoted / rolled_back
    note = Column(Text, default="")
    author_id = Column(Integer, ForeignKey("users.id"), nullable=True, index=True)
    created_at = Column(DateTime, default=lambda: datetime.now(UTC), index=True)
    updated_at = Column(
        DateTime,
        default=lambda: datetime.now(UTC),
        onupdate=lambda: datetime.now(UTC),
    )


class ModReview(Base):
    """MOD/AI 商品评价（阶段 9）：评分 + 文字，作者可回复。"""

    __tablename__ = "mod_reviews"
    __table_args__ = (UniqueConstraint("catalog_id", "user_id", name="uq_review_item_user"),)

    id = Column(Integer, primary_key=True, autoincrement=True)
    catalog_id = Column(Integer, ForeignKey("catalog_items.id"), nullable=False, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    rating = Column(Integer, nullable=False)  # 1-5
    content = Column(Text, default="")
    author_reply = Column(Text, default="")
    is_hidden = Column(Boolean, default=False, index=True)
    created_at = Column(DateTime, default=lambda: datetime.now(UTC), index=True)
    updated_at = Column(
        DateTime,
        default=lambda: datetime.now(UTC),
        onupdate=lambda: datetime.now(UTC),
    )


class Invoice(Base):
    __tablename__ = "invoices"

    id = Column(Integer, primary_key=True, autoincrement=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    order_ids_json = Column(Text, nullable=False, default="[]")
    amount = Column(Numeric(12, 2), nullable=False)
    tax_rate = Column(Numeric(5, 4), default=0.06)
    invoice_type = Column(String(16), default="personal")
    title = Column(String(256), default="")
    tax_no = Column(String(64), default="")
    status = Column(String(16), default="pending", index=True)
    reject_reason = Column(Text, default="")
    pdf_url = Column(String(1024), default="")
    issued_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=lambda: datetime.now(UTC), index=True)
    updated_at = Column(
        DateTime,
        default=lambda: datetime.now(UTC),
        onupdate=lambda: datetime.now(UTC),
    )


class ReconciliationReport(Base):
    __tablename__ = "reconciliation_reports"

    id = Column(Integer, primary_key=True, autoincrement=True)
    period_start = Column(DateTime, nullable=False, index=True)
    period_end = Column(DateTime, nullable=False, index=True)
    total_orders = Column(Integer, default=0)
    total_gmv = Column(Numeric(12, 2), default=0.0)
    platform_revenue = Column(Numeric(12, 2), default=0.0)
    author_payable = Column(Numeric(12, 2), default=0.0)
    refunds_count = Column(Integer, default=0)
    refunds_amount = Column(Numeric(12, 2), default=0.0)
    wallet_top_ups = Column(Numeric(12, 2), default=0.0)
    alipay_income = Column(Numeric(12, 2), default=0.0)
    status = Column(String(16), default="draft", index=True)
    generated_at = Column(DateTime, default=lambda: datetime.now(UTC))
    confirmed_at = Column(DateTime, nullable=True)

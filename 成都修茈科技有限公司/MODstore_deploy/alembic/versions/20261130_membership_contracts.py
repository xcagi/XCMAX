"""Preserve existing orders and balances while adding membership ledger metadata."""

import sqlalchemy as sa
from alembic import op

revision = "20261130_membership_contracts"
down_revision = "20261124_model_concurrency"
branch_labels = None
depends_on = None


def upgrade() -> None:
    tables = set(sa.inspect(op.get_bind()).get_table_names())
    additions = (
        (
            "transactions",
            (
                sa.Column(
                    "credit_source",
                    sa.String(16),
                    nullable=False,
                    server_default="cash",
                ),
                sa.Column("expires_at", sa.DateTime(), nullable=True),
                sa.Column("remaining_amount", sa.Numeric(12, 2), nullable=True),
                sa.Column("allocation_json", sa.Text(), nullable=True, server_default="{}"),
            ),
        ),
        (
            "plan_templates",
            (sa.Column("membership_contract_json", sa.Text(), nullable=True, server_default=""),),
        ),
        (
            "user_plans",
            (
                sa.Column("source_order_id", sa.String(64), nullable=True, server_default=""),
                sa.Column("membership_contract_json", sa.Text(), nullable=True, server_default=""),
            ),
        ),
    )
    for table, columns in additions:
        # Partial legacy schemas retain the existing migration chain's behavior.
        # Current ORM-created databases already contain these columns.
        if table not in tables:
            continue
        existing = {item["name"] for item in sa.inspect(op.get_bind()).get_columns(table)}
        for column in columns:
            if column.name not in existing:
                op.add_column(table, column)
    if "user_plans" in tables:
        indexes = {item["name"] for item in sa.inspect(op.get_bind()).get_indexes("user_plans")}
        if "ix_user_plans_source_order_id" not in indexes:
            op.create_index("ix_user_plans_source_order_id", "user_plans", ["source_order_id"])


def downgrade() -> None:
    raise RuntimeError("membership_ledger_downgrade_would_remove_financial_evidence")

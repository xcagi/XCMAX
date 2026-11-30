"""Add dormant membership contracts and allocations through the existing migration chain."""

import sqlalchemy as sa

from alembic import op

revision = "20261130_membership_ledger"
down_revision = "20261124_model_concurrency"
branch_labels = None
depends_on = None


def upgrade() -> None:
    schema = sa.inspect(op.get_bind())
    columns = {
        "transactions": (
            sa.Column("credit_source", sa.String(16), nullable=False, server_default="cash"),
            sa.Column("expires_at", sa.DateTime(), nullable=True),
            sa.Column("remaining_amount", sa.Numeric(12, 2), nullable=True),
            sa.Column("allocation_json", sa.Text(), nullable=True, server_default="{}"),
        ),
        "plan_templates": (
            sa.Column("membership_contract_json", sa.Text(), nullable=True, server_default=""),
        ),
        "user_plans": (
            sa.Column("source_order_id", sa.String(64), nullable=True, server_default=""),
            sa.Column("membership_contract_json", sa.Text(), nullable=True, server_default=""),
        ),
    }
    for table, additions in columns.items():
        # Empty SQLite is bootstrapped from ORM metadata. Historical module-only
        # databases can omit billing tables; never invent their parent records.
        if not schema.has_table(table):
            continue
        existing = {column["name"] for column in schema.get_columns(table)}
        for column in additions:
            if column.name not in existing:
                op.add_column(table, column)
    if schema.has_table("user_plans") and "ix_user_plans_source_order_id" not in {
        index["name"] for index in schema.get_indexes("user_plans")
    }:
        op.create_index("ix_user_plans_source_order_id", "user_plans", ["source_order_id"])


def downgrade() -> None:
    # Dropping these columns would discard financial allocations and original
    # order contracts. An application rollback can retain this additive schema.
    raise RuntimeError("membership ledger downgrade would discard financial evidence")

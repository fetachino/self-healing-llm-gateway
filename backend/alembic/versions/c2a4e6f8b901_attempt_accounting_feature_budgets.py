"""per-attempt cost accounting, pricing version and feature budgets

Revision ID: c2a4e6f8b901
Revises: b7e4c2a9d1f0
Create Date: 2026-12-01 09:00:00.000000
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "c2a4e6f8b901"
down_revision: str | None = "b7e4c2a9d1f0"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("requests") as batch:
        batch.add_column(sa.Column("retry_cost_usd", sa.Float(), nullable=False, server_default="0"))
        batch.add_column(sa.Column("retry_provider", sa.String(length=80), nullable=True))
        batch.add_column(sa.Column("retry_input_tokens", sa.Integer(), nullable=False, server_default="0"))
        batch.add_column(sa.Column("retry_output_tokens", sa.Integer(), nullable=False, server_default="0"))
        batch.add_column(sa.Column("retry_total_tokens", sa.Integer(), nullable=False, server_default="0"))
        batch.add_column(sa.Column("cached_input_tokens", sa.Integer(), nullable=False, server_default="0"))
        batch.add_column(sa.Column("pricing_version", sa.String(length=40), nullable=True))
        batch.add_column(sa.Column("budget_reserved_usd", sa.Float(), nullable=False, server_default="0"))

    with op.batch_alter_table("budget_holds") as batch:
        batch.add_column(sa.Column("scope", sa.String(length=16), nullable=False, server_default="tenant"))
        batch.add_column(sa.Column("feature", sa.String(length=80), nullable=True))
        batch.create_index(
            "ix_budget_holds_tenant_feature_period",
            ["tenant_id", "feature", "period", "window_start"],
        )

    op.create_table(
        "feature_budgets",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("tenant_id", sa.String(length=36), nullable=False),
        sa.Column("feature", sa.String(length=80), nullable=False),
        sa.Column("daily_budget_usd", sa.Float(), nullable=True),
        sa.Column("monthly_budget_usd", sa.Float(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("tenant_id", "feature", name="uq_feature_budgets_tenant_feature"),
    )
    op.create_index("ix_feature_budgets_tenant_id", "feature_budgets", ["tenant_id"])

    op.create_table(
        "provider_attempts",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("request_id", sa.String(length=36), nullable=False),
        sa.Column("tenant_id", sa.String(length=36), nullable=False),
        sa.Column("feature", sa.String(length=80), nullable=True),
        sa.Column("request_class", sa.String(length=40), nullable=True),
        sa.Column("provider", sa.String(length=80), nullable=False),
        sa.Column("model", sa.String(length=160), nullable=True),
        sa.Column("attempt_number", sa.Integer(), nullable=False),
        sa.Column("is_hedge", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("outcome", sa.String(length=24), nullable=False),
        sa.Column("error_class", sa.String(length=40), nullable=True),
        sa.Column("latency_ms", sa.Float(), nullable=True),
        sa.Column("input_tokens", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("output_tokens", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("cached_input_tokens", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("total_tokens", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("usage_estimated", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("provider_reported_cost_usd", sa.Float(), nullable=True),
        sa.Column("gateway_estimated_cost_usd", sa.Float(), nullable=False, server_default="0"),
        sa.Column("cost_usd", sa.Float(), nullable=False, server_default="0"),
        sa.Column("cost_source", sa.String(length=24), nullable=False, server_default="unavailable"),
        sa.Column("pricing_version", sa.String(length=40), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["request_id"], ["requests.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_provider_attempts_request_id", "provider_attempts", ["request_id"])
    op.create_index("ix_provider_attempts_tenant_id", "provider_attempts", ["tenant_id"])
    op.create_index("ix_provider_attempts_feature", "provider_attempts", ["feature"])
    op.create_index("ix_provider_attempts_request_class", "provider_attempts", ["request_class"])
    op.create_index("ix_provider_attempts_provider", "provider_attempts", ["provider"])
    op.create_index("ix_provider_attempts_created_at", "provider_attempts", ["created_at"])
    op.create_index(
        "ix_provider_attempts_request_attempt", "provider_attempts", ["request_id", "attempt_number"]
    )
    op.create_index(
        "ix_provider_attempts_tenant_created", "provider_attempts", ["tenant_id", "created_at"]
    )
    op.create_index(
        "ix_provider_attempts_provider_created", "provider_attempts", ["provider", "created_at"]
    )


def downgrade() -> None:
    op.drop_table("provider_attempts")
    op.drop_table("feature_budgets")
    with op.batch_alter_table("budget_holds") as batch:
        batch.drop_index("ix_budget_holds_tenant_feature_period")
        batch.drop_column("feature")
        batch.drop_column("scope")
    with op.batch_alter_table("requests") as batch:
        batch.drop_column("budget_reserved_usd")
        batch.drop_column("pricing_version")
        batch.drop_column("cached_input_tokens")
        batch.drop_column("retry_total_tokens")
        batch.drop_column("retry_output_tokens")
        batch.drop_column("retry_input_tokens")
        batch.drop_column("retry_provider")
        batch.drop_column("retry_cost_usd")

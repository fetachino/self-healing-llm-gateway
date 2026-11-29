"""add durable budget holds and queue leases

Revision ID: 7b2f9c4d1a6e
Revises: 601f6eccded3
Create Date: 2026-11-28 20:10:00.000000
"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "7b2f9c4d1a6e"
down_revision: str | None = "601f6eccded3"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "budget_holds",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("tenant_id", sa.String(length=36), nullable=False),
        sa.Column("period", sa.String(length=8), nullable=False),
        sa.Column("window_start", sa.DateTime(timezone=True), nullable=False),
        sa.Column("amount_usd", sa.Float(), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(op.f("ix_budget_holds_tenant_id"), "budget_holds", ["tenant_id"], unique=False)
    op.create_index(op.f("ix_budget_holds_expires_at"), "budget_holds", ["expires_at"], unique=False)
    op.create_index(
        "ix_budget_holds_tenant_period",
        "budget_holds",
        ["tenant_id", "period", "window_start"],
        unique=False,
    )
    op.add_column("queue_jobs", sa.Column("lease_owner", sa.String(length=120), nullable=True))
    op.add_column("queue_jobs", sa.Column("lease_token", sa.String(length=36), nullable=True))
    op.add_column(
        "queue_jobs", sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=True)
    )
    op.create_index(
        "ix_queue_jobs_lease_expiry",
        "queue_jobs",
        ["state", "lease_expires_at"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index("ix_queue_jobs_lease_expiry", table_name="queue_jobs")
    op.drop_column("queue_jobs", "lease_expires_at")
    op.drop_column("queue_jobs", "lease_token")
    op.drop_column("queue_jobs", "lease_owner")
    op.drop_index("ix_budget_holds_tenant_period", table_name="budget_holds")
    op.drop_index(op.f("ix_budget_holds_expires_at"), table_name="budget_holds")
    op.drop_index(op.f("ix_budget_holds_tenant_id"), table_name="budget_holds")
    op.drop_table("budget_holds")

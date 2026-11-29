"""request-class hedging and per-attempt hedge accounting

Revision ID: b7e4c2a9d1f0
Revises: 8d4b2f1c9a70
Create Date: 2026-11-30 10:00:00.000000
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "b7e4c2a9d1f0"
down_revision: str | None = "8d4b2f1c9a70"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "request_classes",
        sa.Column("hedge_enabled", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    op.add_column(
        "request_classes",
        sa.Column("hedge_delay_ms", sa.Integer(), nullable=False, server_default="250"),
    )
    op.add_column("requests", sa.Column("hedge_provider", sa.String(length=80), nullable=True))
    op.add_column("requests", sa.Column("hedge_outcome", sa.String(length=24), nullable=True))
    op.add_column("requests", sa.Column("hedge_latency_ms", sa.Float(), nullable=True))
    op.add_column(
        "requests",
        sa.Column("hedge_cost_usd", sa.Float(), nullable=False, server_default="0"),
    )
    op.add_column(
        "requests",
        sa.Column("hedge_input_tokens", sa.Integer(), nullable=False, server_default="0"),
    )
    op.add_column(
        "requests",
        sa.Column("hedge_output_tokens", sa.Integer(), nullable=False, server_default="0"),
    )
    op.add_column(
        "requests",
        sa.Column("hedge_total_tokens", sa.Integer(), nullable=False, server_default="0"),
    )
    op.add_column("requests", sa.Column("hedge_cost_source", sa.String(length=24), nullable=True))
    op.add_column(
        "routing_events",
        sa.Column("is_hedge", sa.Boolean(), nullable=False, server_default=sa.false()),
    )


def downgrade() -> None:
    op.drop_column("routing_events", "is_hedge")
    op.drop_column("requests", "hedge_cost_source")
    op.drop_column("requests", "hedge_total_tokens")
    op.drop_column("requests", "hedge_output_tokens")
    op.drop_column("requests", "hedge_input_tokens")
    op.drop_column("requests", "hedge_cost_usd")
    op.drop_column("requests", "hedge_latency_ms")
    op.drop_column("requests", "hedge_outcome")
    op.drop_column("requests", "hedge_provider")
    op.drop_column("request_classes", "hedge_delay_ms")
    op.drop_column("request_classes", "hedge_enabled")

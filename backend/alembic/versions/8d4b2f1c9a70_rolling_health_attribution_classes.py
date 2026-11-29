"""add rolling health policies, request attribution and request classes

Revision ID: 8d4b2f1c9a70
Revises: 7b2f9c4d1a6e
Create Date: 2026-11-29 09:00:00.000000
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "8d4b2f1c9a70"
down_revision: str | None = "7b2f9c4d1a6e"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("providers", sa.Column("health_window_seconds", sa.Float(), nullable=True))
    op.add_column("providers", sa.Column("breaker_error_rate_threshold", sa.Float(), nullable=True))
    op.add_column("providers", sa.Column("breaker_p95_latency_ms", sa.Float(), nullable=True))
    op.add_column("providers", sa.Column("breaker_min_observations", sa.Integer(), nullable=True))
    op.add_column("providers", sa.Column("breaker_cooldown_seconds", sa.Float(), nullable=True))

    op.add_column("requests", sa.Column("feature", sa.String(length=80), nullable=True))
    op.add_column("requests", sa.Column("request_class", sa.String(length=40), nullable=True))
    op.add_column("requests", sa.Column("routing_reason", sa.String(length=300), nullable=True))
    op.create_index("ix_requests_feature", "requests", ["feature"], unique=False)
    op.create_index("ix_requests_request_class", "requests", ["request_class"], unique=False)
    op.create_index(
        "ix_requests_tenant_feature_started",
        "requests",
        ["tenant_id", "feature", "started_at"],
        unique=False,
    )

    op.create_table(
        "request_classes",
        sa.Column("name", sa.String(length=40), nullable=False),
        sa.Column("description", sa.String(length=240), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.Column("preferences", sa.JSON(), nullable=False),
        sa.Column("max_attempts", sa.Integer(), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("name"),
    )


def downgrade() -> None:
    op.drop_table("request_classes")
    op.drop_index("ix_requests_request_class", table_name="requests")
    op.drop_index("ix_requests_feature", table_name="requests")
    op.drop_index("ix_requests_tenant_feature_started", table_name="requests")
    op.drop_column("requests", "routing_reason")
    op.drop_column("requests", "request_class")
    op.drop_column("requests", "feature")
    op.drop_column("providers", "breaker_cooldown_seconds")
    op.drop_column("providers", "breaker_min_observations")
    op.drop_column("providers", "breaker_p95_latency_ms")
    op.drop_column("providers", "breaker_error_rate_threshold")
    op.drop_column("providers", "health_window_seconds")

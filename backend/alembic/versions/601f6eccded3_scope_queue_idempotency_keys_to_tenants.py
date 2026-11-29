"""scope queue idempotency keys to tenants

Revision ID: 601f6eccded3
Revises: fc76c38883bb
Create Date: 2026-11-28 17:31:28.905671
"""
from __future__ import annotations

from collections.abc import Sequence

from alembic import op


revision: str = '601f6eccded3'
down_revision: str | None = 'fc76c38883bb'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.drop_constraint('uq_queue_jobs_idempotency_key', 'queue_jobs', type_='unique')
    op.create_unique_constraint(
        'uq_queue_jobs_tenant_idempotency_key',
        'queue_jobs',
        ['tenant_id', 'idempotency_key'],
    )


def downgrade() -> None:
    op.drop_constraint('uq_queue_jobs_tenant_idempotency_key', 'queue_jobs', type_='unique')
    op.create_unique_constraint(
        'uq_queue_jobs_idempotency_key',
        'queue_jobs',
        ['idempotency_key'],
    )

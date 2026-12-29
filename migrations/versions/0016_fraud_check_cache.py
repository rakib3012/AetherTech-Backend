"""
Revision ID: 0016_fraud_check_cache
Revises: 0015_blacklist
Create Date: 2026-12-29 07:00:00+00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0016_fraud_check_cache"
down_revision: str | Sequence[str] | None = "0015_blacklist"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_JSONType = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")


def upgrade() -> None:
    op.create_table(
        "fraud_check_cache",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("phone_hash", sa.String(length=64), nullable=False),
        sa.Column("result", _JSONType, nullable=False),
        sa.Column("fetched_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        op.f("ix_fraud_check_cache_phone_hash"),
        "fraud_check_cache",
        ["phone_hash"],
        unique=True,
    )
    op.create_index(
        op.f("ix_fraud_check_cache_fetched_at"),
        "fraud_check_cache",
        ["fetched_at"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index(op.f("ix_fraud_check_cache_fetched_at"), table_name="fraud_check_cache")
    op.drop_index(op.f("ix_fraud_check_cache_phone_hash"), table_name="fraud_check_cache")
    op.drop_table("fraud_check_cache")

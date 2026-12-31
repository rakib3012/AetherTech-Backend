"""
Revision ID: 0019_order_meta_tracking_fields
Revises: 0018_incomplete_orders
Create Date: 2026-12-31 05:25:00+00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0019_order_meta_tracking_fields"
down_revision: str | Sequence[str] | None = "0018_incomplete_orders"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("orders", sa.Column("fbp", sa.String(length=255), nullable=True))
    op.add_column("orders", sa.Column("fbc", sa.String(length=255), nullable=True))


def downgrade() -> None:
    op.drop_column("orders", "fbc")
    op.drop_column("orders", "fbp")

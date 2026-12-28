"""
Revision ID: 0013_risk_assessments
Revises: 0012_cms_coupons_reviews
Create Date: 2026-12-28 10:00:00+00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0013_risk_assessments"
down_revision: str | Sequence[str] | None = "0012_cms_coupons_reviews"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_JSONType = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")


def upgrade() -> None:
    op.create_table(
        "risk_assessments",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("order_id", sa.Integer(), nullable=False),
        sa.Column("score", sa.Integer(), nullable=False),
        sa.Column("band", sa.String(length=16), nullable=False),
        sa.Column("reasons", _JSONType, nullable=False),
        sa.Column("external_ratio", sa.Numeric(precision=5, scale=2), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "score >= 0 AND score <= 100",
            name="ck_risk_assessments_score_range",
        ),
        sa.CheckConstraint(
            "band IN ('Low', 'Medium', 'High')",
            name="ck_risk_assessments_band_valid",
        ),
        sa.CheckConstraint(
            "external_ratio IS NULL OR (external_ratio >= 0 AND external_ratio <= 100)",
            name="ck_risk_assessments_external_ratio_range",
        ),
        sa.ForeignKeyConstraint(["order_id"], ["orders.id"], ondelete="RESTRICT"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        op.f("ix_risk_assessments_order_id"),
        "risk_assessments",
        ["order_id"],
        unique=True,
    )
    op.create_index(
        op.f("ix_risk_assessments_band"),
        "risk_assessments",
        ["band"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index(op.f("ix_risk_assessments_band"), table_name="risk_assessments")
    op.drop_index(op.f("ix_risk_assessments_order_id"), table_name="risk_assessments")
    op.drop_table("risk_assessments")

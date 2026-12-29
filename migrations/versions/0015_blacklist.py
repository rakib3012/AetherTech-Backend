"""
Revision ID: 0015_blacklist
Revises: 0014_call_logs
Create Date: 2026-12-29 05:30:00+00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0015_blacklist"
down_revision: str | Sequence[str] | None = "0014_call_logs"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "blacklist",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("phone", sa.String(length=11), nullable=False),
        sa.Column(
            "is_whitelisted",
            sa.Boolean(),
            server_default=sa.false(),
            nullable=False,
        ),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("added_by", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("length(phone) = 11", name="ck_blacklist_phone_length"),
        sa.ForeignKeyConstraint(["added_by"], ["admin_users.id"], ondelete="RESTRICT"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        op.f("ix_blacklist_phone"),
        "blacklist",
        ["phone"],
        unique=True,
    )
    op.create_index(
        op.f("ix_blacklist_is_whitelisted"),
        "blacklist",
        ["is_whitelisted"],
        unique=False,
    )
    op.create_index(
        op.f("ix_blacklist_added_by"),
        "blacklist",
        ["added_by"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index(op.f("ix_blacklist_added_by"), table_name="blacklist")
    op.drop_index(op.f("ix_blacklist_is_whitelisted"), table_name="blacklist")
    op.drop_index(op.f("ix_blacklist_phone"), table_name="blacklist")
    op.drop_table("blacklist")

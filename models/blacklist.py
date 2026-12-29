"""Blacklist/whitelist ORM model (single table with is_whitelisted flag per PRD Section 8)."""

from __future__ import annotations

from typing import TYPE_CHECKING

from sqlalchemy import Boolean, CheckConstraint, ForeignKey, String, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from models.base import Base, TimestampMixin

if TYPE_CHECKING:
    from models.admin import AdminUser


class BlacklistEntry(TimestampMixin, Base):
    """Phone-based blacklist or whitelist entry managed in the Risk Center."""

    __tablename__ = "blacklist"
    __table_args__ = (
        CheckConstraint(
            "length(phone) = 11",
            name="ck_blacklist_phone_length",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    phone: Mapped[str] = mapped_column(String(11), unique=True, index=True, nullable=False)
    is_whitelisted: Mapped[bool] = mapped_column(
        Boolean,
        default=False,
        index=True,
        nullable=False,
    )
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    added_by: Mapped[int | None] = mapped_column(
        ForeignKey("admin_users.id", ondelete="RESTRICT"),
        index=True,
        nullable=True,
    )

    added_by_admin: Mapped[AdminUser | None] = relationship("AdminUser")

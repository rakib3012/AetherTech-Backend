"""Admin user ORM model."""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import Boolean, CheckConstraint, DateTime, ForeignKey, Integer, String
from sqlalchemy.orm import Mapped, mapped_column, relationship

from models.base import Base, TimestampMixin

if TYPE_CHECKING:
    from models.admin_session import AdminSession


class AdminUser(TimestampMixin, Base):
    """Staff/admin user account (fully separate from customer users)."""

    __tablename__ = "admin_users"
    __table_args__ = (
        CheckConstraint("failed_attempts >= 0", name="ck_admin_users_failed_attempts_nonneg"),
        CheckConstraint(
            "role IN ('super_admin', 'admin', 'operator')",
            name="ck_admin_users_role_valid",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    email: Mapped[str] = mapped_column(String(255), unique=True, index=True, nullable=False)
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    role: Mapped[str] = mapped_column(
        ForeignKey("roles.name", ondelete="RESTRICT"),
        index=True,
        nullable=False,
    )
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    failed_attempts: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    locked_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    sessions: Mapped[list[AdminSession]] = relationship(
        "AdminSession",
        back_populates="admin_user",
        cascade="all, delete-orphan",
    )

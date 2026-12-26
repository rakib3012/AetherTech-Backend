"""ContactMessage ORM model for public contact form submissions."""

from __future__ import annotations

from sqlalchemy import CheckConstraint, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from models.base import Base, TimestampMixin


class ContactMessage(TimestampMixin, Base):
    """Customer inquiry submitted through the public contact form."""

    __tablename__ = "contact_messages"
    __table_args__ = (
        CheckConstraint(
            "status IN ('new', 'handled')",
            name="ck_contact_messages_status_valid",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    phone: Mapped[str] = mapped_column(String(20), index=True, nullable=False)
    message: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(
        String(20),
        default="new",
        index=True,
        nullable=False,
    )
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)

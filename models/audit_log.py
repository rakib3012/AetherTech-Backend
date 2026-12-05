"""Audit log ORM model for tracking sensitive admin actions."""

from datetime import datetime

from sqlalchemy import JSON, DateTime, Integer, String
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from models.base import Base, utc_now

_JSONType = JSON().with_variant(JSONB(), "postgresql")


class AuditLog(Base):
    """Immutable audit log entry (who, when, what, before, after, IP)."""

    __tablename__ = "audit_logs"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    actor_type: Mapped[str] = mapped_column(String(32), index=True, nullable=False)
    actor_id: Mapped[int] = mapped_column(Integer, index=True, nullable=False)
    action: Mapped[str] = mapped_column(String(100), index=True, nullable=False)
    entity: Mapped[str] = mapped_column(String(100), index=True, nullable=False)
    before: Mapped[dict[str, object] | None] = mapped_column(_JSONType, nullable=True)
    after: Mapped[dict[str, object] | None] = mapped_column(_JSONType, nullable=True)
    ip: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utc_now,
        index=True,
        nullable=False,
    )

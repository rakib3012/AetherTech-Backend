"""CourierEvent ORM model storing verbatim courier create, webhook, and poll payloads."""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import JSON, CheckConstraint, DateTime, ForeignKey, String, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from models.base import Base, utc_now

if TYPE_CHECKING:
    from models.consignment import Consignment

_JSONType = JSON().with_variant(JSONB(), "postgresql")


class CourierEvent(Base):
    """Immutable log of courier status events received from booking, webhook, or poll."""

    __tablename__ = "courier_events"
    __table_args__ = (
        CheckConstraint(
            "source IN ('create', 'webhook', 'poll')",
            name="ck_courier_events_source_valid",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    consignment_id: Mapped[int] = mapped_column(
        ForeignKey("consignments.id", ondelete="RESTRICT"),
        index=True,
        nullable=False,
    )
    source: Mapped[str] = mapped_column(String(16), nullable=False)
    raw_status: Mapped[str] = mapped_column(String(64), nullable=False)
    mapped_status: Mapped[str | None] = mapped_column(String(32), nullable=True)
    payload: Mapped[dict[str, Any] | None] = mapped_column(_JSONType, nullable=True)
    received_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utc_now,
        server_default=func.now(),
        index=True,
        nullable=False,
    )

    consignment: Mapped[Consignment] = relationship("Consignment", back_populates="events")

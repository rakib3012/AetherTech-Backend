"""Risk assessment ORM model storing one risk score and band per order."""

from __future__ import annotations

from decimal import Decimal
from typing import TYPE_CHECKING, Any

from sqlalchemy import JSON, CheckConstraint, ForeignKey, Integer, Numeric, String
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from models.base import Base, TimestampMixin

if TYPE_CHECKING:
    from models.order import Order

_JSONType = JSON().with_variant(JSONB(), "postgresql")


class RiskAssessment(TimestampMixin, Base):
    """Stored risk score, band, readable reasons, and optional external ratio for one order."""

    __tablename__ = "risk_assessments"
    __table_args__ = (
        CheckConstraint(
            "score >= 0 AND score <= 100",
            name="ck_risk_assessments_score_range",
        ),
        CheckConstraint(
            "band IN ('Low', 'Medium', 'High')",
            name="ck_risk_assessments_band_valid",
        ),
        CheckConstraint(
            "external_ratio IS NULL OR (external_ratio >= 0 AND external_ratio <= 100)",
            name="ck_risk_assessments_external_ratio_range",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    order_id: Mapped[int] = mapped_column(
        ForeignKey("orders.id", ondelete="RESTRICT"),
        unique=True,
        index=True,
        nullable=False,
    )
    score: Mapped[int] = mapped_column(Integer, nullable=False)
    band: Mapped[str] = mapped_column(String(16), index=True, nullable=False)
    reasons: Mapped[list[dict[str, Any]]] = mapped_column(
        _JSONType,
        default=list,
        nullable=False,
    )
    external_ratio: Mapped[Decimal | None] = mapped_column(Numeric(5, 2), nullable=True)

    order: Mapped[Order] = relationship("Order", back_populates="risk_assessment")

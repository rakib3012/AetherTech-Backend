"""Database-backed cache ORM model for external fraud/delivery-ratio lookups (PRD Section 8)."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import JSON, DateTime, String
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from models.base import Base

_JSONType = JSON().with_variant(JSONB(), "postgresql")


class FraudCheckCache(Base):
    """Cached external fraud provider response keyed by SHA-256 hash of normalized phone."""

    __tablename__ = "fraud_check_cache"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    phone_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True, nullable=False)
    result: Mapped[dict[str, Any]] = mapped_column(_JSONType, nullable=False)
    fetched_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        index=True,
        nullable=False,
    )

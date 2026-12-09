"""Key-value Setting ORM model for configurable non-secret application settings."""

from typing import Any

from sqlalchemy import JSON, String
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from models.base import Base, TimestampMixin

_JSONType = JSON().with_variant(JSONB(), "postgresql")


class Setting(TimestampMixin, Base):
    """Application setting persisted in PostgreSQL JSONB (secrets stay in .env)."""

    __tablename__ = "settings"

    key: Mapped[str] = mapped_column(String(100), primary_key=True)
    value: Mapped[Any] = mapped_column(_JSONType, nullable=False)

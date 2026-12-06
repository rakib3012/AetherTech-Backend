"""Attribute definition ORM model for per-category product spec schemas."""

from __future__ import annotations

from typing import TYPE_CHECKING

from sqlalchemy import (
    JSON,
    Boolean,
    CheckConstraint,
    ForeignKey,
    Integer,
    String,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from models.base import Base, TimestampMixin

if TYPE_CHECKING:
    from models.category import Category

_JSONType = JSON().with_variant(JSONB(), "postgresql")


class AttributeDef(TimestampMixin, Base):
    """Per-category product specification attribute definition."""

    __tablename__ = "attribute_defs"
    __table_args__ = (
        UniqueConstraint("category_id", "key", name="uq_attribute_defs_category_key"),
        CheckConstraint(
            "type IN ('text', 'number', 'boolean', 'select')",
            name="ck_attribute_defs_type_valid",
        ),
        CheckConstraint("sort_order >= 0", name="ck_attribute_defs_sort_order_nonneg"),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    category_id: Mapped[int] = mapped_column(
        ForeignKey("categories.id", ondelete="CASCADE"),
        index=True,
        nullable=False,
    )
    key: Mapped[str] = mapped_column(String(80), nullable=False)
    label: Mapped[str] = mapped_column(String(120), nullable=False)
    type: Mapped[str] = mapped_column(String(20), nullable=False)
    unit: Mapped[str | None] = mapped_column(String(40), nullable=True)
    options: Mapped[list[str] | None] = mapped_column(_JSONType, nullable=True)
    is_filterable: Mapped[bool] = mapped_column(Boolean, default=False, index=True, nullable=False)
    sort_order: Mapped[int] = mapped_column(Integer, default=0, nullable=False)

    category: Mapped[Category] = relationship("Category")

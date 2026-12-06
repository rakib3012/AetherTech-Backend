"""Collection and CollectionProduct ORM models for storefront marketing groups."""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import (
    JSON,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from models.base import Base, TimestampMixin, utc_now

if TYPE_CHECKING:
    from models.product import Product

_JSONType = JSON().with_variant(JSONB(), "postgresql")


class Collection(TimestampMixin, Base):
    """Admin-managed marketing collection with optional schedule window and home placement."""

    __tablename__ = "collections"
    __table_args__ = (
        CheckConstraint(
            "ends_at IS NULL OR starts_at IS NULL OR ends_at >= starts_at",
            name="ck_collections_date_window_valid",
        ),
        CheckConstraint("home_position >= 0", name="ck_collections_home_position_nonneg"),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(140), nullable=False)
    slug: Mapped[str] = mapped_column(String(160), unique=True, index=True, nullable=False)
    banner_url: Mapped[str | None] = mapped_column(String(500), nullable=True)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    starts_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        index=True,
        nullable=True,
    )
    ends_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        index=True,
        nullable=True,
    )
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, index=True, nullable=False)
    show_on_home: Mapped[bool] = mapped_column(Boolean, default=False, index=True, nullable=False)
    home_position: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    seo: Mapped[dict[str, Any] | None] = mapped_column(_JSONType, nullable=True)

    product_links: Mapped[list[CollectionProduct]] = relationship(
        "CollectionProduct",
        back_populates="collection",
        cascade="all, delete-orphan",
        order_by="CollectionProduct.position.asc(), CollectionProduct.product_id.desc()",
    )
    products: Mapped[list[Product]] = relationship(
        "Product",
        secondary="collection_products",
        viewonly=True,
        order_by="CollectionProduct.position.asc(), Product.created_at.desc(), Product.id.desc()",
    )


class CollectionProduct(Base):
    """Ordered many-to-many join row between Collection and Product."""

    __tablename__ = "collection_products"
    __table_args__ = (
        CheckConstraint("position >= 0", name="ck_collection_products_position_nonneg"),
        Index("ix_collection_products_collection_position", "collection_id", "position"),
    )

    collection_id: Mapped[int] = mapped_column(
        ForeignKey("collections.id", ondelete="CASCADE"),
        primary_key=True,
    )
    product_id: Mapped[int] = mapped_column(
        ForeignKey("products.id", ondelete="CASCADE"),
        primary_key=True,
        index=True,
    )
    position: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utc_now,
        nullable=False,
    )

    collection: Mapped[Collection] = relationship("Collection", back_populates="product_links")
    product: Mapped[Product] = relationship("Product")

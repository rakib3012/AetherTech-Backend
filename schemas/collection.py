"""Pydantic v2 schemas for Collection admin CRUD, product assignment, and public storefront."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

BadgeType = Literal["discount", "new", "best_selling"]
AutomaticGroupKey = Literal["offers", "new_arrivals", "best_selling"]


def _clean_optional_text(value: str | None) -> str | None:
    if value is None:
        return None
    cleaned = value.strip()
    return cleaned or None


def _ensure_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


class CollectionSeoSchema(BaseModel):
    """Optional SEO metadata stored in collections.seo JSONB."""

    title: str | None = Field(default=None, max_length=160)
    description: str | None = Field(default=None, max_length=320)

    @field_validator("title", "description")
    @classmethod
    def clean_optional(cls, value: str | None) -> str | None:
        return _clean_optional_text(value)


class CollectionCreateRequest(BaseModel):
    """Create collection payload."""

    name: str = Field(..., min_length=2, max_length=140)
    slug: str | None = Field(default=None, min_length=1, max_length=160)
    banner_url: str | None = Field(default=None, max_length=500)
    description: str | None = None
    starts_at: datetime | None = None
    ends_at: datetime | None = None
    is_active: bool = True
    show_on_home: bool = False
    home_position: int = Field(default=0, ge=0)
    seo: CollectionSeoSchema | None = None

    @field_validator("name")
    @classmethod
    def clean_name(cls, value: str) -> str:
        cleaned = value.strip()
        if len(cleaned) < 2:
            raise ValueError("Collection name must be at least 2 characters long.")
        return cleaned

    @field_validator("slug", "banner_url", "description")
    @classmethod
    def clean_optional(cls, value: str | None) -> str | None:
        return _clean_optional_text(value)

    @field_validator("starts_at", "ends_at")
    @classmethod
    def normalize_utc(cls, value: datetime | None) -> datetime | None:
        if value is None:
            return None
        return _ensure_utc(value)

    @model_validator(mode="after")
    def validate_date_window(self) -> CollectionCreateRequest:
        if (
            self.starts_at is not None
            and self.ends_at is not None
            and self.ends_at < self.starts_at
        ):
            raise ValueError("ends_at must be greater than or equal to starts_at.")
        return self


class CollectionUpdateRequest(BaseModel):
    """Partial update collection payload."""

    name: str | None = Field(default=None, min_length=2, max_length=140)
    slug: str | None = Field(default=None, min_length=1, max_length=160)
    banner_url: str | None = Field(default=None, max_length=500)
    description: str | None = None
    starts_at: datetime | None = None
    ends_at: datetime | None = None
    is_active: bool | None = None
    show_on_home: bool | None = None
    home_position: int | None = Field(default=None, ge=0)
    seo: CollectionSeoSchema | None = None

    @field_validator("name")
    @classmethod
    def clean_name(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        if len(cleaned) < 2:
            raise ValueError("Collection name must be at least 2 characters long.")
        return cleaned

    @field_validator("slug", "banner_url", "description")
    @classmethod
    def clean_optional(cls, value: str | None) -> str | None:
        return _clean_optional_text(value)

    @field_validator("starts_at", "ends_at")
    @classmethod
    def normalize_utc(cls, value: datetime | None) -> datetime | None:
        if value is None:
            return None
        return _ensure_utc(value)

    @model_validator(mode="after")
    def validate_date_window(self) -> CollectionUpdateRequest:
        if (
            self.starts_at is not None
            and self.ends_at is not None
            and self.ends_at < self.starts_at
        ):
            raise ValueError("ends_at must be greater than or equal to starts_at.")
        return self


class CollectionProductsAssignRequest(BaseModel):
    """Ordered list of product IDs assigned to a collection."""

    product_ids: list[int] = Field(default_factory=list)
    sort_by_newest: bool = False

    @field_validator("product_ids")
    @classmethod
    def validate_unique_positive_ids(cls, value: list[int]) -> list[int]:
        seen: set[int] = set()
        for product_id in value:
            if product_id < 1:
                raise ValueError("Product IDs must be positive integers.")
            if product_id in seen:
                raise ValueError(f"Duplicate product ID '{product_id}' in product_ids.")
            seen.add(product_id)
        return value


class CollectionProductSummaryResponse(BaseModel):
    """Admin summary of a product linked to a collection (never exposes unit_cost)."""

    id: int
    name: str
    slug: str
    price: Decimal
    offer_price: Decimal | None
    primary_image_url: str | None
    is_active: bool
    position: int
    in_stock: bool
    best_selling_pin: bool
    created_at: datetime


class CollectionResponse(BaseModel):
    """Admin collection representation with assigned product count."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str
    slug: str
    banner_url: str | None
    description: str | None
    starts_at: datetime | None
    ends_at: datetime | None
    is_active: bool
    show_on_home: bool
    home_position: int
    seo: CollectionSeoSchema | None
    product_count: int
    created_at: datetime
    updated_at: datetime


class CollectionDetailResponse(CollectionResponse):
    """Admin collection detail including ordered assigned products."""

    products: list[CollectionProductSummaryResponse] = Field(default_factory=list)


class CollectionListResponse(BaseModel):
    """Paginated admin collection list response."""

    items: list[CollectionResponse]
    total: int
    page: int
    page_size: int


class ProductBadgeSchema(BaseModel):
    """Single resolved badge for a storefront product card."""

    type: BadgeType
    label: str
    discount_percent: int | None = None


class PublicProductCardResponse(BaseModel):
    """Public storefront product card (never exposes unit_cost)."""

    id: int
    name: str
    slug: str
    price: Decimal
    offer_price: Decimal | None
    primary_image_url: str | None
    badge: ProductBadgeSchema | None
    in_stock: bool
    available_stock: int | None
    best_selling_pin: bool


class PublicProductListResponse(BaseModel):
    """Paginated public storefront product cards."""

    items: list[PublicProductCardResponse]
    total: int
    page: int
    page_size: int


class ProductAutocompleteResponse(BaseModel):
    """Compact autocomplete results for the storefront search box."""

    query: str
    items: list[PublicProductCardResponse]


class PublicCollectionResponse(BaseModel):
    """Public storefront collection summary."""

    id: int
    name: str
    slug: str
    banner_url: str | None
    description: str | None
    starts_at: datetime | None
    ends_at: datetime | None
    show_on_home: bool
    home_position: int
    seo: CollectionSeoSchema | None
    product_count: int


class PublicCollectionDetailResponse(PublicCollectionResponse):
    """Public storefront collection detail with active product cards."""

    products: list[PublicProductCardResponse] = Field(default_factory=list)


class AutomaticGroupResponse(BaseModel):
    """Paginated response for Offers, New Arrivals, or Best Selling automatic groups."""

    key: AutomaticGroupKey
    title: str
    items: list[PublicProductCardResponse]
    total: int
    page: int
    page_size: int

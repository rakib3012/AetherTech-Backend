"""Pydantic v2 schemas for CMS (banners, pages, FAQs), reviews, and contact messages."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

BannerPlacement = Literal["hero", "promo"]


# ---------------------------------------------------------------------------
# Banners
# ---------------------------------------------------------------------------


class BannerCreateRequest(BaseModel):
    """Payload for creating a storefront banner."""

    model_config = ConfigDict(extra="forbid")

    title: str = Field(min_length=1, max_length=200)
    subtitle: str | None = Field(default=None, max_length=300)
    image_url: str = Field(min_length=1, max_length=500)
    link_url: str | None = Field(default=None, max_length=500)
    placement: BannerPlacement = "hero"
    sort_order: int = 0
    is_active: bool = True

    @field_validator("title", "image_url")
    @classmethod
    def clean_required(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("This field cannot be blank.")
        return cleaned

    @field_validator("subtitle", "link_url")
    @classmethod
    def clean_optional(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        return cleaned or None


class BannerUpdateRequest(BaseModel):
    """Payload for partially updating a storefront banner."""

    model_config = ConfigDict(extra="forbid")

    title: str | None = Field(default=None, min_length=1, max_length=200)
    subtitle: str | None = Field(default=None, max_length=300)
    image_url: str | None = Field(default=None, min_length=1, max_length=500)
    link_url: str | None = Field(default=None, max_length=500)
    placement: BannerPlacement | None = None
    sort_order: int | None = None
    is_active: bool | None = None

    @field_validator("title", "image_url")
    @classmethod
    def clean_non_blank(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("This field cannot be blank.")
        return cleaned

    @field_validator("subtitle", "link_url")
    @classmethod
    def clean_optional(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        return cleaned or None


class BannerResponse(BaseModel):
    """Serialized banner representation."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    title: str
    subtitle: str | None
    image_url: str
    link_url: str | None
    placement: BannerPlacement
    sort_order: int
    is_active: bool
    created_at: datetime
    updated_at: datetime


class BannerListResponse(BaseModel):
    """Paginated banner list response."""

    items: list[BannerResponse]
    total: int
    page: int
    page_size: int


# ---------------------------------------------------------------------------
# Pages
# ---------------------------------------------------------------------------


class PageUpdateRequest(BaseModel):
    """Payload for updating (or upserting) a static CMS page."""

    model_config = ConfigDict(extra="forbid")

    title: str | None = Field(default=None, min_length=1, max_length=200)
    content: str | None = None
    seo: dict[str, Any] | None = None
    is_active: bool | None = None

    @field_validator("title")
    @classmethod
    def clean_title(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Page title cannot be blank.")
        return cleaned


class PageResponse(BaseModel):
    """Serialized static page representation."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    slug: str
    title: str
    content: str
    seo: dict[str, Any] | None
    is_active: bool
    created_at: datetime
    updated_at: datetime


class PageListResponse(BaseModel):
    """Paginated static page list response."""

    items: list[PageResponse]
    total: int
    page: int
    page_size: int


# ---------------------------------------------------------------------------
# FAQs
# ---------------------------------------------------------------------------


class FaqCreateRequest(BaseModel):
    """Payload for creating an FAQ entry."""

    model_config = ConfigDict(extra="forbid")

    question: str = Field(min_length=2, max_length=300)
    answer: str = Field(min_length=2)
    category: str | None = Field(default=None, max_length=100)
    sort_order: int = 0
    is_active: bool = True

    @field_validator("question", "answer")
    @classmethod
    def clean_required(cls, value: str) -> str:
        cleaned = value.strip()
        if len(cleaned) < 2:
            raise ValueError("Field must be at least 2 characters long.")
        return cleaned

    @field_validator("category")
    @classmethod
    def clean_category(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        return cleaned or None


class FaqUpdateRequest(BaseModel):
    """Payload for partially updating an FAQ entry."""

    model_config = ConfigDict(extra="forbid")

    question: str | None = Field(default=None, min_length=2, max_length=300)
    answer: str | None = Field(default=None, min_length=2)
    category: str | None = Field(default=None, max_length=100)
    sort_order: int | None = None
    is_active: bool | None = None

    @field_validator("question", "answer")
    @classmethod
    def clean_non_blank(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        if len(cleaned) < 2:
            raise ValueError("Field must be at least 2 characters long.")
        return cleaned

    @field_validator("category")
    @classmethod
    def clean_category(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        return cleaned or None


class FaqResponse(BaseModel):
    """Serialized FAQ entry."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    question: str
    answer: str
    category: str | None
    sort_order: int
    is_active: bool
    created_at: datetime
    updated_at: datetime


class FaqListResponse(BaseModel):
    """Paginated FAQ list response."""

    items: list[FaqResponse]
    total: int
    page: int
    page_size: int


# ---------------------------------------------------------------------------
# Reviews
# ---------------------------------------------------------------------------


class ReviewCreateRequest(BaseModel):
    """Payload for an admin-added product review."""

    model_config = ConfigDict(extra="forbid")

    product_id: int = Field(ge=1)
    name: str = Field(min_length=2, max_length=120)
    rating: int = Field(ge=1, le=5)
    text: str = Field(min_length=2, max_length=2000)
    order_id: int | None = Field(default=None, ge=1)
    is_active: bool = True

    @field_validator("name", "text")
    @classmethod
    def clean_required(cls, value: str) -> str:
        cleaned = value.strip()
        if len(cleaned) < 2:
            raise ValueError("Field must be at least 2 characters long.")
        return cleaned


class ReviewUpdateRequest(BaseModel):
    """Payload for partially updating an admin-added review."""

    model_config = ConfigDict(extra="forbid")

    product_id: int | None = Field(default=None, ge=1)
    name: str | None = Field(default=None, min_length=2, max_length=120)
    rating: int | None = Field(default=None, ge=1, le=5)
    text: str | None = Field(default=None, min_length=2, max_length=2000)
    order_id: int | None = Field(default=None, ge=1)
    is_active: bool | None = None

    @field_validator("name", "text")
    @classmethod
    def clean_non_blank(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        if len(cleaned) < 2:
            raise ValueError("Field must be at least 2 characters long.")
        return cleaned


class AdminReviewResponse(BaseModel):
    """Admin review representation including computed verified purchase badge."""

    id: int
    product_id: int
    product_name: str
    product_slug: str
    category_id: int
    name: str
    rating: int
    text: str
    order_id: int | None
    is_verified_purchase: bool
    is_active: bool
    created_at: datetime
    updated_at: datetime


class AdminReviewListResponse(BaseModel):
    """Paginated admin reviews list."""

    items: list[AdminReviewResponse]
    total: int
    page: int
    page_size: int


class PublicReviewItem(BaseModel):
    """Public storefront review item."""

    id: int
    product_id: int
    product_name: str
    product_slug: str
    category_id: int
    name: str
    rating: int
    text: str
    is_verified_purchase: bool
    created_at: datetime


class PublicReviewCategorySummary(BaseModel):
    """Review count grouped by product category."""

    category_id: int
    category_name: str
    category_slug: str
    review_count: int


class PublicReviewListResponse(BaseModel):
    """Paginated public reviews with rating summary and category breakdown."""

    items: list[PublicReviewItem]
    total: int
    page: int
    page_size: int
    average_rating: float
    total_reviews: int
    categories: list[PublicReviewCategorySummary] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# Contact Messages
# ---------------------------------------------------------------------------


class ContactMessageCreateRequest(BaseModel):
    """Public contact form payload with hidden honeypot field."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=2, max_length=120)
    phone: str = Field(min_length=11, max_length=20)
    message: str = Field(min_length=5, max_length=2000)
    website: str | None = Field(default=None, max_length=200)

    @field_validator("name")
    @classmethod
    def clean_name(cls, value: str) -> str:
        cleaned = value.strip()
        if len(cleaned) < 2:
            raise ValueError("Name must be at least 2 characters long.")
        return cleaned

    @field_validator("message")
    @classmethod
    def clean_message(cls, value: str) -> str:
        cleaned = value.strip()
        if len(cleaned) < 5:
            raise ValueError("Message must be at least 5 characters long.")
        return cleaned


class ContactMessageCreateResponse(BaseModel):
    """Neutral confirmation returned for public contact submissions."""

    message: str

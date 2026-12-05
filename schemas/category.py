"""Pydantic v2 schemas for Category admin CRUD and public storefront endpoints."""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field, field_validator


def _clean_optional_text(value: str | None) -> str | None:
    if value is None:
        return None
    cleaned = value.strip()
    return cleaned or None


class CategoryCreateRequest(BaseModel):
    """Create category payload."""

    name: str = Field(..., min_length=2, max_length=120)
    slug: str | None = Field(default=None, min_length=1, max_length=140)
    parent_id: int | None = Field(default=None, ge=1)
    image_url: str | None = Field(default=None, max_length=500)
    is_active: bool = True
    sort_order: int = Field(default=0, ge=0)

    @field_validator("name")
    @classmethod
    def clean_name(cls, value: str) -> str:
        cleaned = value.strip()
        if len(cleaned) < 2:
            raise ValueError("Category name must be at least 2 characters long.")
        return cleaned

    @field_validator("slug", "image_url")
    @classmethod
    def clean_optional(cls, value: str | None) -> str | None:
        return _clean_optional_text(value)


class CategoryUpdateRequest(BaseModel):
    """Partial update category payload."""

    name: str | None = Field(default=None, min_length=2, max_length=120)
    slug: str | None = Field(default=None, min_length=1, max_length=140)
    parent_id: int | None = Field(default=None, ge=1)
    image_url: str | None = Field(default=None, max_length=500)
    is_active: bool | None = None
    sort_order: int | None = Field(default=None, ge=0)

    @field_validator("name")
    @classmethod
    def clean_name(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        if len(cleaned) < 2:
            raise ValueError("Category name must be at least 2 characters long.")
        return cleaned

    @field_validator("slug", "image_url")
    @classmethod
    def clean_optional(cls, value: str | None) -> str | None:
        return _clean_optional_text(value)


class CategoryResponse(BaseModel):
    """Category detail/item representation."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    parent_id: int | None
    name: str
    slug: str
    image_url: str | None
    is_active: bool
    sort_order: int
    created_at: datetime
    updated_at: datetime


class CategoryListResponse(BaseModel):
    """Paginated category list response."""

    items: list[CategoryResponse]
    total: int
    page: int
    page_size: int


class CategoryTreeNodeResponse(BaseModel):
    """Nested category node for public storefront navigation."""

    id: int
    parent_id: int | None
    name: str
    slug: str
    image_url: str | None
    sort_order: int
    children: list[CategoryTreeNodeResponse] = Field(default_factory=list)

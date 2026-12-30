"""Pydantic v2 schemas for public incomplete checkout capture and admin follow-up (T24)."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator


class IncompleteOrderCartItem(BaseModel):
    """Snapshot of a single cart line captured from an unfinished checkout."""

    model_config = ConfigDict(extra="ignore")

    variant_id: int | None = None
    product_id: int | None = None
    product_name: str = Field(..., min_length=1, max_length=200)
    sku: str | None = Field(default=None, max_length=80)
    quantity: int = Field(default=1, ge=1, le=999)
    unit_price: Decimal | None = Field(default=None, ge=Decimal("0.00"))

    @field_validator("product_name", "sku")
    @classmethod
    def _strip_optional_text(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        return cleaned or None

    @field_validator("product_name")
    @classmethod
    def _require_non_empty_name(cls, value: str | None) -> str:
        if not value:
            raise ValueError("product_name must not be empty.")
        return value


class IncompleteOrderCaptureRequest(BaseModel):
    """Public checkout capture payload for unfinished checkouts."""

    model_config = ConfigDict(extra="forbid")

    session_id: str = Field(..., min_length=8, max_length=64)
    phone: str = Field(..., min_length=11, max_length=20)
    name: str | None = Field(default=None, max_length=120)
    district: str | None = Field(default=None, max_length=120)
    thana: str | None = Field(default=None, max_length=120)
    address: str | None = Field(default=None, max_length=1000)
    cart: list[IncompleteOrderCartItem] = Field(default_factory=list, max_length=50)
    website: str | None = Field(default=None, max_length=200)

    @field_validator("session_id", "phone")
    @classmethod
    def _strip_required_text(cls, value: str) -> str:
        return value.strip()

    @field_validator("name", "district", "thana", "address")
    @classmethod
    def _strip_nullable_text(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        return cleaned or None


class IncompleteOrderCaptureResponse(BaseModel):
    """Minimal acknowledgement for public incomplete checkout capture."""

    saved: bool
    id: int | None = None


class AdminIncompleteOrderItem(BaseModel):
    """Admin follow-up view of a single unconverted incomplete checkout."""

    id: int
    session_id: str
    phone: str
    name: str | None
    district: str | None
    thana: str | None
    address: str | None
    cart: list[dict[str, Any]]
    last_seen_at: datetime
    created_at: datetime


class AdminIncompleteOrderListResponse(BaseModel):
    """Paginated list of unconverted incomplete checkouts for the Admin Incomplete tab."""

    items: list[AdminIncompleteOrderItem]
    total: int
    page: int
    page_size: int


class AdminIncompleteOrderCleanupResponse(BaseModel):
    """Result of purging expired unconverted incomplete checkout records."""

    deleted_count: int
    retention_days: int

"""Pydantic v2 schemas for customer dashboard addresses, orders, and cancel requests."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator


def _clean_required_text(value: str) -> str:
    cleaned = value.strip()
    if not cleaned:
        raise ValueError("This field cannot be blank.")
    return cleaned


class AddressCreateRequest(BaseModel):
    """Payload for saving a new delivery address on a customer account."""

    model_config = ConfigDict(extra="forbid")

    district: str = Field(min_length=1, max_length=120)
    thana: str = Field(min_length=1, max_length=120)
    address: str = Field(min_length=1, max_length=1000)
    is_default: bool = False

    @field_validator("district", "thana", "address")
    @classmethod
    def clean_location_fields(cls, value: str) -> str:
        return _clean_required_text(value)


class AddressUpdateRequest(BaseModel):
    """Payload for partially updating an existing saved delivery address."""

    model_config = ConfigDict(extra="forbid")

    district: str | None = Field(default=None, min_length=1, max_length=120)
    thana: str | None = Field(default=None, min_length=1, max_length=120)
    address: str | None = Field(default=None, min_length=1, max_length=1000)
    is_default: bool | None = None

    @field_validator("district", "thana", "address")
    @classmethod
    def clean_optional_location_fields(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _clean_required_text(value)


class AddressResponse(BaseModel):
    """Customer-owned saved delivery address representation."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    district: str
    thana: str
    address: str
    is_default: bool
    created_at: datetime
    updated_at: datetime


class CustomerOrderSummaryItem(BaseModel):
    """Compact summary row for a logged-in customer's own order list."""

    id: int
    order_number: str
    status: str
    item_count: int
    subtotal: Decimal
    discount: Decimal
    delivery_charge: Decimal
    total: Decimal
    payment_method: str
    created_at: datetime


class CustomerOrderListResponse(BaseModel):
    """Paginated list of orders placed by the logged-in customer."""

    items: list[CustomerOrderSummaryItem]
    total: int
    page: int
    page_size: int


class CustomerOrderItemResponse(BaseModel):
    """Immutable item snapshot shown on customer order detail."""

    id: int
    name: str
    sku: str
    attributes: dict[str, str]
    price: Decimal
    qty: int
    line_total: Decimal


class CustomerOrderTimelineEntry(BaseModel):
    """Customer-safe timeline entry (excludes internal admin identity and notes)."""

    id: int
    from_status: str | None
    to_status: str
    note: str | None
    created_at: datetime


class CustomerOrderDetailResponse(BaseModel):
    """Customer-safe detail view of an order placed while logged in."""

    id: int
    order_number: str
    status: str
    name: str
    phone: str
    district: str
    thana: str
    address: str
    note: str | None
    subtotal: Decimal
    discount: Decimal
    coupon_code: str | None = None
    coupon_discount: Decimal = Decimal("0.00")
    delivery_charge: Decimal
    delivery_reason: Literal["zone_rate", "product_rate", "free"]
    total: Decimal
    payment_method: str
    created_at: datetime
    updated_at: datetime
    items: list[CustomerOrderItemResponse]
    timeline: list[CustomerOrderTimelineEntry]
    can_request_cancel: bool
    cancel_requested: bool


class CustomerCancelRequestPayload(BaseModel):
    """Optional customer-supplied reason when requesting order cancellation."""

    model_config = ConfigDict(extra="forbid")

    reason: str | None = Field(default=None, max_length=500)

    @field_validator("reason")
    @classmethod
    def clean_reason(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        return cleaned or None


class CustomerCancelRequestResponse(BaseModel):
    """Confirmation that a cancellation request was recorded for admin review."""

    order_number: str
    status: str
    cancel_requested: bool
    message: str

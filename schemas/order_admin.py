"""Pydantic v2 schemas for admin order list, detail, transitions, notes and RMA."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from schemas.courier import ConsignmentRead

AdminOrderStatus = Literal[
    "Pending",
    "Confirmed",
    "Hold",
    "Sent to courier",
    "Shipped",
    "Delivered",
    "Returned",
    "Cancelled",
    "Fake",
]
OrderReturnReason = Literal["doa", "wrong_item", "changed_mind", "warranty_claim", "other"]
OrderReturnOutcome = Literal["replaced", "refunded", "rejected", "pending"]
DeliveryZone = Literal["dhaka", "outside_dhaka"]
CALL_LOG_OUTCOMES = Literal[
    "confirmed",
    "no_answer",
    "unreachable",
    "callback_requested",
    "cancelled_by_customer",
    "wrong_number",
]


def _clean_required_text(value: str, *, field_name: str) -> str:
    cleaned = value.strip()
    if not cleaned:
        raise ValueError(f"{field_name} cannot be blank.")
    return cleaned


def _clean_optional_note(value: str | None) -> str | None:
    if value is None:
        return None
    cleaned = value.strip()
    return cleaned or None


class AdminOrderListItem(BaseModel):
    """Compact order row for the admin list."""

    id: int
    order_number: str
    status: AdminOrderStatus
    name: str
    phone: str
    district: str
    thana: str
    total: Decimal
    payment_method: str
    item_count: int
    cancel_requested: bool = False
    risk_score: int | None = None
    risk_band: str | None = None
    risk_reasons: list[str] = Field(default_factory=list)
    external_ratio: Decimal | None = None
    duplicate_of_id: int | None = None
    duplicate_of_order_number: str | None = None
    created_at: datetime


class AdminOrderListResponse(BaseModel):
    """Paginated admin order list with total count."""

    items: list[AdminOrderListItem]
    total: int
    page: int
    page_size: int


class AdminOrderItemResponse(BaseModel):
    """Immutable checkout-time item snapshot."""

    id: int
    variant_id: int
    name: str
    sku: str
    attributes: dict[str, Any]
    price: Decimal
    qty: int
    line_total: Decimal


class AdminOrderNoteResponse(BaseModel):
    """Internal staff note on an order."""

    id: int
    admin_id: int
    admin_name: str
    note: str
    created_at: datetime


class AdminOrderCallLogResponse(BaseModel):
    """One immutable confirmation call log entry recorded by staff."""

    id: int
    order_id: int
    admin_id: int
    admin_name: str
    outcome: CALL_LOG_OUTCOMES
    note: str | None
    called_at: datetime
    created_at: datetime


class AdminOrderTimelineEventResponse(BaseModel):
    """Unified chronological timeline event merging status changes, notes, and call logs."""

    event_type: Literal["status_change", "note", "call_log"]
    id: int
    created_at: datetime
    actor_name: str | None
    summary: str
    detail: str | None
    from_status: str | None = None
    to_status: str | None = None
    outcome: str | None = None
    admin_id: int | None = None
    admin_name: str | None = None
    note: str | None = None


class AdminOrderTimelineEntry(BaseModel):
    """One status transition entry in the order timeline."""

    id: int
    from_status: str | None
    to_status: str
    admin_id: int | None
    admin_name: str | None
    note: str | None
    created_at: datetime


class AdminOrderReturnResponse(BaseModel):
    """Minimal RMA record attached to an order item."""

    id: int
    order_item_id: int
    item_name: str
    item_sku: str
    reason: OrderReturnReason
    note: str | None
    outcome: OrderReturnOutcome
    created_by: int
    created_by_name: str
    restocked: bool
    created_at: datetime
    updated_at: datetime


class AdminOrderRiskReason(BaseModel):
    """One human-readable reason entry from a stored risk assessment."""

    code: str | None = None
    label: str
    points: int | None = None


class AdminOrderRiskAssessmentResponse(BaseModel):
    """Stored risk score, band, reasons, and external ratio for an order."""

    score: int
    band: str
    reasons: list[AdminOrderRiskReason]
    external_ratio: Decimal | None = None
    created_at: datetime


class AdminOrderDeliveryTrustResponse(BaseModel):
    """Customer delivery history, cached external courier ratio, and trust signals."""

    total_orders: int
    delivered_count: int
    returned_count: int
    cancelled_count: int
    fake_count: int
    own_delivery_ratio: Decimal | None = None
    external_ratio: Decimal | None = None
    external_total_parcels: int | None = None
    external_delivered_parcels: int | None = None
    external_cancelled_parcels: int | None = None
    external_provider_status: str | None = None
    is_blacklisted: bool = False
    is_whitelisted: bool = False
    customer_segment: str | None = None


class AdminOrderLinkedDuplicateResponse(BaseModel):
    """Summary of a duplicate order linked to this original order."""

    id: int
    order_number: str
    status: AdminOrderStatus
    total: Decimal
    created_at: datetime


class AdminOrderDetailResponse(BaseModel):
    """Full admin order detail with items, notes, timeline, RMA and allowed transitions."""

    id: int
    order_number: str
    status: AdminOrderStatus
    name: str
    phone: str
    district: str
    thana: str
    address: str
    note: str | None
    offers_opt_in: bool
    subtotal: Decimal
    discount: Decimal
    coupon_code: str | None = None
    coupon_discount: Decimal = Decimal("0.00")
    delivery_charge: Decimal
    delivery_reason: Literal["zone_rate", "product_rate", "free"]
    total: Decimal
    payment_method: str
    ip: str | None
    user_agent: str | None
    duplicate_of_id: int | None
    duplicate_of_order_number: str | None
    linked_duplicates: list[AdminOrderLinkedDuplicateResponse] = Field(default_factory=list)
    created_at: datetime
    updated_at: datetime
    items: list[AdminOrderItemResponse]
    notes: list[AdminOrderNoteResponse]
    call_logs: list[AdminOrderCallLogResponse] = Field(default_factory=list)
    timeline: list[AdminOrderTimelineEventResponse]
    returns: list[AdminOrderReturnResponse]
    allowed_transitions: list[AdminOrderStatus]
    confirm_requires_call_log: bool = False
    confirm_blocked_reason: str | None = None
    cancel_requested: bool = False
    cancel_request_note: str | None = None
    consignment: ConsignmentRead | None = None
    risk_assessment: AdminOrderRiskAssessmentResponse | None = None
    delivery_trust: AdminOrderDeliveryTrustResponse | None = None


class AdminOrderStatusUpdateRequest(BaseModel):
    """Target status and optional transition note."""

    status: AdminOrderStatus
    note: str | None = Field(default=None, max_length=1000)

    @field_validator("note")
    @classmethod
    def clean_note(cls, value: str | None) -> str | None:
        return _clean_optional_note(value)


class AdminOrderDuplicateMergeRequest(BaseModel):
    """Merge a duplicate order into an original order and cancel the duplicate."""

    model_config = ConfigDict(extra="forbid")

    target_order_id: int | None = Field(default=None, ge=1)
    note: str | None = Field(default=None, max_length=1000)

    @field_validator("note")
    @classmethod
    def clean_note(cls, value: str | None) -> str | None:
        return _clean_optional_note(value)


class AdminOrderDuplicateCancelRequest(BaseModel):
    """Cancel a duplicate order through the state machine and stock rules."""

    model_config = ConfigDict(extra="forbid")

    note: str | None = Field(default=None, max_length=1000)

    @field_validator("note")
    @classmethod
    def clean_note(cls, value: str | None) -> str | None:
        return _clean_optional_note(value)


class AdminOrderEditRequest(BaseModel):
    """Limited edit payload for admin order detail."""

    name: str | None = Field(default=None, max_length=120)
    phone: str | None = Field(default=None, max_length=20)
    district: str | None = Field(default=None, max_length=120)
    thana: str | None = Field(default=None, max_length=120)
    address: str | None = Field(default=None, max_length=1000)
    note: str | None = Field(default=None, max_length=1000)
    discount: Decimal | None = Field(default=None, ge=Decimal("0.00"))
    delivery_charge: Decimal | None = Field(default=None, ge=Decimal("0.00"))

    @field_validator("note")
    @classmethod
    def clean_note(cls, value: str | None) -> str | None:
        return _clean_optional_note(value)


class AdminOrderNoteCreateRequest(BaseModel):
    """New internal note text."""

    model_config = ConfigDict(extra="forbid")

    note: str = Field(min_length=1, max_length=1000)

    @field_validator("note")
    @classmethod
    def clean_note(cls, value: str) -> str:
        return _clean_required_text(value, field_name="Note")


class AdminOrderCallLogCreateRequest(BaseModel):
    """Record a staff confirmation call attempt against an order."""

    model_config = ConfigDict(extra="forbid")

    outcome: CALL_LOG_OUTCOMES
    note: str | None = Field(default=None, max_length=1000)

    @field_validator("note")
    @classmethod
    def clean_note(cls, value: str | None) -> str | None:
        return _clean_optional_note(value)


class AdminOrderReturnCreateRequest(BaseModel):
    """Create a minimal RMA record without changing order status."""

    model_config = ConfigDict(extra="forbid")

    order_item_id: int = Field(ge=1)
    reason: OrderReturnReason
    note: str | None = Field(default=None, max_length=1000)
    outcome: OrderReturnOutcome = "pending"

    @field_validator("note")
    @classmethod
    def clean_note(cls, value: str | None) -> str | None:
        return _clean_optional_note(value)


class AdminOrderReturnUpdateRequest(BaseModel):
    """Edit reason, note or outcome of an existing RMA record."""

    model_config = ConfigDict(extra="forbid")

    reason: OrderReturnReason | None = None
    note: str | None = Field(default=None, max_length=1000)
    outcome: OrderReturnOutcome | None = None

    @field_validator("note")
    @classmethod
    def clean_note(cls, value: str | None) -> str | None:
        return _clean_optional_note(value)


class AdminOrderCustomItemRequest(BaseModel):
    """Variant and quantity for staff-created custom orders."""

    model_config = ConfigDict(extra="forbid")

    variant_id: int = Field(ge=1)
    quantity: int = Field(ge=1, le=999)


class AdminOrderCustomCreateRequest(BaseModel):
    """Staff-created COD order; totals are still computed by the server."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=2, max_length=120)
    phone: str = Field(min_length=11, max_length=20)
    district: str = Field(min_length=1, max_length=120)
    thana: str = Field(min_length=1, max_length=120)
    address: str = Field(min_length=1, max_length=1000)
    note: str | None = Field(default=None, max_length=1000)
    delivery_zone: DeliveryZone
    items: list[AdminOrderCustomItemRequest] = Field(min_length=1, max_length=100)
    offers_opt_in: bool = False

    @field_validator("name")
    @classmethod
    def clean_name(cls, value: str) -> str:
        cleaned = value.strip()
        if len(cleaned) < 2:
            raise ValueError("Name must be at least 2 characters long.")
        return cleaned

    @field_validator("district", "thana", "address")
    @classmethod
    def clean_location(cls, value: str) -> str:
        return _clean_required_text(value, field_name="This field")

    @field_validator("note")
    @classmethod
    def clean_note(cls, value: str | None) -> str | None:
        return _clean_optional_note(value)

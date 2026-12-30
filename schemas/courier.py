"""Pydantic v2 schemas for Steadfast courier consignments, webhooks, polling, and COD."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

CourierEventSource = Literal["create", "webhook", "poll"]
ReconciledFilter = Literal["all", "reconciled", "unreconciled", "discrepancy"]


def _clean_optional_note(value: str | None) -> str | None:
    if value is None:
        return None
    cleaned = value.strip()
    return cleaned or None


class CourierEventRead(BaseModel):
    """One recorded courier event from consignment creation, webhook, or poll."""

    id: int
    consignment_id: int
    source: CourierEventSource
    raw_status: str
    mapped_status: str | None
    payload: dict[str, Any] | None
    received_at: datetime


class ConsignmentRead(BaseModel):
    """Full consignment detail including COD reconciliation fields and courier event log."""

    id: int
    order_id: int
    courier: str
    consignment_id: str
    tracking_code: str | None
    raw_status: str
    mapped_status: str | None
    cod_amount: Decimal
    collected_amount: Decimal | None
    discrepancy_amount: Decimal | None
    reconciled_at: datetime | None
    reconciled_by_admin_id: int | None
    reconciled_by_name: str | None = None
    reconciliation_note: str | None
    last_synced_at: datetime | None
    created_at: datetime
    updated_at: datetime
    events: list[CourierEventRead] = Field(default_factory=list)


class ConsignmentListItem(BaseModel):
    """Summary row for the admin courier & COD reconciliation table."""

    id: int
    order_id: int
    order_number: str
    order_status: str
    customer_name: str
    customer_phone: str
    courier: str
    consignment_id: str
    tracking_code: str | None
    raw_status: str
    mapped_status: str | None
    cod_amount: Decimal
    collected_amount: Decimal | None
    discrepancy_amount: Decimal | None
    reconciled_at: datetime | None
    reconciled_by_name: str | None
    reconciliation_note: str | None
    last_synced_at: datetime | None
    created_at: datetime


class ConsignmentCodSummary(BaseModel):
    """Aggregate Decimal COD reconciliation totals for the current filtered list."""

    total_cod_amount: Decimal
    total_collected_amount: Decimal
    pending_cod_amount: Decimal
    unreconciled_count: int
    reconciled_count: int
    discrepancy_count: int


class ConsignmentListResponse(BaseModel):
    """Paginated consignment list with COD reconciliation summary."""

    items: list[ConsignmentListItem]
    total: int
    page: int
    page_size: int
    summary: ConsignmentCodSummary


class ReconcileConsignmentRequest(BaseModel):
    """Record collected COD amount for a consignment."""

    model_config = ConfigDict(extra="forbid")

    collected_amount: Decimal = Field(ge=Decimal("0.00"))
    note: str | None = Field(default=None, max_length=1000)

    @field_validator("note")
    @classmethod
    def clean_note(cls, value: str | None) -> str | None:
        return _clean_optional_note(value)


class SyncActiveResponse(BaseModel):
    """Summary counts from polling all active (non-final) consignments."""

    checked: int
    updated: int
    failed: int


class SteadfastWebhookPayload(BaseModel):
    """Tolerant payload schema for Steadfast delivery status webhooks."""

    model_config = ConfigDict(extra="allow")

    consignment_id: int | str | None = None
    invoice: str | None = None
    tracking_code: str | None = None
    status: str | None = None
    delivery_status: str | None = None
    cod_amount: Decimal | int | float | str | None = None
    delivery_charge: Decimal | int | float | str | None = None
    tracking_message: str | None = None
    updated_at: str | None = None


class SteadfastWebhookResponse(BaseModel):
    """Acknowledgement returned to Steadfast after idempotent webhook processing."""

    status: str
    consignment_id: str
    raw_status: str
    mapped_status: str | None
    order_status: str

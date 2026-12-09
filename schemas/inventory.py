"""Pydantic v2 schemas for Admin Inventory, Stock Ledger, Soft Lock Settings, and SKU Sync."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

StockLedgerReason = Literal[
    "initial_stock",
    "stock_in",
    "bulk_stock_in",
    "adjustment",
    "damage",
    "order_confirm",
    "order_cancel_restore",
    "order_fake_restore",
    "return_restock",
]

StockAdjustReason = Literal["adjustment", "damage"]


def _clean_non_empty(value: str, *, field_name: str) -> str:
    cleaned = value.strip()
    if not cleaned:
        raise ValueError(f"{field_name} cannot be empty.")
    return cleaned


def _clean_optional_note(value: str | None) -> str | None:
    if value is None:
        return None
    cleaned = value.strip()
    return cleaned or None


class InventoryVariantItemResponse(BaseModel):
    """Inventory variant overview item; unit_cost is redacted to None without inventory:cost."""

    model_config = ConfigDict(from_attributes=True)

    variant_id: int
    product_id: int
    product_name: str
    product_slug: str
    product_is_active: bool
    category_id: int
    brand_id: int | None
    sku: str
    options: dict[str, str]
    price: Decimal
    stock: int
    reserved_qty: int
    available_stock: int
    track_stock: bool
    low_stock_alert: int
    is_low_stock: bool
    unit_cost: Decimal | None
    is_active: bool
    updated_at: datetime


class InventoryOverviewKpis(BaseModel):
    """Summary KPI counts for the inventory overview screen."""

    total_variants: int
    tracked_variants: int
    total_physical_units: int
    total_reserved_units: int
    low_stock_count: int
    out_of_stock_count: int
    total_stock_value: Decimal | None


class InventoryOverviewResponse(BaseModel):
    """Paginated inventory overview with KPI counts."""

    kpis: InventoryOverviewKpis
    items: list[InventoryVariantItemResponse]
    total: int
    page: int
    page_size: int


class InventoryAlertListResponse(BaseModel):
    """Paginated low-stock alert list."""

    items: list[InventoryVariantItemResponse]
    total: int
    page: int
    page_size: int


class StockLedgerItemResponse(BaseModel):
    """Immutable stock ledger entry representation."""

    id: int
    variant_id: int
    product_id: int
    product_name: str
    sku: str
    delta: int
    reason: StockLedgerReason
    note: str | None
    order_id: int | None
    approval_id: int | None
    admin_id: int | None
    admin_name: str | None
    stock_after: int
    created_at: datetime


class StockLedgerListResponse(BaseModel):
    """Paginated stock ledger list."""

    items: list[StockLedgerItemResponse]
    total: int
    page: int
    page_size: int


class StockInRequest(BaseModel):
    """Single-variant stock-in request."""

    variant_id: int = Field(..., ge=1)
    quantity: int = Field(..., gt=0, le=1_000_000)
    unit_cost: Decimal | None = Field(
        default=None,
        ge=Decimal("0"),
        max_digits=12,
        decimal_places=2,
    )
    note: str | None = Field(default=None, max_length=1000)

    @field_validator("note")
    @classmethod
    def validate_note(cls, value: str | None) -> str | None:
        return _clean_optional_note(value)


class BulkStockInItemRequest(BaseModel):
    """One line in a bulk stock-in request."""

    variant_id: int = Field(..., ge=1)
    quantity: int = Field(..., gt=0, le=1_000_000)
    unit_cost: Decimal | None = Field(
        default=None,
        ge=Decimal("0"),
        max_digits=12,
        decimal_places=2,
    )
    note: str | None = Field(default=None, max_length=1000)

    @field_validator("note")
    @classmethod
    def validate_note(cls, value: str | None) -> str | None:
        return _clean_optional_note(value)


class BulkStockInRequest(BaseModel):
    """Bulk stock-in payload for multiple variants in one atomic transaction."""

    items: list[BulkStockInItemRequest] = Field(..., min_length=1, max_length=200)
    note: str | None = Field(default=None, max_length=1000)

    @field_validator("note")
    @classmethod
    def validate_note(cls, value: str | None) -> str | None:
        return _clean_optional_note(value)

    @model_validator(mode="after")
    def validate_unique_variants(self) -> BulkStockInRequest:
        variant_ids = [item.variant_id for item in self.items]
        if len(set(variant_ids)) != len(variant_ids):
            raise ValueError("Duplicate variant_id entries are not allowed in bulk stock-in.")
        return self


class BulkStockInResponse(BaseModel):
    """Bulk stock-in result returning updated variant summaries."""

    processed_count: int
    items: list[InventoryVariantItemResponse]


class StockAdjustRequest(BaseModel):
    """Super-Admin stock adjustment or damage entry with mandatory reason and note."""

    variant_id: int = Field(..., ge=1)
    reason: StockAdjustReason
    delta: int
    note: str = Field(..., min_length=1, max_length=1000)

    @field_validator("note")
    @classmethod
    def validate_note(cls, value: str) -> str:
        return _clean_non_empty(value, field_name="Note")

    @model_validator(mode="after")
    def validate_delta(self) -> StockAdjustRequest:
        if self.delta == 0:
            raise ValueError("delta cannot be zero.")
        if self.reason == "damage" and self.delta > 0:
            raise ValueError("Damage adjustments must use a negative delta.")
        return self


class VariantSkuUpdateRequest(BaseModel):
    """Update SKU of an existing variant."""

    sku: str = Field(..., min_length=1, max_length=80)

    @field_validator("sku")
    @classmethod
    def validate_sku(cls, value: str) -> str:
        return _clean_non_empty(value, field_name="SKU")


class VariantInventoryConfigUpdateRequest(BaseModel):
    """Update tracking flag or low-stock alert threshold on a variant."""

    track_stock: bool | None = None
    low_stock_alert: int | None = Field(default=None, ge=0, le=1_000_000)

    @model_validator(mode="after")
    def validate_non_empty_patch(self) -> VariantInventoryConfigUpdateRequest:
        if not self.model_fields_set:
            raise ValueError("Provide at least one configuration field to update.")
        return self


class VariantUnitCostUpdateRequest(BaseModel):
    """Update or clear unit_cost of a variant."""

    unit_cost: Decimal | None = Field(
        ...,
        ge=Decimal("0"),
        max_digits=12,
        decimal_places=2,
    )


class InventorySettingsResponse(BaseModel):
    """Global soft stock lock settings."""

    soft_lock_reserve_window_minutes: int
    soft_lock_low_stock_threshold: int


class InventorySettingsUpdateRequest(BaseModel):
    """Update soft stock lock settings (Super Admin only)."""

    soft_lock_reserve_window_minutes: int | None = Field(default=None, ge=1, le=10080)
    soft_lock_low_stock_threshold: int | None = Field(default=None, ge=0, le=10000)

    @model_validator(mode="after")
    def validate_non_empty_patch(self) -> InventorySettingsUpdateRequest:
        if not self.model_fields_set:
            raise ValueError("Provide at least one setting to update.")
        return self


class SkuConsistencyIssue(BaseModel):
    """Single SKU consistency issue reported by Sync SKUs."""

    issue_type: Literal[
        "missing_sku",
        "malformed_sku",
        "duplicate_sku",
        "product_without_variants",
    ]
    product_id: int
    product_name: str
    variant_id: int | None = None
    sku: str | None = None
    detail: str


class SyncSkusReportResponse(BaseModel):
    """Read-only internal SKU consistency check summary report."""

    checked_products: int
    checked_variants: int
    is_clean: bool
    missing_sku_count: int
    malformed_sku_count: int
    duplicate_sku_count: int
    products_without_variants_count: int
    issues: list[SkuConsistencyIssue]

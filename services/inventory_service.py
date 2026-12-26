"""Transactional inventory service and shared soft-lock/stock-concurrency helpers."""

from __future__ import annotations

import csv
import io
import json
import logging
import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from core.constants import (
    DEFAULT_SOFT_LOCK_LOW_STOCK_THRESHOLD,
    DEFAULT_SOFT_LOCK_RESERVE_WINDOW_MINUTES,
    SETTING_SOFT_LOCK_LOW_STOCK_THRESHOLD,
    SETTING_SOFT_LOCK_RESERVE_WINDOW_MINUTES,
)
from core.exceptions import (
    ConflictError,
    NotFoundError,
    PermissionDeniedError,
    ValidationDomainError,
)
from core.permissions import (
    INVENTORY_ADJUST,
    INVENTORY_CONFIGURE,
    INVENTORY_COST,
    INVENTORY_SKU_UPDATE,
    INVENTORY_STOCK_IN,
    INVENTORY_SYNC_EXPORT,
    INVENTORY_VIEW,
    SETTINGS_MANAGE,
)
from models.admin import AdminUser
from models.product import Product
from models.product_variant import ProductVariant
from models.stock_ledger import StockLedger
from models.stock_reservation import StockReservation
from repositories import (
    audit_repository,
    inventory_repository,
    product_repository,
    setting_repository,
)
from schemas.inventory import (
    BulkStockInItemRequest,
    BulkStockInResponse,
    InventoryAlertListResponse,
    InventoryOverviewKpis,
    InventoryOverviewResponse,
    InventorySettingsResponse,
    InventoryVariantItemResponse,
    SkuConsistencyIssue,
    StockAdjustReason,
    StockLedgerItemResponse,
    StockLedgerListResponse,
    StockLedgerReason,
    SyncSkusReportResponse,
)
from services.auth_service import get_admin_permissions
from services.settings_service import invalidate_settings_cache
from utils.helpers import log_json_event
from utils.phone import normalize_bd_phone

logger = logging.getLogger("aethertech.inventory")

_VALID_SKU_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$")
_RESTORE_REASONS = ("order_cancel_restore", "order_fake_restore")
_ALL_RESTORE_REASONS = ("order_cancel_restore", "order_fake_restore", "return_restock")


@dataclass(frozen=True)
class OrderStockItem:
    """Variant quantity item passed by order/checkout/return services."""

    variant_id: int
    qty: int


@dataclass(frozen=True)
class ShortStockItem:
    """Details of a tracked variant that lacked usable stock during order confirmation."""

    variant_id: int
    sku: str
    requested_qty: int
    usable_stock: int


@dataclass(frozen=True)
class ConfirmStockResult:
    """Structured result from confirm_deduct_stock_for_order."""

    success: bool
    already_confirmed: bool = False
    short_items: tuple[ShortStockItem, ...] = ()
    deducted_variant_ids: tuple[int, ...] = ()
    note: str | None = None


async def _get_perms(db: AsyncSession, actor: AdminUser) -> frozenset[str]:
    return frozenset(await get_admin_permissions(db, actor.role))


async def _require_perm(db: AsyncSession, actor: AdminUser, permission_key: str) -> frozenset[str]:
    perms = await _get_perms(db, actor)
    if permission_key not in perms:
        raise PermissionDeniedError(f"Missing required permission: {permission_key}")
    return perms


def _aggregate_order_items(items: Sequence[OrderStockItem]) -> list[OrderStockItem]:
    totals: dict[int, int] = {}
    for item in items:
        if item.qty <= 0:
            raise ValidationDomainError(
                "Order item quantity must be positive.",
                field_errors={"qty": "Quantity must be greater than 0."},
            )
        totals[item.variant_id] = totals.get(item.variant_id, 0) + item.qty
    return [OrderStockItem(variant_id=vid, qty=totals[vid]) for vid in sorted(totals)]


def _to_inventory_item_response(
    variant: ProductVariant,
    product: Product,
    reserved_qty: int,
    *,
    include_unit_cost: bool,
) -> InventoryVariantItemResponse:
    available_stock = max(0, variant.stock - reserved_qty)
    is_low_stock = variant.track_stock and available_stock <= variant.low_stock_alert
    return InventoryVariantItemResponse(
        variant_id=variant.id,
        product_id=product.id,
        product_name=product.name,
        product_slug=product.slug,
        product_is_active=product.is_active,
        category_id=product.category_id,
        brand_id=product.brand_id,
        sku=variant.sku,
        options=dict(variant.options),
        price=variant.price,
        stock=variant.stock,
        reserved_qty=reserved_qty,
        available_stock=available_stock,
        track_stock=variant.track_stock,
        low_stock_alert=variant.low_stock_alert,
        is_low_stock=is_low_stock,
        unit_cost=variant.unit_cost if include_unit_cost else None,
        is_active=variant.is_active,
        updated_at=variant.updated_at,
    )


def _snapshot_variant_inventory(variant: ProductVariant) -> dict[str, object]:
    return {
        "sku": variant.sku,
        "stock": variant.stock,
        "track_stock": variant.track_stock,
        "low_stock_alert": variant.low_stock_alert,
        "unit_cost": str(variant.unit_cost) if variant.unit_cost is not None else None,
    }


def _escape_csv_cell(value: object) -> str:
    text_val = "" if value is None else str(value)
    if text_val and (
        text_val[0] in ("=", "+", "-", "@", "\t", "\r")
        or text_val.lstrip().startswith(("=", "+", "-", "@"))
    ):
        return f"'{text_val}"
    return text_val


def _parse_int_setting(raw: object, default: int) -> int:
    if isinstance(raw, bool):
        return default
    if isinstance(raw, int):
        return raw
    if isinstance(raw, str) and raw.strip().isdigit():
        return int(raw.strip())
    return default


async def get_soft_lock_settings_values(db: AsyncSession) -> InventorySettingsResponse:
    """Read global soft-lock settings with PRD defaults (120 min, threshold 3)."""
    values = await setting_repository.get_settings_map(
        db,
        [
            SETTING_SOFT_LOCK_RESERVE_WINDOW_MINUTES,
            SETTING_SOFT_LOCK_LOW_STOCK_THRESHOLD,
        ],
    )
    reserve_window = _parse_int_setting(
        values.get(SETTING_SOFT_LOCK_RESERVE_WINDOW_MINUTES),
        DEFAULT_SOFT_LOCK_RESERVE_WINDOW_MINUTES,
    )
    low_stock_threshold = _parse_int_setting(
        values.get(SETTING_SOFT_LOCK_LOW_STOCK_THRESHOLD),
        DEFAULT_SOFT_LOCK_LOW_STOCK_THRESHOLD,
    )
    return InventorySettingsResponse(
        soft_lock_reserve_window_minutes=reserve_window,
        soft_lock_low_stock_threshold=low_stock_threshold,
    )


# ---------------------------------------------------------------------------
# Shared transactional helpers (for T08 / T09 / T10 / T11 — NEVER commit/rollback)
# ---------------------------------------------------------------------------


async def get_available_stock_map(
    db: AsyncSession,
    variant_ids: Sequence[int],
) -> dict[int, int]:
    """Return available stock (physical stock minus active holds) keyed by variant_id."""
    unique_ids = sorted(set(variant_ids))
    if not unique_ids:
        return {}
    physical_map = await inventory_repository.get_physical_stock_map(db, unique_ids)
    if not physical_map:
        return {}
    reserved_map = await inventory_repository.get_active_reserved_qty_map(
        db,
        list(physical_map.keys()),
    )
    return {
        vid: max(0, stock - reserved_map.get(vid, 0))
        for vid, stock in physical_map.items()
    }


async def reserve_stock_for_order(
    db: AsyncSession,
    *,
    order_id: int,
    phone: str,
    items: Sequence[OrderStockItem],
    is_blacklisted: bool,
    reserve_window_minutes: int | None = None,
    low_stock_threshold: int | None = None,
) -> list[StockReservation]:
    """Validate availability and create soft stock holds inside the caller's transaction."""
    normalized_phone = normalize_bd_phone(phone)
    if is_blacklisted or not items:
        return []

    aggregated = _aggregate_order_items(items)
    qty_by_variant = {item.variant_id: item.qty for item in aggregated}
    requested_ids = [item.variant_id for item in aggregated]

    refs = await inventory_repository.get_variant_product_refs(db, requested_ids)
    refs_by_variant = {vid: (pid, track_stock) for vid, pid, track_stock in refs}
    missing_ids = [vid for vid in requested_ids if vid not in refs_by_variant]
    if missing_ids:
        raise NotFoundError(f"Product variant(s) not found: {missing_ids}")

    tracked_ids = [vid for vid in requested_ids if refs_by_variant[vid][1]]
    if not tracked_ids:
        return []

    tracked_product_ids = sorted({refs_by_variant[vid][0] for vid in tracked_ids})
    lock_pairs = [(normalized_phone, pid) for pid in tracked_product_ids]
    await inventory_repository.acquire_phone_product_advisory_locks(db, lock_pairs)

    locked_variants = await inventory_repository.lock_variants_ordered(db, tracked_ids)
    if len(locked_variants) != len(tracked_ids):
        raise NotFoundError("One or more product variants no longer exist.")

    if await inventory_repository.has_other_active_reservation_for_phone_product(
        db,
        phone=normalized_phone,
        product_ids=tracked_product_ids,
        exclude_order_id=order_id,
    ):
        raise ConflictError(
            "An active reservation already exists for this phone number and product.",
            code="active_reservation_exists",
        )

    reserved_map = await inventory_repository.get_active_reserved_qty_map(
        db,
        tracked_ids,
        exclude_order_id=order_id,
    )

    available_by_variant: dict[int, int] = {}
    for variant in locked_variants:
        qty = qty_by_variant[variant.id]
        available = variant.stock - reserved_map.get(variant.id, 0)
        if available < qty:
            raise ConflictError(
                f"Insufficient available stock for SKU '{variant.sku}'.",
                code="out_of_stock",
            )
        available_by_variant[variant.id] = available

    if reserve_window_minutes is None or low_stock_threshold is None:
        settings_vals = await get_soft_lock_settings_values(db)
        effective_window = (
            reserve_window_minutes
            if reserve_window_minutes is not None
            else settings_vals.soft_lock_reserve_window_minutes
        )
        effective_threshold = (
            low_stock_threshold
            if low_stock_threshold is not None
            else settings_vals.soft_lock_low_stock_threshold
        )
    else:
        effective_window = reserve_window_minutes
        effective_threshold = low_stock_threshold

    db_now = await inventory_repository.get_db_now(db)
    expires_at = db_now + timedelta(minutes=effective_window)

    created_holds: list[StockReservation] = []
    for variant in locked_variants:
        qty = qty_by_variant[variant.id]
        remaining_after = available_by_variant[variant.id] - qty
        if variant.product.always_reserve or remaining_after <= effective_threshold:
            hold = await inventory_repository.create_stock_reservation(
                db,
                order_id=order_id,
                product_id=variant.product_id,
                variant_id=variant.id,
                phone=normalized_phone,
                qty=qty,
                expires_at=expires_at,
            )
            created_holds.append(hold)

    await db.flush()
    return created_holds


async def confirm_deduct_stock_for_order(
    db: AsyncSession,
    *,
    order_id: int,
    items: Sequence[OrderStockItem],
    admin_id: int | None,
) -> ConfirmStockResult:
    """Atomically deduct stock at Confirm while protecting other active reservations."""
    aggregated = _aggregate_order_items(items) if items else []
    db_now = await inventory_repository.get_db_now(db)
    if not aggregated:
        await inventory_repository.release_order_reservations(
            db,
            order_id=order_id,
            released_at=db_now,
        )
        await db.flush()
        return ConfirmStockResult(success=True)

    qty_by_variant = {item.variant_id: item.qty for item in aggregated}
    requested_ids = [item.variant_id for item in aggregated]

    locked_variants = await inventory_repository.lock_variants_ordered(
        db,
        requested_ids,
        include_deleted_product=True,
    )
    if len(locked_variants) != len(requested_ids):
        found_ids = {v.id for v in locked_variants}
        missing = [vid for vid in requested_ids if vid not in found_ids]
        raise NotFoundError(f"Product variant(s) not found: {missing}")

    tracked_variants = [v for v in locked_variants if v.track_stock]
    if not tracked_variants:
        await inventory_repository.release_order_reservations(
            db,
            order_id=order_id,
            released_at=db_now,
        )
        await db.flush()
        return ConfirmStockResult(success=True)

    existing_confirms = await inventory_repository.get_order_ledger_rows(
        db,
        order_id=order_id,
        reasons=("order_confirm",),
    )
    confirmed_variant_ids = {row.variant_id for row in existing_confirms}
    unconfirmed_variants = [v for v in tracked_variants if v.id not in confirmed_variant_ids]

    if not unconfirmed_variants:
        await inventory_repository.release_order_reservations(
            db,
            order_id=order_id,
            released_at=db_now,
        )
        await db.flush()
        return ConfirmStockResult(success=True, already_confirmed=True)

    unconfirmed_ids = [v.id for v in unconfirmed_variants]
    other_holds_map = await inventory_repository.get_active_reserved_qty_map(
        db,
        unconfirmed_ids,
        exclude_order_id=order_id,
    )

    short_items: list[ShortStockItem] = []
    for variant in unconfirmed_variants:
        qty = qty_by_variant[variant.id]
        usable_stock = variant.stock - other_holds_map.get(variant.id, 0)
        if usable_stock < qty or variant.stock < qty:
            short_items.append(
                ShortStockItem(
                    variant_id=variant.id,
                    sku=variant.sku,
                    requested_qty=qty,
                    usable_stock=max(0, usable_stock),
                )
            )

    if short_items:
        summary = ", ".join(
            f"{item.sku} (needed {item.requested_qty}, usable {item.usable_stock})"
            for item in short_items
        )
        return ConfirmStockResult(
            success=False,
            already_confirmed=False,
            short_items=tuple(short_items),
            deducted_variant_ids=(),
            note=f"Insufficient usable stock: {summary}",
        )

    deducted_ids: list[int] = []
    for variant in unconfirmed_variants:
        qty = qty_by_variant[variant.id]
        new_stock = await inventory_repository.atomic_adjust_variant_stock(
            db,
            variant_id=variant.id,
            delta=-qty,
            updated_at=db_now,
        )
        if new_stock is None:
            raise ConflictError(
                f"Insufficient physical stock for SKU '{variant.sku}'.",
                code="out_of_stock",
            )
        db.expire(variant, ["stock", "updated_at"])
        await inventory_repository.create_stock_ledger_entry(
            db,
            variant_id=variant.id,
            delta=-qty,
            reason="order_confirm",
            order_id=order_id,
            admin_id=admin_id,
            stock_after=new_stock,
        )
        deducted_ids.append(variant.id)

    await inventory_repository.release_order_reservations(
        db,
        order_id=order_id,
        released_at=db_now,
    )
    await db.flush()
    return ConfirmStockResult(
        success=True,
        already_confirmed=False,
        short_items=(),
        deducted_variant_ids=tuple(deducted_ids),
    )


async def release_order_reservations(
    db: AsyncSession,
    *,
    order_id: int,
) -> int:
    """Release active holds for an order inside the caller's transaction (idempotent)."""
    db_now = await inventory_repository.get_db_now(db)
    released = await inventory_repository.release_order_reservations(
        db,
        order_id=order_id,
        released_at=db_now,
    )
    await db.flush()
    return released


async def restore_stock_for_order(
    db: AsyncSession,
    *,
    order_id: int,
    reason: str,
    admin_id: int | None,
    items: Sequence[OrderStockItem] | None = None,
    note: str | None = None,
) -> list[StockLedger]:
    """Restore confirmed stock at most once per (order, variant) on Cancel or Fake."""
    if reason not in _RESTORE_REASONS:
        raise ValidationDomainError(
            f"Invalid restore reason '{reason}'.",
            field_errors={"reason": "Use order_cancel_restore or order_fake_restore."},
        )

    db_now = await inventory_repository.get_db_now(db)
    confirm_rows = await inventory_repository.get_order_ledger_rows(
        db,
        order_id=order_id,
        reasons=("order_confirm",),
    )
    if items is not None:
        allowed_ids = {item.variant_id for item in items}
        confirm_rows = [row for row in confirm_rows if row.variant_id in allowed_ids]

    if not confirm_rows:
        await inventory_repository.release_order_reservations(
            db,
            order_id=order_id,
            released_at=db_now,
        )
        await db.flush()
        return []

    variant_ids = [row.variant_id for row in confirm_rows]
    locked_variants = await inventory_repository.lock_variants_ordered(
        db,
        variant_ids,
        include_deleted_product=True,
    )
    variants_by_id = {v.id: v for v in locked_variants}

    existing_restores = await inventory_repository.get_order_ledger_rows(
        db,
        order_id=order_id,
        reasons=_RESTORE_REASONS,
    )
    already_restored_ids = {row.variant_id for row in existing_restores}
    to_restore = [row for row in confirm_rows if row.variant_id not in already_restored_ids]

    if not to_restore:
        await inventory_repository.release_order_reservations(
            db,
            order_id=order_id,
            released_at=db_now,
        )
        await db.flush()
        return []

    created_entries: list[StockLedger] = []
    for confirm_row in sorted(to_restore, key=lambda r: r.variant_id):
        variant = variants_by_id.get(confirm_row.variant_id)
        if variant is None:
            raise NotFoundError(f"Product variant {confirm_row.variant_id} not found.")
        restore_qty = abs(confirm_row.delta)
        new_stock = await inventory_repository.atomic_adjust_variant_stock(
            db,
            variant_id=variant.id,
            delta=restore_qty,
            updated_at=db_now,
        )
        if new_stock is None:
            raise ConflictError(f"Failed to restore stock for variant {variant.id}.")
        db.expire(variant, ["stock", "updated_at"])
        entry = await inventory_repository.create_stock_ledger_entry(
            db,
            variant_id=variant.id,
            delta=restore_qty,
            reason=reason,
            note=note,
            order_id=order_id,
            admin_id=admin_id,
            stock_after=new_stock,
        )
        created_entries.append(entry)

    await inventory_repository.release_order_reservations(
        db,
        order_id=order_id,
        released_at=db_now,
    )
    await db.flush()
    return created_entries


async def approve_return_restock_for_order(
    db: AsyncSession,
    *,
    order_id: int,
    approval_id: int,
    items: Sequence[OrderStockItem],
    admin_id: int,
    note: str | None = None,
) -> list[StockLedger]:
    """Restock approved returned quantities once per approval_id inside caller's transaction."""
    if approval_id <= 0:
        raise ValidationDomainError(
            "approval_id must be a positive integer.",
            field_errors={"approval_id": "Provide a valid approval_id."},
        )
    if not items:
        return []

    aggregated = _aggregate_order_items(items)
    qty_by_variant = {item.variant_id: item.qty for item in aggregated}
    requested_ids = [item.variant_id for item in aggregated]

    locked_variants = await inventory_repository.lock_variants_ordered(
        db,
        requested_ids,
        include_deleted_product=True,
    )
    if len(locked_variants) != len(requested_ids):
        found_ids = {v.id for v in locked_variants}
        missing = [vid for vid in requested_ids if vid not in found_ids]
        raise NotFoundError(f"Product variant(s) not found: {missing}")

    tracked_variants = [v for v in locked_variants if v.track_stock]
    if not tracked_variants:
        return []

    existing_for_approval = await inventory_repository.get_order_ledger_rows(
        db,
        order_id=order_id,
        reasons=("return_restock",),
        approval_id=approval_id,
    )
    already_approved_ids = {row.variant_id for row in existing_for_approval}
    pending_variants = [v for v in tracked_variants if v.id not in already_approved_ids]
    if not pending_variants:
        return []

    confirm_rows = await inventory_repository.get_order_ledger_rows(
        db,
        order_id=order_id,
        reasons=("order_confirm",),
    )
    confirmed_qty_by_variant = {row.variant_id: abs(row.delta) for row in confirm_rows}

    prior_restores = await inventory_repository.get_order_ledger_rows(
        db,
        order_id=order_id,
        reasons=_ALL_RESTORE_REASONS,
    )
    restored_qty_by_variant: dict[int, int] = {}
    for row in prior_restores:
        restored_qty_by_variant[row.variant_id] = (
            restored_qty_by_variant.get(row.variant_id, 0) + abs(row.delta)
        )

    for variant in pending_variants:
        confirmed_qty = confirmed_qty_by_variant.get(variant.id, 0)
        if confirmed_qty <= 0:
            raise ConflictError(
                f"Cannot restock SKU '{variant.sku}': order was not confirmed/deducted."
            )
        already_restored = restored_qty_by_variant.get(variant.id, 0)
        if already_restored + qty_by_variant[variant.id] > confirmed_qty:
            raise ValidationDomainError(
                f"Approved restock quantity exceeds confirmed quantity for SKU '{variant.sku}'.",
                field_errors={"items": "Restock quantity exceeds confirmed quantity."},
            )

    db_now = await inventory_repository.get_db_now(db)
    created_entries: list[StockLedger] = []
    for variant in pending_variants:
        qty = qty_by_variant[variant.id]
        new_stock = await inventory_repository.atomic_adjust_variant_stock(
            db,
            variant_id=variant.id,
            delta=qty,
            updated_at=db_now,
        )
        if new_stock is None:
            raise ConflictError(f"Failed to restock variant {variant.id}.")
        db.expire(variant, ["stock", "updated_at"])
        entry = await inventory_repository.create_stock_ledger_entry(
            db,
            variant_id=variant.id,
            delta=qty,
            reason="return_restock",
            note=note,
            order_id=order_id,
            approval_id=approval_id,
            admin_id=admin_id,
            stock_after=new_stock,
        )
        created_entries.append(entry)

    await db.flush()
    return created_entries


# ---------------------------------------------------------------------------
# Admin inventory endpoint services (top-level transactions)
# ---------------------------------------------------------------------------


async def get_inventory_overview(
    db: AsyncSession,
    *,
    actor: AdminUser,
    page: int,
    page_size: int,
    search: str | None = None,
    low_stock: bool | None = None,
    track_stock: bool | None = None,
    category_id: int | None = None,
    brand_id: int | None = None,
) -> InventoryOverviewResponse:
    """Return KPI counts and paginated inventory overview with Operator cost redaction."""
    perms = await _require_perm(db, actor, INVENTORY_VIEW)
    include_cost = INVENTORY_COST in perms

    kpi_raw = await inventory_repository.get_inventory_kpis(db)
    kpis = InventoryOverviewKpis(
        total_variants=kpi_raw["total_variants"],
        tracked_variants=kpi_raw["tracked_variants"],
        total_physical_units=kpi_raw["total_physical_units"],
        total_reserved_units=kpi_raw["total_reserved_units"],
        low_stock_count=kpi_raw["low_stock_count"],
        out_of_stock_count=kpi_raw["out_of_stock_count"],
        total_stock_value=kpi_raw["total_stock_value"] if include_cost else None,
    )

    rows, total = await inventory_repository.list_inventory_overview(
        db,
        page=page,
        page_size=page_size,
        search=search,
        low_stock=low_stock,
        track_stock=track_stock,
        category_id=category_id,
        brand_id=brand_id,
        active_products_only=False,
    )
    items = [
        _to_inventory_item_response(
            variant,
            product,
            reserved_qty,
            include_unit_cost=include_cost,
        )
        for variant, product, reserved_qty in rows
    ]
    return InventoryOverviewResponse(
        kpis=kpis,
        items=items,
        total=total,
        page=page,
        page_size=page_size,
    )


async def list_inventory_alerts(
    db: AsyncSession,
    *,
    actor: AdminUser,
    page: int,
    page_size: int,
    search: str | None = None,
    category_id: int | None = None,
    brand_id: int | None = None,
) -> InventoryAlertListResponse:
    """Return paginated active-product low-stock alerts with Operator cost redaction."""
    perms = await _require_perm(db, actor, INVENTORY_VIEW)
    include_cost = INVENTORY_COST in perms

    rows, total = await inventory_repository.list_inventory_overview(
        db,
        page=page,
        page_size=page_size,
        search=search,
        low_stock=True,
        track_stock=True,
        category_id=category_id,
        brand_id=brand_id,
        active_products_only=True,
    )
    items = [
        _to_inventory_item_response(
            variant,
            product,
            reserved_qty,
            include_unit_cost=include_cost,
        )
        for variant, product, reserved_qty in rows
    ]
    return InventoryAlertListResponse(
        items=items,
        total=total,
        page=page,
        page_size=page_size,
    )


async def list_stock_ledger(
    db: AsyncSession,
    *,
    actor: AdminUser,
    page: int,
    page_size: int,
    variant_id: int | None = None,
    product_id: int | None = None,
    reason: StockLedgerReason | None = None,
    order_id: int | None = None,
) -> StockLedgerListResponse:
    """Return paginated stock ledger history."""
    await _require_perm(db, actor, INVENTORY_VIEW)
    rows, total = await inventory_repository.list_stock_ledger(
        db,
        page=page,
        page_size=page_size,
        variant_id=variant_id,
        product_id=product_id,
        reason=reason,
        order_id=order_id,
    )
    items = [
        StockLedgerItemResponse(
            id=entry.id,
            variant_id=entry.variant_id,
            product_id=product.id,
            product_name=product.name,
            sku=variant.sku,
            delta=entry.delta,
            reason=entry.reason,  # type: ignore[arg-type]
            note=entry.note,
            order_id=entry.order_id,
            approval_id=entry.approval_id,
            admin_id=entry.admin_id,
            admin_name=admin.name if admin is not None else None,
            stock_after=entry.stock_after,
            created_at=entry.created_at,
        )
        for entry, variant, product, admin in rows
    ]
    return StockLedgerListResponse(
        items=items,
        total=total,
        page=page,
        page_size=page_size,
    )


async def stock_in_single(
    db: AsyncSession,
    *,
    actor: AdminUser,
    variant_id: int,
    quantity: int,
    fields_set: set[str],
    unit_cost: Decimal | None,
    note: str | None,
    ip: str,
) -> InventoryVariantItemResponse:
    """Add stock for one variant (allowed when track_stock=False), writing ledger + audit."""
    perms = await _require_perm(db, actor, INVENTORY_STOCK_IN)
    include_cost = INVENTORY_COST in perms
    if "unit_cost" in fields_set and not include_cost:
        raise PermissionDeniedError(f"Missing required permission: {INVENTORY_COST}")

    try:
        locked = await inventory_repository.lock_variants_ordered(db, [variant_id])
        if not locked:
            raise NotFoundError("Product variant not found.")
        variant = locked[0]
        before_state = _snapshot_variant_inventory(variant)

        db_now = await inventory_repository.get_db_now(db)
        new_stock = await inventory_repository.atomic_adjust_variant_stock(
            db,
            variant_id=variant.id,
            delta=quantity,
            updated_at=db_now,
            unit_cost=unit_cost,
            update_unit_cost="unit_cost" in fields_set,
        )
        if new_stock is None:
            raise ConflictError("Failed to update variant stock.")
        db.expire(variant, ["stock", "unit_cost", "updated_at"])

        await inventory_repository.create_stock_ledger_entry(
            db,
            variant_id=variant.id,
            delta=quantity,
            reason="stock_in",
            note=note,
            admin_id=actor.id,
            stock_after=new_stock,
        )

        after_state = {
            **before_state,
            "stock": new_stock,
            "unit_cost": (
                (str(unit_cost) if unit_cost is not None else None)
                if "unit_cost" in fields_set
                else before_state["unit_cost"]
            ),
        }
        await audit_repository.create_audit_log(
            db,
            actor_type="admin",
            actor_id=actor.id,
            action="inventory.stock_in",
            entity=f"product_variant:{variant.id}",
            before=before_state,
            after=after_state,
            ip=ip,
        )
        await db.commit()
    except Exception:
        await db.rollback()
        raise

    row = await inventory_repository.get_variant_overview_row(db, variant_id)
    if row is None:
        raise NotFoundError("Product variant not found.")
    refreshed_variant, product, reserved_qty = row
    log_json_event(
        logger,
        "inventory.stock_in",
        actor_id=actor.id,
        variant_id=variant_id,
        delta=quantity,
        stock_after=refreshed_variant.stock,
        ip=ip,
    )
    return _to_inventory_item_response(
        refreshed_variant,
        product,
        reserved_qty,
        include_unit_cost=include_cost,
    )


async def stock_in_bulk(
    db: AsyncSession,
    *,
    actor: AdminUser,
    items: Sequence[BulkStockInItemRequest],
    batch_note: str | None,
    ip: str,
) -> BulkStockInResponse:
    """Atomically stock in multiple variants sorted by variant_id with ledger + audit logs."""
    perms = await _require_perm(db, actor, INVENTORY_STOCK_IN)
    include_cost = INVENTORY_COST in perms
    if any("unit_cost" in item.model_fields_set for item in items) and not include_cost:
        raise PermissionDeniedError(f"Missing required permission: {INVENTORY_COST}")

    sorted_items = sorted(items, key=lambda item: item.variant_id)
    variant_ids = [item.variant_id for item in sorted_items]

    try:
        locked_variants = await inventory_repository.lock_variants_ordered(db, variant_ids)
        if len(locked_variants) != len(variant_ids):
            found_ids = {v.id for v in locked_variants}
            missing = [vid for vid in variant_ids if vid not in found_ids]
            raise NotFoundError(f"Product variant(s) not found: {missing}")

        variants_by_id = {v.id: v for v in locked_variants}
        db_now = await inventory_repository.get_db_now(db)

        before_items: list[dict[str, object]] = []
        after_items: list[dict[str, object]] = []
        for item in sorted_items:
            variant = variants_by_id[item.variant_id]
            before_state = {"variant_id": variant.id, **_snapshot_variant_inventory(variant)}
            before_items.append(before_state)

            update_cost = "unit_cost" in item.model_fields_set
            new_stock = await inventory_repository.atomic_adjust_variant_stock(
                db,
                variant_id=variant.id,
                delta=item.quantity,
                updated_at=db_now,
                unit_cost=item.unit_cost,
                update_unit_cost=update_cost,
            )
            if new_stock is None:
                raise ConflictError(f"Failed to update stock for variant {variant.id}.")
            db.expire(variant, ["stock", "unit_cost", "updated_at"])

            effective_note = item.note if item.note is not None else batch_note
            await inventory_repository.create_stock_ledger_entry(
                db,
                variant_id=variant.id,
                delta=item.quantity,
                reason="bulk_stock_in",
                note=effective_note,
                admin_id=actor.id,
                stock_after=new_stock,
            )
            after_items.append(
                {
                    **before_state,
                    "stock": new_stock,
                    "unit_cost": (
                        (str(item.unit_cost) if item.unit_cost is not None else None)
                        if update_cost
                        else before_state["unit_cost"]
                    ),
                }
            )

        await audit_repository.create_audit_log(
            db,
            actor_type="admin",
            actor_id=actor.id,
            action="inventory.bulk_stock_in",
            entity="inventory:bulk_stock_in",
            before={"items": before_items},
            after={"items": after_items},
            ip=ip,
        )
        await db.commit()
    except Exception:
        await db.rollback()
        raise

    overview_rows = await inventory_repository.get_variant_overview_rows(db, variant_ids)
    responses = [
        _to_inventory_item_response(
            refreshed_variant,
            product,
            reserved_qty,
            include_unit_cost=include_cost,
        )
        for refreshed_variant, product, reserved_qty in overview_rows
    ]

    log_json_event(
        logger,
        "inventory.bulk_stock_in",
        actor_id=actor.id,
        processed_count=len(responses),
        ip=ip,
    )
    return BulkStockInResponse(processed_count=len(responses), items=responses)


async def adjust_stock(
    db: AsyncSession,
    *,
    actor: AdminUser,
    variant_id: int,
    reason: StockAdjustReason,
    delta: int,
    note: str,
    ip: str,
) -> InventoryVariantItemResponse:
    """Super-Admin stock adjustment or damage entry refusing negative or below-hold stock."""
    perms = await _require_perm(db, actor, INVENTORY_ADJUST)
    include_cost = INVENTORY_COST in perms

    cleaned_note = note.strip()
    if not cleaned_note:
        raise ValidationDomainError(
            "Adjustment note is mandatory.",
            field_errors={"note": "Provide a non-empty note."},
        )
    if delta == 0:
        raise ValidationDomainError(
            "Stock adjustment delta cannot be zero.",
            field_errors={"delta": "delta must be non-zero."},
        )
    if reason == "damage" and delta > 0:
        raise ValidationDomainError(
            "Damage entry must use a negative delta.",
            field_errors={"delta": "Damage delta must be negative."},
        )

    try:
        locked = await inventory_repository.lock_variants_ordered(db, [variant_id])
        if not locked:
            raise NotFoundError("Product variant not found.")
        variant = locked[0]
        before_state = _snapshot_variant_inventory(variant)

        candidate_stock = variant.stock + delta
        if candidate_stock < 0:
            raise ValidationDomainError(
                "Stock adjustment cannot result in negative stock.",
                field_errors={"delta": "Resulting stock would be negative."},
            )

        reserved_map = await inventory_repository.get_active_reserved_qty_map(db, [variant.id])
        active_reserved = reserved_map.get(variant.id, 0)
        if candidate_stock < active_reserved:
            raise ConflictError(
                f"Cannot adjust stock below active reserved quantity ({active_reserved}).",
                code="below_active_reservations",
            )

        db_now = await inventory_repository.get_db_now(db)
        new_stock = await inventory_repository.atomic_adjust_variant_stock(
            db,
            variant_id=variant.id,
            delta=delta,
            updated_at=db_now,
        )
        if new_stock is None:
            raise ValidationDomainError(
                "Stock adjustment cannot result in negative stock.",
                field_errors={"delta": "Resulting stock would be negative."},
            )
        db.expire(variant, ["stock", "updated_at"])

        await inventory_repository.create_stock_ledger_entry(
            db,
            variant_id=variant.id,
            delta=delta,
            reason=reason,
            note=cleaned_note,
            admin_id=actor.id,
            stock_after=new_stock,
        )
        await audit_repository.create_audit_log(
            db,
            actor_type="admin",
            actor_id=actor.id,
            action="inventory.adjusted",
            entity=f"product_variant:{variant.id}",
            before=before_state,
            after={**before_state, "stock": new_stock, "reason": reason, "note": cleaned_note},
            ip=ip,
        )
        await db.commit()
    except Exception:
        await db.rollback()
        raise

    row = await inventory_repository.get_variant_overview_row(db, variant_id)
    if row is None:
        raise NotFoundError("Product variant not found.")
    refreshed_variant, product, reserved_qty = row
    log_json_event(
        logger,
        "inventory.adjusted",
        actor_id=actor.id,
        variant_id=variant_id,
        delta=delta,
        reason=reason,
        stock_after=refreshed_variant.stock,
        ip=ip,
    )
    return _to_inventory_item_response(
        refreshed_variant,
        product,
        reserved_qty,
        include_unit_cost=include_cost,
    )


async def update_variant_sku(
    db: AsyncSession,
    *,
    actor: AdminUser,
    variant_id: int,
    sku: str,
    ip: str,
) -> InventoryVariantItemResponse:
    """Update an existing variant's SKU with inventory:sku_update permission and audit log."""
    perms = await _require_perm(db, actor, INVENTORY_SKU_UPDATE)
    include_cost = INVENTORY_COST in perms

    cleaned_sku = sku.strip()
    if not cleaned_sku:
        raise ValidationDomainError(
            "SKU cannot be empty.",
            field_errors={"sku": "Provide a valid non-empty SKU."},
        )

    try:
        locked = await inventory_repository.lock_variants_ordered(db, [variant_id])
        if not locked:
            raise NotFoundError("Product variant not found.")
        variant = locked[0]

        if cleaned_sku != variant.sku:
            existing = await product_repository.get_variant_by_sku(db, cleaned_sku)
            if existing is not None and existing.id != variant.id:
                raise ConflictError(
                    f"SKU '{cleaned_sku}' is already in use.",
                    field_errors={"sku": "SKU is already in use."},
                )

        before_state = _snapshot_variant_inventory(variant)
        variant.sku = cleaned_sku
        await db.flush()
        await audit_repository.create_audit_log(
            db,
            actor_type="admin",
            actor_id=actor.id,
            action="inventory.sku_updated",
            entity=f"product_variant:{variant.id}",
            before=before_state,
            after=_snapshot_variant_inventory(variant),
            ip=ip,
        )
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise ConflictError(f"SKU '{cleaned_sku}' is already in use.") from exc
    except Exception:
        await db.rollback()
        raise

    refreshed = await inventory_repository.get_variant_overview_row(db, variant_id)
    if refreshed is None:
        raise NotFoundError("Product variant not found.")
    refreshed_variant, product, reserved_qty = refreshed
    log_json_event(
        logger,
        "inventory.sku_updated",
        actor_id=actor.id,
        variant_id=variant_id,
        sku=cleaned_sku,
        ip=ip,
    )
    return _to_inventory_item_response(
        refreshed_variant,
        product,
        reserved_qty,
        include_unit_cost=include_cost,
    )


async def update_variant_config(
    db: AsyncSession,
    *,
    actor: AdminUser,
    variant_id: int,
    fields_set: set[str],
    track_stock: bool | None,
    low_stock_alert: int | None,
    ip: str,
) -> InventoryVariantItemResponse:
    """Update track_stock or low_stock_alert on a variant with inventory:configure + audit."""
    perms = await _require_perm(db, actor, INVENTORY_CONFIGURE)
    include_cost = INVENTORY_COST in perms

    if "track_stock" in fields_set and track_stock is None:
        raise ValidationDomainError(
            "track_stock cannot be null.",
            field_errors={"track_stock": "track_stock cannot be null."},
        )
    if "low_stock_alert" in fields_set and low_stock_alert is None:
        raise ValidationDomainError(
            "low_stock_alert cannot be null.",
            field_errors={"low_stock_alert": "low_stock_alert cannot be null."},
        )

    try:
        locked = await inventory_repository.lock_variants_ordered(db, [variant_id])
        if not locked:
            raise NotFoundError("Product variant not found.")
        variant = locked[0]

        before_state = _snapshot_variant_inventory(variant)

        if "track_stock" in fields_set and track_stock is not None:
            variant.track_stock = track_stock
        if "low_stock_alert" in fields_set and low_stock_alert is not None:
            variant.low_stock_alert = low_stock_alert

        await db.flush()
        await audit_repository.create_audit_log(
            db,
            actor_type="admin",
            actor_id=actor.id,
            action="inventory.config_updated",
            entity=f"product_variant:{variant.id}",
            before=before_state,
            after=_snapshot_variant_inventory(variant),
            ip=ip,
        )
        await db.commit()
    except Exception:
        await db.rollback()
        raise

    refreshed = await inventory_repository.get_variant_overview_row(db, variant_id)
    if refreshed is None:
        raise NotFoundError("Product variant not found.")
    refreshed_variant, product, reserved_qty = refreshed
    log_json_event(
        logger,
        "inventory.config_updated",
        actor_id=actor.id,
        variant_id=variant_id,
        track_stock=refreshed_variant.track_stock,
        low_stock_alert=refreshed_variant.low_stock_alert,
        ip=ip,
    )
    return _to_inventory_item_response(
        refreshed_variant,
        product,
        reserved_qty,
        include_unit_cost=include_cost,
    )


async def update_variant_cost(
    db: AsyncSession,
    *,
    actor: AdminUser,
    variant_id: int,
    unit_cost: Decimal | None,
    ip: str,
) -> InventoryVariantItemResponse:
    """Update unit_cost on a variant with inventory:cost permission and audit log."""
    await _require_perm(db, actor, INVENTORY_COST)

    try:
        locked = await inventory_repository.lock_variants_ordered(db, [variant_id])
        if not locked:
            raise NotFoundError("Product variant not found.")
        variant = locked[0]

        before_state = _snapshot_variant_inventory(variant)
        variant.unit_cost = unit_cost
        await db.flush()
        await audit_repository.create_audit_log(
            db,
            actor_type="admin",
            actor_id=actor.id,
            action="inventory.cost_updated",
            entity=f"product_variant:{variant.id}",
            before=before_state,
            after=_snapshot_variant_inventory(variant),
            ip=ip,
        )
        await db.commit()
    except Exception:
        await db.rollback()
        raise

    refreshed = await inventory_repository.get_variant_overview_row(db, variant_id)
    if refreshed is None:
        raise NotFoundError("Product variant not found.")
    refreshed_variant, product, reserved_qty = refreshed
    log_json_event(
        logger,
        "inventory.cost_updated",
        actor_id=actor.id,
        variant_id=variant_id,
        ip=ip,
    )
    return _to_inventory_item_response(
        refreshed_variant,
        product,
        reserved_qty,
        include_unit_cost=True,
    )


async def get_inventory_settings(
    db: AsyncSession,
    *,
    actor: AdminUser,
) -> InventorySettingsResponse:
    """Read soft-lock inventory settings (allowed for inventory:view roles)."""
    await _require_perm(db, actor, INVENTORY_VIEW)
    return await get_soft_lock_settings_values(db)


async def update_inventory_settings(
    db: AsyncSession,
    *,
    actor: AdminUser,
    fields_set: set[str],
    soft_lock_reserve_window_minutes: int | None,
    soft_lock_low_stock_threshold: int | None,
    ip: str,
) -> InventorySettingsResponse:
    """Update soft-lock inventory settings (Super Admin only via settings:manage) + audit."""
    await _require_perm(db, actor, SETTINGS_MANAGE)
    before_vals = await get_soft_lock_settings_values(db)

    target_window = before_vals.soft_lock_reserve_window_minutes
    if "soft_lock_reserve_window_minutes" in fields_set:
        if soft_lock_reserve_window_minutes is None:
            raise ValidationDomainError(
                "soft_lock_reserve_window_minutes cannot be null.",
                field_errors={
                    "soft_lock_reserve_window_minutes": "Value cannot be null."
                },
            )
        target_window = soft_lock_reserve_window_minutes

    target_threshold = before_vals.soft_lock_low_stock_threshold
    if "soft_lock_low_stock_threshold" in fields_set:
        if soft_lock_low_stock_threshold is None:
            raise ValidationDomainError(
                "soft_lock_low_stock_threshold cannot be null.",
                field_errors={"soft_lock_low_stock_threshold": "Value cannot be null."},
            )
        target_threshold = soft_lock_low_stock_threshold

    try:
        if "soft_lock_reserve_window_minutes" in fields_set:
            await setting_repository.upsert_setting(
                db,
                key=SETTING_SOFT_LOCK_RESERVE_WINDOW_MINUTES,
                value=target_window,
            )
        if "soft_lock_low_stock_threshold" in fields_set:
            await setting_repository.upsert_setting(
                db,
                key=SETTING_SOFT_LOCK_LOW_STOCK_THRESHOLD,
                value=target_threshold,
            )
        after_vals = InventorySettingsResponse(
            soft_lock_reserve_window_minutes=target_window,
            soft_lock_low_stock_threshold=target_threshold,
        )
        await audit_repository.create_audit_log(
            db,
            actor_type="admin",
            actor_id=actor.id,
            action="inventory_settings.updated",
            entity="settings:soft_lock",
            before=before_vals.model_dump(),
            after=after_vals.model_dump(),
            ip=ip,
        )
        await db.commit()
    except Exception:
        await db.rollback()
        raise

    invalidate_settings_cache()
    log_json_event(
        logger,
        "inventory_settings.updated",
        actor_id=actor.id,
        soft_lock_reserve_window_minutes=target_window,
        soft_lock_low_stock_threshold=target_threshold,
        ip=ip,
    )
    return after_vals


async def sync_skus_report(
    db: AsyncSession,
    *,
    actor: AdminUser,
) -> SyncSkusReportResponse:
    """Read-only internal SKU consistency check across all non-deleted products & variants."""
    await _require_perm(db, actor, INVENTORY_SYNC_EXPORT)
    products = await inventory_repository.list_products_for_sku_sync(db)

    issues: list[SkuConsistencyIssue] = []
    missing_sku_count = 0
    malformed_sku_count = 0
    duplicate_sku_count = 0
    products_without_variants_count = 0
    checked_variants = 0

    seen_skus: dict[str, tuple[int, str]] = {}

    for product in products:
        if not product.variants:
            products_without_variants_count += 1
            issues.append(
                SkuConsistencyIssue(
                    issue_type="product_without_variants",
                    product_id=product.id,
                    product_name=product.name,
                    variant_id=None,
                    sku=None,
                    detail="Product has no variants configured.",
                )
            )
            continue

        for variant in product.variants:
            checked_variants += 1
            raw_sku = variant.sku or ""
            stripped_sku = raw_sku.strip()

            if not stripped_sku:
                missing_sku_count += 1
                issues.append(
                    SkuConsistencyIssue(
                        issue_type="missing_sku",
                        product_id=product.id,
                        product_name=product.name,
                        variant_id=variant.id,
                        sku=variant.sku,
                        detail="Variant has an empty or blank SKU.",
                    )
                )
                continue

            if raw_sku != stripped_sku or not _VALID_SKU_RE.match(raw_sku):
                malformed_sku_count += 1
                issues.append(
                    SkuConsistencyIssue(
                        issue_type="malformed_sku",
                        product_id=product.id,
                        product_name=product.name,
                        variant_id=variant.id,
                        sku=variant.sku,
                        detail=(
                            "SKU must start with alphanumeric characters and contain only "
                            "letters, digits, '.', '_', or '-' without whitespace."
                        ),
                    )
                )

            norm_key = stripped_sku.lower()
            if norm_key in seen_skus:
                first_vid, first_sku = seen_skus[norm_key]
                duplicate_sku_count += 1
                issues.append(
                    SkuConsistencyIssue(
                        issue_type="duplicate_sku",
                        product_id=product.id,
                        product_name=product.name,
                        variant_id=variant.id,
                        sku=variant.sku,
                        detail=(
                            f"SKU '{variant.sku}' conflicts with variant #{first_vid} "
                            f"('{first_sku}')."
                        ),
                    )
                )
            else:
                seen_skus[norm_key] = (variant.id, variant.sku)

    return SyncSkusReportResponse(
        checked_products=len(products),
        checked_variants=checked_variants,
        is_clean=len(issues) == 0,
        missing_sku_count=missing_sku_count,
        malformed_sku_count=malformed_sku_count,
        duplicate_sku_count=duplicate_sku_count,
        products_without_variants_count=products_without_variants_count,
        issues=issues,
    )


async def export_inventory_csv(
    db: AsyncSession,
    *,
    actor: AdminUser,
    search: str | None = None,
    low_stock: bool | None = None,
    track_stock: bool | None = None,
    category_id: int | None = None,
    brand_id: int | None = None,
) -> str:
    """Export filtered inventory overview as formula-safe CSV (unit_cost gated)."""
    perms = await _require_perm(db, actor, INVENTORY_SYNC_EXPORT)
    include_cost = INVENTORY_COST in perms

    rows = await inventory_repository.list_inventory_export_rows(
        db,
        search=search,
        low_stock=low_stock,
        track_stock=track_stock,
        category_id=category_id,
        brand_id=brand_id,
    )

    output = io.StringIO()
    writer = csv.writer(output, lineterminator="\n")
    headers = [
        "variant_id",
        "product_id",
        "product_name",
        "product_slug",
        "sku",
        "options",
        "price",
        "stock",
        "reserved_qty",
        "available_stock",
        "track_stock",
        "low_stock_alert",
        "is_active",
    ]
    if include_cost:
        headers.append("unit_cost")
    writer.writerow(headers)

    for variant, product, reserved_qty in rows:
        available = max(0, variant.stock - reserved_qty)
        row_cells: list[str] = [
            str(variant.id),
            str(product.id),
            _escape_csv_cell(product.name),
            _escape_csv_cell(product.slug),
            _escape_csv_cell(variant.sku),
            _escape_csv_cell(json.dumps(variant.options, sort_keys=True)),
            str(variant.price),
            str(variant.stock),
            str(reserved_qty),
            str(available),
            "true" if variant.track_stock else "false",
            str(variant.low_stock_alert),
            "true" if variant.is_active else "false",
        ]
        if include_cost:
            row_cells.append(str(variant.unit_cost) if variant.unit_cost is not None else "")
        writer.writerow(row_cells)

    return output.getvalue()

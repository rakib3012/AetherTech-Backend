"""Admin Inventory endpoints (`/api/v1/admin/inventory/*`)."""

from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request, Response
from sqlalchemy.ext.asyncio import AsyncSession

from api.deps import require_admin_csrf, require_permission
from core.config import Settings, get_settings
from core.database import get_db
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
from schemas.inventory import (
    BulkStockInRequest,
    BulkStockInResponse,
    InventoryAlertListResponse,
    InventoryOverviewResponse,
    InventorySettingsResponse,
    InventorySettingsUpdateRequest,
    InventoryVariantItemResponse,
    StockAdjustRequest,
    StockInRequest,
    StockLedgerListResponse,
    StockLedgerReason,
    SyncSkusReportResponse,
    VariantInventoryConfigUpdateRequest,
    VariantSkuUpdateRequest,
    VariantUnitCostUpdateRequest,
)
from services import inventory_service
from services.auth_service import AdminSessionContext
from utils.helpers import get_client_ip

router = APIRouter(prefix="/admin/inventory", tags=["Admin Inventory"])


@router.get("", response_model=InventoryOverviewResponse)
async def get_inventory_overview(
    principal: Annotated[AdminSessionContext, Depends(require_permission(INVENTORY_VIEW))],
    db: Annotated[AsyncSession, Depends(get_db)],
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=100)] = 20,
    search: Annotated[str | None, Query()] = None,
    low_stock: Annotated[bool | None, Query()] = None,
    track_stock: Annotated[bool | None, Query()] = None,
    category_id: Annotated[int | None, Query(ge=1)] = None,
    brand_id: Annotated[int | None, Query(ge=1)] = None,
) -> InventoryOverviewResponse:
    """Return KPI counts and paginated inventory overview with Operator cost redaction."""
    return await inventory_service.get_inventory_overview(
        db,
        actor=principal.admin,
        page=page,
        page_size=page_size,
        search=search,
        low_stock=low_stock,
        track_stock=track_stock,
        category_id=category_id,
        brand_id=brand_id,
    )


@router.get("/alerts", response_model=InventoryAlertListResponse)
async def list_inventory_alerts(
    principal: Annotated[AdminSessionContext, Depends(require_permission(INVENTORY_VIEW))],
    db: Annotated[AsyncSession, Depends(get_db)],
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=100)] = 20,
    search: Annotated[str | None, Query()] = None,
    category_id: Annotated[int | None, Query(ge=1)] = None,
    brand_id: Annotated[int | None, Query(ge=1)] = None,
) -> InventoryAlertListResponse:
    """Return paginated low-stock alerts for active, non-deleted tracked products."""
    return await inventory_service.list_inventory_alerts(
        db,
        actor=principal.admin,
        page=page,
        page_size=page_size,
        search=search,
        category_id=category_id,
        brand_id=brand_id,
    )


@router.get("/ledger", response_model=StockLedgerListResponse)
async def list_stock_ledger(
    principal: Annotated[AdminSessionContext, Depends(require_permission(INVENTORY_VIEW))],
    db: Annotated[AsyncSession, Depends(get_db)],
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=100)] = 20,
    variant_id: Annotated[int | None, Query(ge=1)] = None,
    product_id: Annotated[int | None, Query(ge=1)] = None,
    reason: Annotated[StockLedgerReason | None, Query()] = None,
    order_id: Annotated[int | None, Query(ge=1)] = None,
) -> StockLedgerListResponse:
    """Return paginated stock ledger entries filtered by variant, product, reason, or order."""
    return await inventory_service.list_stock_ledger(
        db,
        actor=principal.admin,
        page=page,
        page_size=page_size,
        variant_id=variant_id,
        product_id=product_id,
        reason=reason,
        order_id=order_id,
    )


@router.post("/stock-in", response_model=InventoryVariantItemResponse)
async def stock_in_single(
    payload: StockInRequest,
    request: Request,
    principal: Annotated[AdminSessionContext, Depends(require_permission(INVENTORY_STOCK_IN))],
    _csrf: Annotated[None, Depends(require_admin_csrf)],
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> InventoryVariantItemResponse:
    """Add stock for a single variant and record ledger + audit entries."""
    return await inventory_service.stock_in_single(
        db,
        actor=principal.admin,
        variant_id=payload.variant_id,
        quantity=payload.quantity,
        fields_set=set(payload.model_fields_set),
        unit_cost=payload.unit_cost,
        note=payload.note,
        ip=get_client_ip(request, trust_proxy_headers=settings.TRUST_PROXY_HEADERS),
    )


@router.post("/stock-in/bulk", response_model=BulkStockInResponse)
async def stock_in_bulk(
    payload: BulkStockInRequest,
    request: Request,
    principal: Annotated[AdminSessionContext, Depends(require_permission(INVENTORY_STOCK_IN))],
    _csrf: Annotated[None, Depends(require_admin_csrf)],
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> BulkStockInResponse:
    """Atomically add stock across multiple variants in sorted ID order."""
    return await inventory_service.stock_in_bulk(
        db,
        actor=principal.admin,
        items=payload.items,
        batch_note=payload.note,
        ip=get_client_ip(request, trust_proxy_headers=settings.TRUST_PROXY_HEADERS),
    )


@router.post("/adjust", response_model=InventoryVariantItemResponse)
async def adjust_stock(
    payload: StockAdjustRequest,
    request: Request,
    principal: Annotated[AdminSessionContext, Depends(require_permission(INVENTORY_ADJUST))],
    _csrf: Annotated[None, Depends(require_admin_csrf)],
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> InventoryVariantItemResponse:
    """Apply a Super Admin stock adjustment or damage entry with mandatory note."""
    return await inventory_service.adjust_stock(
        db,
        actor=principal.admin,
        variant_id=payload.variant_id,
        reason=payload.reason,
        delta=payload.delta,
        note=payload.note,
        ip=get_client_ip(request, trust_proxy_headers=settings.TRUST_PROXY_HEADERS),
    )


@router.patch("/variants/{variant_id}/sku", response_model=InventoryVariantItemResponse)
async def update_variant_sku(
    variant_id: int,
    payload: VariantSkuUpdateRequest,
    request: Request,
    principal: Annotated[
        AdminSessionContext,
        Depends(require_permission(INVENTORY_SKU_UPDATE)),
    ],
    _csrf: Annotated[None, Depends(require_admin_csrf)],
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> InventoryVariantItemResponse:
    """Update an existing variant's SKU."""
    return await inventory_service.update_variant_sku(
        db,
        actor=principal.admin,
        variant_id=variant_id,
        sku=payload.sku,
        ip=get_client_ip(request, trust_proxy_headers=settings.TRUST_PROXY_HEADERS),
    )


@router.patch("/variants/{variant_id}/config", response_model=InventoryVariantItemResponse)
async def update_variant_config(
    variant_id: int,
    payload: VariantInventoryConfigUpdateRequest,
    request: Request,
    principal: Annotated[
        AdminSessionContext,
        Depends(require_permission(INVENTORY_CONFIGURE)),
    ],
    _csrf: Annotated[None, Depends(require_admin_csrf)],
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> InventoryVariantItemResponse:
    """Toggle stock tracking or update low-stock alert level for a variant."""
    return await inventory_service.update_variant_config(
        db,
        actor=principal.admin,
        variant_id=variant_id,
        fields_set=set(payload.model_fields_set),
        track_stock=payload.track_stock,
        low_stock_alert=payload.low_stock_alert,
        ip=get_client_ip(request, trust_proxy_headers=settings.TRUST_PROXY_HEADERS),
    )


@router.patch("/variants/{variant_id}/cost", response_model=InventoryVariantItemResponse)
async def update_variant_cost(
    variant_id: int,
    payload: VariantUnitCostUpdateRequest,
    request: Request,
    principal: Annotated[AdminSessionContext, Depends(require_permission(INVENTORY_COST))],
    _csrf: Annotated[None, Depends(require_admin_csrf)],
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> InventoryVariantItemResponse:
    """Update or clear unit cost on a variant."""
    return await inventory_service.update_variant_cost(
        db,
        actor=principal.admin,
        variant_id=variant_id,
        unit_cost=payload.unit_cost,
        ip=get_client_ip(request, trust_proxy_headers=settings.TRUST_PROXY_HEADERS),
    )


@router.get("/settings", response_model=InventorySettingsResponse)
async def get_inventory_settings(
    principal: Annotated[AdminSessionContext, Depends(require_permission(INVENTORY_VIEW))],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> InventorySettingsResponse:
    """Return global soft stock lock settings."""
    return await inventory_service.get_inventory_settings(db, actor=principal.admin)


@router.patch("/settings", response_model=InventorySettingsResponse)
async def update_inventory_settings(
    payload: InventorySettingsUpdateRequest,
    request: Request,
    principal: Annotated[AdminSessionContext, Depends(require_permission(SETTINGS_MANAGE))],
    _csrf: Annotated[None, Depends(require_admin_csrf)],
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> InventorySettingsResponse:
    """Update global soft stock lock reserve window and low-stock threshold (Super Admin only)."""
    return await inventory_service.update_inventory_settings(
        db,
        actor=principal.admin,
        fields_set=set(payload.model_fields_set),
        soft_lock_reserve_window_minutes=payload.soft_lock_reserve_window_minutes,
        soft_lock_low_stock_threshold=payload.soft_lock_low_stock_threshold,
        ip=get_client_ip(request, trust_proxy_headers=settings.TRUST_PROXY_HEADERS),
    )


@router.post("/sync-skus", response_model=SyncSkusReportResponse)
async def sync_skus(
    principal: Annotated[
        AdminSessionContext,
        Depends(require_permission(INVENTORY_SYNC_EXPORT)),
    ],
    _csrf: Annotated[None, Depends(require_admin_csrf)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> SyncSkusReportResponse:
    """Run read-only internal SKU consistency check across all non-deleted products."""
    return await inventory_service.sync_skus_report(db, actor=principal.admin)


@router.get("/export")
async def export_inventory_csv(
    principal: Annotated[
        AdminSessionContext,
        Depends(require_permission(INVENTORY_SYNC_EXPORT)),
    ],
    db: Annotated[AsyncSession, Depends(get_db)],
    search: Annotated[str | None, Query()] = None,
    low_stock: Annotated[bool | None, Query()] = None,
    track_stock: Annotated[bool | None, Query()] = None,
    category_id: Annotated[int | None, Query(ge=1)] = None,
    brand_id: Annotated[int | None, Query(ge=1)] = None,
) -> Response:
    """Export filtered inventory overview as formula-safe CSV."""
    csv_body = await inventory_service.export_inventory_csv(
        db,
        actor=principal.admin,
        search=search,
        low_stock=low_stock,
        track_stock=track_stock,
        category_id=category_id,
        brand_id=brand_id,
    )
    return Response(
        content=csv_body,
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="inventory-export.csv"'},
    )

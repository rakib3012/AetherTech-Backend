"""Admin Risk Center endpoints (`/api/v1/admin/risk`)."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from api.deps import require_admin_csrf, require_permission
from core.config import Settings, get_settings
from core.database import get_db
from core.permissions import CUSTOMER_BLOCK, ORDER_VIEW, SETTINGS_MANAGE
from schemas.risk import (
    BlacklistEntryCreateRequest,
    BlacklistEntryResponse,
    BlacklistListResponse,
    BlacklistSuggestionListResponse,
    FlaggedOrderListResponse,
    RiskBandLiteral,
    RiskRulesResponse,
    RiskRulesUpdateRequest,
)
from services import risk_service
from services.auth_service import AdminSessionContext
from utils.helpers import get_client_ip

router = APIRouter(prefix="/admin/risk", tags=["Admin Risk"])


@router.get("/blacklist", response_model=BlacklistListResponse)
async def list_blacklist(
    _principal: Annotated[AdminSessionContext, Depends(require_permission(CUSTOMER_BLOCK))],
    db: Annotated[AsyncSession, Depends(get_db)],
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=100)] = 20,
    search: Annotated[str | None, Query(max_length=100)] = None,
) -> BlacklistListResponse:
    """List paginated blacklisted phone numbers."""
    return await risk_service.list_blacklist_entries(
        db,
        is_whitelisted=False,
        page=page,
        page_size=page_size,
        search=search,
    )


@router.post(
    "/blacklist",
    response_model=BlacklistEntryResponse,
    status_code=status.HTTP_201_CREATED,
)
async def add_blacklist(
    payload: BlacklistEntryCreateRequest,
    request: Request,
    principal: Annotated[AdminSessionContext, Depends(require_permission(CUSTOMER_BLOCK))],
    _csrf: Annotated[None, Depends(require_admin_csrf)],
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> BlacklistEntryResponse:
    """Add or move a phone number to the blacklist."""
    return await risk_service.add_blacklist_entry(
        db,
        payload=payload,
        is_whitelisted=False,
        actor=principal.admin,
        ip_address=get_client_ip(request, trust_proxy_headers=settings.TRUST_PROXY_HEADERS),
    )


@router.delete("/blacklist/{entry_id}", status_code=status.HTTP_204_NO_CONTENT)
async def remove_blacklist(
    entry_id: int,
    request: Request,
    principal: Annotated[AdminSessionContext, Depends(require_permission(CUSTOMER_BLOCK))],
    _csrf: Annotated[None, Depends(require_admin_csrf)],
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> None:
    """Remove a phone number from the blacklist."""
    await risk_service.remove_blacklist_entry(
        db,
        entry_id=entry_id,
        is_whitelisted=False,
        actor=principal.admin,
        ip_address=get_client_ip(request, trust_proxy_headers=settings.TRUST_PROXY_HEADERS),
    )


@router.get("/whitelist", response_model=BlacklistListResponse)
async def list_whitelist(
    _principal: Annotated[AdminSessionContext, Depends(require_permission(CUSTOMER_BLOCK))],
    db: Annotated[AsyncSession, Depends(get_db)],
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=100)] = 20,
    search: Annotated[str | None, Query(max_length=100)] = None,
) -> BlacklistListResponse:
    """List paginated whitelisted phone numbers."""
    return await risk_service.list_blacklist_entries(
        db,
        is_whitelisted=True,
        page=page,
        page_size=page_size,
        search=search,
    )


@router.post(
    "/whitelist",
    response_model=BlacklistEntryResponse,
    status_code=status.HTTP_201_CREATED,
)
async def add_whitelist(
    payload: BlacklistEntryCreateRequest,
    request: Request,
    principal: Annotated[AdminSessionContext, Depends(require_permission(CUSTOMER_BLOCK))],
    _csrf: Annotated[None, Depends(require_admin_csrf)],
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> BlacklistEntryResponse:
    """Add or move a phone number to the whitelist."""
    return await risk_service.add_blacklist_entry(
        db,
        payload=payload,
        is_whitelisted=True,
        actor=principal.admin,
        ip_address=get_client_ip(request, trust_proxy_headers=settings.TRUST_PROXY_HEADERS),
    )


@router.delete("/whitelist/{entry_id}", status_code=status.HTTP_204_NO_CONTENT)
async def remove_whitelist(
    entry_id: int,
    request: Request,
    principal: Annotated[AdminSessionContext, Depends(require_permission(CUSTOMER_BLOCK))],
    _csrf: Annotated[None, Depends(require_admin_csrf)],
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> None:
    """Remove a phone number from the whitelist."""
    await risk_service.remove_blacklist_entry(
        db,
        entry_id=entry_id,
        is_whitelisted=True,
        actor=principal.admin,
        ip_address=get_client_ip(request, trust_proxy_headers=settings.TRUST_PROXY_HEADERS),
    )


@router.get("/blacklist-suggestions", response_model=BlacklistSuggestionListResponse)
async def list_blacklist_suggestions(
    _principal: Annotated[AdminSessionContext, Depends(require_permission(CUSTOMER_BLOCK))],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> BlacklistSuggestionListResponse:
    """List phones meeting the Fake-order threshold that are not yet blacklisted."""
    return await risk_service.list_blacklist_suggestions(db)


@router.get("/flagged-orders", response_model=FlaggedOrderListResponse)
async def list_flagged_orders(
    _principal: Annotated[AdminSessionContext, Depends(require_permission(ORDER_VIEW))],
    db: Annotated[AsyncSession, Depends(get_db)],
    band: Annotated[RiskBandLiteral | None, Query()] = None,
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=100)] = 20,
    search: Annotated[str | None, Query(max_length=100)] = None,
) -> FlaggedOrderListResponse:
    """List flagged orders (default High and Medium bands) with risk reasons."""
    return await risk_service.list_flagged_orders(
        db,
        band=band,
        page=page,
        page_size=page_size,
        search=search,
    )


@router.get("/rules", response_model=RiskRulesResponse)
async def get_risk_rules(
    _principal: Annotated[AdminSessionContext, Depends(require_permission(SETTINGS_MANAGE))],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> RiskRulesResponse:
    """Return configurable PRD 6.5 risk weights and thresholds (Super Admin only)."""
    return await risk_service.get_risk_rules(db)


@router.patch("/rules", response_model=RiskRulesResponse)
async def update_risk_rules(
    payload: RiskRulesUpdateRequest,
    request: Request,
    principal: Annotated[AdminSessionContext, Depends(require_permission(SETTINGS_MANAGE))],
    _csrf: Annotated[None, Depends(require_admin_csrf)],
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> RiskRulesResponse:
    """Partially update risk weights and thresholds (Super Admin only, audited)."""
    return await risk_service.update_risk_rules(
        db,
        payload=payload,
        actor=principal.admin,
        ip_address=get_client_ip(request, trust_proxy_headers=settings.TRUST_PROXY_HEADERS),
    )

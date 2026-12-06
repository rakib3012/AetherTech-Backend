"""Admin AttributeDef CRUD endpoints (`/api/v1/admin/attributes/*`)."""

from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from api.deps import require_admin_csrf, require_permission
from core.config import Settings, get_settings
from core.database import get_db
from core.permissions import CATALOG_MANAGE
from schemas.attribute import (
    AttributeDefCreateRequest,
    AttributeDefListResponse,
    AttributeDefResponse,
    AttributeDefUpdateRequest,
)
from schemas.common import MessageResponse
from services import attribute_service
from services.auth_service import AdminSessionContext
from utils.helpers import get_client_ip

router = APIRouter(prefix="/admin/attributes", tags=["Admin Attributes"])


@router.get("", response_model=AttributeDefListResponse)
async def list_attributes(
    principal: Annotated[AdminSessionContext, Depends(require_permission(CATALOG_MANAGE))],
    db: Annotated[AsyncSession, Depends(get_db)],
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=100)] = 20,
    category_id: Annotated[int | None, Query(ge=1)] = None,
    is_filterable: Annotated[bool | None, Query()] = None,
    search: Annotated[str | None, Query()] = None,
) -> AttributeDefListResponse:
    """List attribute definitions with server-side search, filtering, and pagination."""
    items, total = await attribute_service.list_admin_attribute_defs(
        db,
        actor=principal.admin,
        page=page,
        page_size=page_size,
        category_id=category_id,
        is_filterable=is_filterable,
        search=search,
    )
    return AttributeDefListResponse(
        items=[AttributeDefResponse.model_validate(item) for item in items],
        total=total,
        page=page,
        page_size=page_size,
    )


@router.get("/{attribute_id}", response_model=AttributeDefResponse)
async def get_attribute(
    attribute_id: int,
    principal: Annotated[AdminSessionContext, Depends(require_permission(CATALOG_MANAGE))],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> AttributeDefResponse:
    """Retrieve a single attribute definition by ID."""
    attribute_def = await attribute_service.get_admin_attribute_def(
        db,
        actor=principal.admin,
        attribute_id=attribute_id,
    )
    return AttributeDefResponse.model_validate(attribute_def)


@router.post(
    "",
    response_model=AttributeDefResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_attribute(
    payload: AttributeDefCreateRequest,
    request: Request,
    principal: Annotated[AdminSessionContext, Depends(require_permission(CATALOG_MANAGE))],
    _csrf: Annotated[None, Depends(require_admin_csrf)],
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> AttributeDefResponse:
    """Create a new category attribute definition."""
    attribute_def = await attribute_service.create_attribute_def(
        db,
        actor=principal.admin,
        category_id=payload.category_id,
        key=payload.key,
        label=payload.label,
        attr_type=payload.type,
        unit=payload.unit,
        options=payload.options,
        is_filterable=payload.is_filterable,
        sort_order=payload.sort_order,
        ip=get_client_ip(request, trust_proxy_headers=settings.TRUST_PROXY_HEADERS),
    )
    return AttributeDefResponse.model_validate(attribute_def)


@router.patch("/{attribute_id}", response_model=AttributeDefResponse)
async def update_attribute(
    attribute_id: int,
    payload: AttributeDefUpdateRequest,
    request: Request,
    principal: Annotated[AdminSessionContext, Depends(require_permission(CATALOG_MANAGE))],
    _csrf: Annotated[None, Depends(require_admin_csrf)],
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> AttributeDefResponse:
    """Update a category attribute definition."""
    attribute_def = await attribute_service.update_attribute_def(
        db,
        actor=principal.admin,
        attribute_id=attribute_id,
        fields_set=set(payload.model_fields_set),
        category_id=payload.category_id,
        key=payload.key,
        label=payload.label,
        attr_type=payload.type,
        unit=payload.unit,
        options=payload.options,
        is_filterable=payload.is_filterable,
        sort_order=payload.sort_order,
        ip=get_client_ip(request, trust_proxy_headers=settings.TRUST_PROXY_HEADERS),
    )
    return AttributeDefResponse.model_validate(attribute_def)


@router.delete("/{attribute_id}", response_model=MessageResponse)
async def delete_attribute(
    attribute_id: int,
    request: Request,
    principal: Annotated[AdminSessionContext, Depends(require_permission(CATALOG_MANAGE))],
    _csrf: Annotated[None, Depends(require_admin_csrf)],
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> MessageResponse:
    """Delete a category attribute definition."""
    await attribute_service.delete_attribute_def(
        db,
        actor=principal.admin,
        attribute_id=attribute_id,
        ip=get_client_ip(request, trust_proxy_headers=settings.TRUST_PROXY_HEADERS),
    )
    return MessageResponse(message="Attribute definition deleted.")

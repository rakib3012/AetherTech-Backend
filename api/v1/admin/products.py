"""Admin Product and Variant CRUD endpoints (`/api/v1/admin/products/*`)."""

from typing import Annotated

from fastapi import APIRouter, Depends, File, Query, Request, UploadFile, status
from sqlalchemy.ext.asyncio import AsyncSession

from api.deps import require_admin_csrf, require_any_permission, require_permission
from core.config import Settings, get_settings
from core.database import get_db
from core.permissions import INVENTORY_VIEW, PRODUCT_MANAGE
from integrations.storage import StorageInterface, get_storage_dependency
from schemas.common import MessageResponse
from schemas.product import (
    ProductCreateRequest,
    ProductImageReorderRequest,
    ProductImageResponse,
    ProductListResponse,
    ProductResponse,
    ProductType,
    ProductUpdateRequest,
)
from schemas.product_variant import (
    ProductVariantCreateRequest,
    ProductVariantResponse,
    ProductVariantUpdateRequest,
)
from services import product_service
from services.auth_service import AdminSessionContext
from utils.helpers import get_client_ip

router = APIRouter(prefix="/admin/products", tags=["Admin Products"])


@router.get("", response_model=ProductListResponse)
async def list_products(
    principal: Annotated[
        AdminSessionContext,
        Depends(require_any_permission(PRODUCT_MANAGE, INVENTORY_VIEW)),
    ],
    db: Annotated[AsyncSession, Depends(get_db)],
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=100)] = 20,
    search: Annotated[str | None, Query()] = None,
    category_id: Annotated[int | None, Query(ge=1)] = None,
    brand_id: Annotated[int | None, Query(ge=1)] = None,
    is_active: Annotated[bool | None, Query()] = None,
    product_type: Annotated[ProductType | None, Query()] = None,
) -> ProductListResponse:
    """List products with server-side search, filtering, pagination, and cost redaction."""
    items, total = await product_service.list_admin_products(
        db,
        actor=principal.admin,
        page=page,
        page_size=page_size,
        search=search,
        category_id=category_id,
        brand_id=brand_id,
        is_active=is_active,
        product_type=product_type,
    )
    return ProductListResponse(
        items=items,
        total=total,
        page=page,
        page_size=page_size,
    )


@router.get("/{product_id}", response_model=ProductResponse)
async def get_product(
    product_id: int,
    principal: Annotated[
        AdminSessionContext,
        Depends(require_any_permission(PRODUCT_MANAGE, INVENTORY_VIEW)),
    ],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> ProductResponse:
    """Retrieve a single product by ID with variants and cost redaction."""
    return await product_service.get_admin_product(
        db,
        actor=principal.admin,
        product_id=product_id,
    )


@router.post(
    "",
    response_model=ProductResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_product(
    payload: ProductCreateRequest,
    request: Request,
    principal: Annotated[AdminSessionContext, Depends(require_permission(PRODUCT_MANAGE))],
    _csrf: Annotated[None, Depends(require_admin_csrf)],
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> ProductResponse:
    """Create a product with its initial variants and category-validated specs."""
    return await product_service.create_product(
        db,
        actor=principal.admin,
        name=payload.name,
        slug=payload.slug,
        category_id=payload.category_id,
        brand_id=payload.brand_id,
        product_type=payload.product_type,
        price=payload.price,
        offer_price=payload.offer_price,
        specs=payload.specs,
        warranty_type=payload.warranty_type,
        warranty_months=payload.warranty_months,
        delivery_charge=payload.delivery_charge,
        always_charge_delivery=payload.always_charge_delivery,
        free_delivery=payload.free_delivery,
        always_reserve=payload.always_reserve,
        best_selling_pin=payload.best_selling_pin,
        short_description=payload.short_description,
        description=payload.description,
        seo=payload.seo,
        is_active=payload.is_active,
        variants=payload.variants,
        ip=get_client_ip(request, trust_proxy_headers=settings.TRUST_PROXY_HEADERS),
    )


@router.patch("/{product_id}", response_model=ProductResponse)
async def update_product(
    product_id: int,
    payload: ProductUpdateRequest,
    request: Request,
    principal: Annotated[AdminSessionContext, Depends(require_permission(PRODUCT_MANAGE))],
    _csrf: Annotated[None, Depends(require_admin_csrf)],
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> ProductResponse:
    """Update product attributes, specs, pricing, delivery flags, or SEO metadata."""
    return await product_service.update_product(
        db,
        actor=principal.admin,
        product_id=product_id,
        fields_set=set(payload.model_fields_set),
        name=payload.name,
        slug=payload.slug,
        category_id=payload.category_id,
        brand_id=payload.brand_id,
        product_type=payload.product_type,
        price=payload.price,
        offer_price=payload.offer_price,
        specs=payload.specs,
        warranty_type=payload.warranty_type,
        warranty_months=payload.warranty_months,
        delivery_charge=payload.delivery_charge,
        always_charge_delivery=payload.always_charge_delivery,
        free_delivery=payload.free_delivery,
        always_reserve=payload.always_reserve,
        best_selling_pin=payload.best_selling_pin,
        short_description=payload.short_description,
        description=payload.description,
        seo=payload.seo,
        is_active=payload.is_active,
        ip=get_client_ip(request, trust_proxy_headers=settings.TRUST_PROXY_HEADERS),
    )


@router.delete("/{product_id}", response_model=MessageResponse)
async def delete_product(
    product_id: int,
    request: Request,
    principal: Annotated[AdminSessionContext, Depends(require_permission(PRODUCT_MANAGE))],
    _csrf: Annotated[None, Depends(require_admin_csrf)],
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> MessageResponse:
    """Soft-delete a product."""
    await product_service.delete_product(
        db,
        actor=principal.admin,
        product_id=product_id,
        ip=get_client_ip(request, trust_proxy_headers=settings.TRUST_PROXY_HEADERS),
    )
    return MessageResponse(message="Product deleted.")


@router.post(
    "/{product_id}/variants",
    response_model=ProductVariantResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_variant(
    product_id: int,
    payload: ProductVariantCreateRequest,
    request: Request,
    principal: Annotated[AdminSessionContext, Depends(require_permission(PRODUCT_MANAGE))],
    _csrf: Annotated[None, Depends(require_admin_csrf)],
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> ProductVariantResponse:
    """Create a new variant under an existing product."""
    return await product_service.create_variant(
        db,
        actor=principal.admin,
        product_id=product_id,
        sku=payload.sku,
        options=payload.options,
        price=payload.price,
        stock=payload.stock,
        track_stock=payload.track_stock,
        low_stock_alert=payload.low_stock_alert,
        unit_cost=payload.unit_cost,
        is_active=payload.is_active,
        ip=get_client_ip(request, trust_proxy_headers=settings.TRUST_PROXY_HEADERS),
    )


@router.patch("/{product_id}/variants/{variant_id}", response_model=ProductVariantResponse)
async def update_variant(
    product_id: int,
    variant_id: int,
    payload: ProductVariantUpdateRequest,
    request: Request,
    principal: Annotated[AdminSessionContext, Depends(require_permission(PRODUCT_MANAGE))],
    _csrf: Annotated[None, Depends(require_admin_csrf)],
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> ProductVariantResponse:
    """Update a variant under an existing product."""
    return await product_service.update_variant(
        db,
        actor=principal.admin,
        product_id=product_id,
        variant_id=variant_id,
        fields_set=set(payload.model_fields_set),
        sku=payload.sku,
        options=payload.options,
        price=payload.price,
        stock=payload.stock,
        track_stock=payload.track_stock,
        low_stock_alert=payload.low_stock_alert,
        unit_cost=payload.unit_cost,
        is_active=payload.is_active,
        ip=get_client_ip(request, trust_proxy_headers=settings.TRUST_PROXY_HEADERS),
    )


@router.delete("/{product_id}/variants/{variant_id}", response_model=MessageResponse)
async def delete_variant(
    product_id: int,
    variant_id: int,
    request: Request,
    principal: Annotated[AdminSessionContext, Depends(require_permission(PRODUCT_MANAGE))],
    _csrf: Annotated[None, Depends(require_admin_csrf)],
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> MessageResponse:
    """Delete a variant from a product (blocked if it is the last remaining variant)."""
    await product_service.delete_variant(
        db,
        actor=principal.admin,
        product_id=product_id,
        variant_id=variant_id,
        ip=get_client_ip(request, trust_proxy_headers=settings.TRUST_PROXY_HEADERS),
    )
    return MessageResponse(message="Product variant deleted.")


@router.post(
    "/{product_id}/images",
    response_model=ProductImageResponse,
    status_code=status.HTTP_201_CREATED,
)
async def upload_product_image(
    product_id: int,
    file: Annotated[UploadFile, File(...)],
    request: Request,
    principal: Annotated[AdminSessionContext, Depends(require_permission(PRODUCT_MANAGE))],
    _csrf: Annotated[None, Depends(require_admin_csrf)],
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
    storage: Annotated[StorageInterface, Depends(get_storage_dependency)],
) -> ProductImageResponse:
    """Upload, crop/compress to 1:1 WebP, and attach a product image."""
    raw_bytes = await file.read(settings.IMAGE_MAX_BYTES + 1)
    return await product_service.upload_product_image(
        db,
        actor=principal.admin,
        product_id=product_id,
        raw_bytes=raw_bytes,
        content_type=file.content_type,
        storage=storage,
        settings=settings,
        ip=get_client_ip(request, trust_proxy_headers=settings.TRUST_PROXY_HEADERS),
    )


@router.patch(
    "/{product_id}/images/reorder",
    response_model=list[ProductImageResponse],
)
async def reorder_product_images(
    product_id: int,
    payload: ProductImageReorderRequest,
    request: Request,
    principal: Annotated[AdminSessionContext, Depends(require_permission(PRODUCT_MANAGE))],
    _csrf: Annotated[None, Depends(require_admin_csrf)],
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> list[ProductImageResponse]:
    """Reorder all images of a product."""
    return await product_service.reorder_product_images(
        db,
        actor=principal.admin,
        product_id=product_id,
        image_ids=payload.image_ids,
        ip=get_client_ip(request, trust_proxy_headers=settings.TRUST_PROXY_HEADERS),
    )


@router.delete("/{product_id}/images/{image_id}", response_model=MessageResponse)
async def delete_product_image(
    product_id: int,
    image_id: int,
    request: Request,
    principal: Annotated[AdminSessionContext, Depends(require_permission(PRODUCT_MANAGE))],
    _csrf: Annotated[None, Depends(require_admin_csrf)],
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
    storage: Annotated[StorageInterface, Depends(get_storage_dependency)],
) -> MessageResponse:
    """Delete a product image from database and object storage."""
    await product_service.delete_product_image(
        db,
        actor=principal.admin,
        product_id=product_id,
        image_id=image_id,
        storage=storage,
        ip=get_client_ip(request, trust_proxy_headers=settings.TRUST_PROXY_HEADERS),
    )
    return MessageResponse(message="Product image deleted.")

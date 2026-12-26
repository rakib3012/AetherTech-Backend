"""Admin CMS (banners, pages, FAQs) and Reviews endpoints (`/api/v1/admin/cms/*`)."""

from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from api.deps import require_admin_csrf, require_permission
from core.config import Settings, get_settings
from core.database import get_db
from core.permissions import CMS_MANAGE
from schemas.cms import (
    AdminReviewListResponse,
    AdminReviewResponse,
    BannerCreateRequest,
    BannerListResponse,
    BannerPlacement,
    BannerResponse,
    BannerUpdateRequest,
    FaqCreateRequest,
    FaqListResponse,
    FaqResponse,
    FaqUpdateRequest,
    PageListResponse,
    PageResponse,
    PageUpdateRequest,
    ReviewCreateRequest,
    ReviewUpdateRequest,
)
from schemas.common import MessageResponse
from services import cms_service
from services.auth_service import AdminSessionContext
from utils.helpers import get_client_ip

router = APIRouter(prefix="/admin/cms", tags=["Admin CMS"])


# ---------------------------------------------------------------------------
# Banners
# ---------------------------------------------------------------------------


@router.get("/banners", response_model=BannerListResponse)
async def list_banners(
    principal: Annotated[AdminSessionContext, Depends(require_permission(CMS_MANAGE))],
    db: Annotated[AsyncSession, Depends(get_db)],
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=100)] = 20,
    placement: Annotated[BannerPlacement | None, Query()] = None,
    is_active: Annotated[bool | None, Query()] = None,
) -> BannerListResponse:
    """List banners for admin CMS management."""
    items, total = await cms_service.list_admin_banners(
        db,
        actor=principal.admin,
        page=page,
        page_size=page_size,
        placement=placement,
        is_active=is_active,
    )
    return BannerListResponse(
        items=[BannerResponse.model_validate(item) for item in items],
        total=total,
        page=page,
        page_size=page_size,
    )


@router.post("/banners", response_model=BannerResponse, status_code=status.HTTP_201_CREATED)
async def create_banner(
    payload: BannerCreateRequest,
    request: Request,
    principal: Annotated[AdminSessionContext, Depends(require_permission(CMS_MANAGE))],
    _csrf: Annotated[None, Depends(require_admin_csrf)],
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> BannerResponse:
    """Create a storefront hero or promo banner."""
    banner = await cms_service.create_banner(
        db,
        actor=principal.admin,
        title=payload.title,
        subtitle=payload.subtitle,
        image_url=payload.image_url,
        link_url=payload.link_url,
        placement=payload.placement,
        sort_order=payload.sort_order,
        is_active=payload.is_active,
        ip=get_client_ip(request, trust_proxy_headers=settings.TRUST_PROXY_HEADERS),
    )
    return BannerResponse.model_validate(banner)


@router.patch("/banners/{banner_id}", response_model=BannerResponse)
async def update_banner(
    banner_id: int,
    payload: BannerUpdateRequest,
    request: Request,
    principal: Annotated[AdminSessionContext, Depends(require_permission(CMS_MANAGE))],
    _csrf: Annotated[None, Depends(require_admin_csrf)],
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> BannerResponse:
    """Update a storefront banner."""
    banner = await cms_service.update_banner(
        db,
        actor=principal.admin,
        banner_id=banner_id,
        fields_set=set(payload.model_fields_set),
        title=payload.title,
        subtitle=payload.subtitle,
        image_url=payload.image_url,
        link_url=payload.link_url,
        placement=payload.placement,
        sort_order=payload.sort_order,
        is_active=payload.is_active,
        ip=get_client_ip(request, trust_proxy_headers=settings.TRUST_PROXY_HEADERS),
    )
    return BannerResponse.model_validate(banner)


@router.delete("/banners/{banner_id}", response_model=MessageResponse)
async def delete_banner(
    banner_id: int,
    request: Request,
    principal: Annotated[AdminSessionContext, Depends(require_permission(CMS_MANAGE))],
    _csrf: Annotated[None, Depends(require_admin_csrf)],
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> MessageResponse:
    """Delete a storefront banner."""
    await cms_service.delete_banner(
        db,
        actor=principal.admin,
        banner_id=banner_id,
        ip=get_client_ip(request, trust_proxy_headers=settings.TRUST_PROXY_HEADERS),
    )
    return MessageResponse(message="Banner deleted.")


# ---------------------------------------------------------------------------
# Pages
# ---------------------------------------------------------------------------


@router.get("/pages", response_model=PageListResponse)
async def list_pages(
    principal: Annotated[AdminSessionContext, Depends(require_permission(CMS_MANAGE))],
    db: Annotated[AsyncSession, Depends(get_db)],
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=100)] = 20,
    is_active: Annotated[bool | None, Query()] = None,
) -> PageListResponse:
    """List static CMS pages."""
    items, total = await cms_service.list_admin_pages(
        db,
        actor=principal.admin,
        page=page,
        page_size=page_size,
        is_active=is_active,
    )
    return PageListResponse(
        items=[PageResponse.model_validate(item) for item in items],
        total=total,
        page=page,
        page_size=page_size,
    )


@router.get("/pages/{slug}", response_model=PageResponse)
async def get_page(
    slug: str,
    principal: Annotated[AdminSessionContext, Depends(require_permission(CMS_MANAGE))],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> PageResponse:
    """Retrieve a static CMS page by slug."""
    page_obj = await cms_service.get_admin_page(db, actor=principal.admin, slug=slug)
    return PageResponse.model_validate(page_obj)


@router.patch("/pages/{slug}", response_model=PageResponse)
async def update_page(
    slug: str,
    payload: PageUpdateRequest,
    request: Request,
    principal: Annotated[AdminSessionContext, Depends(require_permission(CMS_MANAGE))],
    _csrf: Annotated[None, Depends(require_admin_csrf)],
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> PageResponse:
    """Update or create a static CMS page by slug."""
    page_obj = await cms_service.upsert_page(
        db,
        actor=principal.admin,
        slug=slug,
        fields_set=set(payload.model_fields_set),
        title=payload.title,
        content=payload.content,
        seo=payload.seo,
        is_active=payload.is_active,
        ip=get_client_ip(request, trust_proxy_headers=settings.TRUST_PROXY_HEADERS),
    )
    return PageResponse.model_validate(page_obj)


# ---------------------------------------------------------------------------
# FAQs
# ---------------------------------------------------------------------------


@router.get("/faqs", response_model=FaqListResponse)
async def list_faqs(
    principal: Annotated[AdminSessionContext, Depends(require_permission(CMS_MANAGE))],
    db: Annotated[AsyncSession, Depends(get_db)],
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=100)] = 20,
    category: Annotated[str | None, Query()] = None,
    is_active: Annotated[bool | None, Query()] = None,
) -> FaqListResponse:
    """List FAQ entries for admin CMS management."""
    items, total = await cms_service.list_admin_faqs(
        db,
        actor=principal.admin,
        page=page,
        page_size=page_size,
        category=category,
        is_active=is_active,
    )
    return FaqListResponse(
        items=[FaqResponse.model_validate(item) for item in items],
        total=total,
        page=page,
        page_size=page_size,
    )


@router.post("/faqs", response_model=FaqResponse, status_code=status.HTTP_201_CREATED)
async def create_faq(
    payload: FaqCreateRequest,
    request: Request,
    principal: Annotated[AdminSessionContext, Depends(require_permission(CMS_MANAGE))],
    _csrf: Annotated[None, Depends(require_admin_csrf)],
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> FaqResponse:
    """Create an FAQ entry."""
    faq = await cms_service.create_faq(
        db,
        actor=principal.admin,
        question=payload.question,
        answer=payload.answer,
        category=payload.category,
        sort_order=payload.sort_order,
        is_active=payload.is_active,
        ip=get_client_ip(request, trust_proxy_headers=settings.TRUST_PROXY_HEADERS),
    )
    return FaqResponse.model_validate(faq)


@router.patch("/faqs/{faq_id}", response_model=FaqResponse)
async def update_faq(
    faq_id: int,
    payload: FaqUpdateRequest,
    request: Request,
    principal: Annotated[AdminSessionContext, Depends(require_permission(CMS_MANAGE))],
    _csrf: Annotated[None, Depends(require_admin_csrf)],
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> FaqResponse:
    """Update an FAQ entry."""
    faq = await cms_service.update_faq(
        db,
        actor=principal.admin,
        faq_id=faq_id,
        fields_set=set(payload.model_fields_set),
        question=payload.question,
        answer=payload.answer,
        category=payload.category,
        sort_order=payload.sort_order,
        is_active=payload.is_active,
        ip=get_client_ip(request, trust_proxy_headers=settings.TRUST_PROXY_HEADERS),
    )
    return FaqResponse.model_validate(faq)


@router.delete("/faqs/{faq_id}", response_model=MessageResponse)
async def delete_faq(
    faq_id: int,
    request: Request,
    principal: Annotated[AdminSessionContext, Depends(require_permission(CMS_MANAGE))],
    _csrf: Annotated[None, Depends(require_admin_csrf)],
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> MessageResponse:
    """Delete an FAQ entry."""
    await cms_service.delete_faq(
        db,
        actor=principal.admin,
        faq_id=faq_id,
        ip=get_client_ip(request, trust_proxy_headers=settings.TRUST_PROXY_HEADERS),
    )
    return MessageResponse(message="FAQ deleted.")


# ---------------------------------------------------------------------------
# Reviews
# ---------------------------------------------------------------------------


@router.get("/reviews", response_model=AdminReviewListResponse)
async def list_reviews(
    principal: Annotated[AdminSessionContext, Depends(require_permission(CMS_MANAGE))],
    db: Annotated[AsyncSession, Depends(get_db)],
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=100)] = 20,
    product_id: Annotated[int | None, Query(ge=1)] = None,
    is_active: Annotated[bool | None, Query()] = None,
) -> AdminReviewListResponse:
    """List admin-curated reviews with computed verified purchase status."""
    items, total = await cms_service.list_admin_reviews(
        db,
        actor=principal.admin,
        page=page,
        page_size=page_size,
        product_id=product_id,
        is_active=is_active,
    )
    return AdminReviewListResponse(
        items=items,
        total=total,
        page=page,
        page_size=page_size,
    )


@router.post("/reviews", response_model=AdminReviewResponse, status_code=status.HTTP_201_CREATED)
async def create_review(
    payload: ReviewCreateRequest,
    request: Request,
    principal: Annotated[AdminSessionContext, Depends(require_permission(CMS_MANAGE))],
    _csrf: Annotated[None, Depends(require_admin_csrf)],
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> AdminReviewResponse:
    """Add a product review (verified badge only when linked to a Delivered order)."""
    return await cms_service.create_review(
        db,
        actor=principal.admin,
        product_id=payload.product_id,
        name=payload.name,
        rating=payload.rating,
        text=payload.text,
        order_id=payload.order_id,
        is_active=payload.is_active,
        ip=get_client_ip(request, trust_proxy_headers=settings.TRUST_PROXY_HEADERS),
    )


@router.patch("/reviews/{review_id}", response_model=AdminReviewResponse)
async def update_review(
    review_id: int,
    payload: ReviewUpdateRequest,
    request: Request,
    principal: Annotated[AdminSessionContext, Depends(require_permission(CMS_MANAGE))],
    _csrf: Annotated[None, Depends(require_admin_csrf)],
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> AdminReviewResponse:
    """Update a product review."""
    return await cms_service.update_review(
        db,
        actor=principal.admin,
        review_id=review_id,
        fields_set=set(payload.model_fields_set),
        product_id=payload.product_id,
        name=payload.name,
        rating=payload.rating,
        text=payload.text,
        order_id=payload.order_id,
        is_active=payload.is_active,
        ip=get_client_ip(request, trust_proxy_headers=settings.TRUST_PROXY_HEADERS),
    )


@router.delete("/reviews/{review_id}", response_model=MessageResponse)
async def delete_review(
    review_id: int,
    request: Request,
    principal: Annotated[AdminSessionContext, Depends(require_permission(CMS_MANAGE))],
    _csrf: Annotated[None, Depends(require_admin_csrf)],
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> MessageResponse:
    """Delete a product review."""
    await cms_service.delete_review(
        db,
        actor=principal.admin,
        review_id=review_id,
        ip=get_client_ip(request, trust_proxy_headers=settings.TRUST_PROXY_HEADERS),
    )
    return MessageResponse(message="Review deleted.")

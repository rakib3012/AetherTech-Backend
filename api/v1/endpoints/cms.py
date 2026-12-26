"""Public storefront CMS, reviews, and contact form endpoints."""

from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from core.config import Settings, get_settings
from core.constants import CONTACT_RATE_LIMIT_MAX_ATTEMPTS, CONTACT_RATE_LIMIT_WINDOW_SECONDS
from core.database import get_db
from core.security import rate_limiter
from schemas.cms import (
    BannerPlacement,
    BannerResponse,
    ContactMessageCreateRequest,
    ContactMessageCreateResponse,
    FaqResponse,
    PageResponse,
    PublicReviewListResponse,
)
from services import cms_service
from utils.helpers import get_client_ip

router = APIRouter(tags=["CMS & Reviews"])


@router.get("/banners", response_model=list[BannerResponse])
async def list_public_banners(
    db: Annotated[AsyncSession, Depends(get_db)],
    placement: Annotated[BannerPlacement | None, Query()] = None,
) -> list[BannerResponse]:
    """Return active storefront banners ordered by sort_order, id."""
    items = await cms_service.list_public_banners(db, placement=placement)
    return [BannerResponse.model_validate(item) for item in items]


@router.get("/pages/{slug}", response_model=PageResponse)
async def get_public_page(
    slug: str,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> PageResponse:
    """Return an active static CMS page by slug."""
    page_obj = await cms_service.get_public_page(db, slug=slug)
    return PageResponse.model_validate(page_obj)


@router.get("/faqs", response_model=list[FaqResponse])
async def list_public_faqs(
    db: Annotated[AsyncSession, Depends(get_db)],
    category: Annotated[str | None, Query()] = None,
) -> list[FaqResponse]:
    """Return active FAQs ordered by sort_order, id."""
    items = await cms_service.list_public_faqs(db, category=category)
    return [FaqResponse.model_validate(item) for item in items]


@router.get("/reviews", response_model=PublicReviewListResponse)
async def list_public_reviews(
    db: Annotated[AsyncSession, Depends(get_db)],
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=100)] = 20,
    category_id: Annotated[int | None, Query(ge=1)] = None,
    product_id: Annotated[int | None, Query(ge=1)] = None,
) -> PublicReviewListResponse:
    """Return active product reviews with verified purchase badge and rating summary."""
    return await cms_service.list_public_reviews(
        db,
        page=page,
        page_size=page_size,
        category_id=category_id,
        product_id=product_id,
    )


@router.post(
    "/contact-messages",
    response_model=ContactMessageCreateResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_contact_message(
    payload: ContactMessageCreateRequest,
    request: Request,
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> ContactMessageCreateResponse:
    """Submit a public contact message with IP rate limit and honeypot protection."""
    client_ip = get_client_ip(request, trust_proxy_headers=settings.TRUST_PROXY_HEADERS)
    rate_limiter.check(
        f"contact:{client_ip}",
        limit=CONTACT_RATE_LIMIT_MAX_ATTEMPTS,
        window_seconds=CONTACT_RATE_LIMIT_WINDOW_SECONDS,
    )
    await cms_service.submit_contact_message(
        db,
        name=payload.name,
        phone=payload.phone,
        message=payload.message,
        website=payload.website,
        ip=client_ip,
    )
    return ContactMessageCreateResponse(message="Message received. Thank you for contacting us.")

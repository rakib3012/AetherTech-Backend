"""Transactional service for CMS (banners, pages, FAQs), admin reviews, and contact form."""

from __future__ import annotations

import logging
import re
from typing import Any

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from core.exceptions import (
    ConflictError,
    NotFoundError,
    PermissionDeniedError,
    ValidationDomainError,
)
from core.permissions import CMS_MANAGE
from models.admin import AdminUser
from models.banner import Banner
from models.faq import Faq
from models.page import Page
from models.review import Review
from repositories import audit_repository, cms_repository
from schemas.cms import (
    AdminReviewResponse,
    PublicReviewCategorySummary,
    PublicReviewItem,
    PublicReviewListResponse,
)
from services.auth_service import get_admin_permissions
from utils.helpers import log_json_event
from utils.phone import normalize_bd_phone

logger = logging.getLogger("aethertech.cms")

_SLUG_CLEAN_RE = re.compile(r"[^a-z0-9-]+")


def _normalize_page_slug(raw: str) -> str:
    slug = _SLUG_CLEAN_RE.sub("-", raw.strip().lower()).strip("-")
    if not slug or len(slug) > 120:
        raise ValidationDomainError(
            "Invalid page slug.",
            field_errors={"slug": "Provide a valid slug up to 120 characters."},
        )
    return slug


def _is_verified_purchase(review: Review) -> bool:
    return (
        review.order is not None
        and review.order.status == "Delivered"
        and review.order.deleted_at is None
    )


def _to_admin_review_response(review: Review) -> AdminReviewResponse:
    return AdminReviewResponse(
        id=review.id,
        product_id=review.product_id,
        product_name=review.product.name,
        product_slug=review.product.slug,
        category_id=review.product.category_id,
        name=review.name,
        rating=review.rating,
        text=review.text,
        order_id=review.order_id,
        is_verified_purchase=_is_verified_purchase(review),
        is_active=review.is_active,
        created_at=review.created_at,
        updated_at=review.updated_at,
    )


def _to_public_review_item(review: Review) -> PublicReviewItem:
    return PublicReviewItem(
        id=review.id,
        product_id=review.product_id,
        product_name=review.product.name,
        product_slug=review.product.slug,
        category_id=review.product.category_id,
        name=review.name,
        rating=review.rating,
        text=review.text,
        is_verified_purchase=_is_verified_purchase(review),
        created_at=review.created_at,
    )


async def _ensure_cms_manage(db: AsyncSession, actor: AdminUser) -> None:
    perms = await get_admin_permissions(db, actor.role)
    if CMS_MANAGE not in perms:
        raise PermissionDeniedError(f"Missing required permission: {CMS_MANAGE}")


# ---------------------------------------------------------------------------
# Admin Banners
# ---------------------------------------------------------------------------


def _snapshot_banner(banner: Banner) -> dict[str, object]:
    return {
        "title": banner.title,
        "subtitle": banner.subtitle,
        "image_url": banner.image_url,
        "link_url": banner.link_url,
        "placement": banner.placement,
        "sort_order": banner.sort_order,
        "is_active": banner.is_active,
    }


async def list_admin_banners(
    db: AsyncSession,
    *,
    actor: AdminUser,
    page: int,
    page_size: int,
    placement: str | None = None,
    is_active: bool | None = None,
) -> tuple[list[Banner], int]:
    await _ensure_cms_manage(db, actor)
    return await cms_repository.list_banners(
        db,
        page=page,
        page_size=page_size,
        placement=placement,
        is_active=is_active,
    )


async def create_banner(
    db: AsyncSession,
    *,
    actor: AdminUser,
    title: str,
    subtitle: str | None,
    image_url: str,
    link_url: str | None,
    placement: str,
    sort_order: int,
    is_active: bool,
    ip: str,
) -> Banner:
    await _ensure_cms_manage(db, actor)
    try:
        banner = await cms_repository.create_banner(
            db,
            title=title,
            subtitle=subtitle,
            image_url=image_url,
            link_url=link_url,
            placement=placement,
            sort_order=sort_order,
            is_active=is_active,
        )
        await audit_repository.create_audit_log(
            db,
            actor_type="admin",
            actor_id=actor.id,
            action="cms.banner.created",
            entity=f"banner:{banner.id}",
            before=None,
            after=_snapshot_banner(banner),
            ip=ip,
        )
        await db.commit()
    except Exception:
        await db.rollback()
        raise

    log_json_event(logger, "cms.banner.created", actor_id=actor.id, banner_id=banner.id, ip=ip)
    return banner


async def update_banner(
    db: AsyncSession,
    *,
    actor: AdminUser,
    banner_id: int,
    fields_set: set[str],
    title: str | None,
    subtitle: str | None,
    image_url: str | None,
    link_url: str | None,
    placement: str | None,
    sort_order: int | None,
    is_active: bool | None,
    ip: str,
) -> Banner:
    await _ensure_cms_manage(db, actor)
    banner = await cms_repository.get_banner_by_id(db, banner_id)
    if banner is None:
        raise NotFoundError("Banner not found.")

    before = _snapshot_banner(banner)
    if "title" in fields_set and title is not None:
        banner.title = title
    if "subtitle" in fields_set:
        banner.subtitle = subtitle
    if "image_url" in fields_set and image_url is not None:
        banner.image_url = image_url
    if "link_url" in fields_set:
        banner.link_url = link_url
    if "placement" in fields_set and placement is not None:
        banner.placement = placement
    if "sort_order" in fields_set and sort_order is not None:
        banner.sort_order = sort_order
    if "is_active" in fields_set and is_active is not None:
        banner.is_active = is_active

    try:
        await audit_repository.create_audit_log(
            db,
            actor_type="admin",
            actor_id=actor.id,
            action="cms.banner.updated",
            entity=f"banner:{banner.id}",
            before=before,
            after=_snapshot_banner(banner),
            ip=ip,
        )
        await db.commit()
    except Exception:
        await db.rollback()
        raise

    log_json_event(logger, "cms.banner.updated", actor_id=actor.id, banner_id=banner.id, ip=ip)
    return banner


async def delete_banner(
    db: AsyncSession,
    *,
    actor: AdminUser,
    banner_id: int,
    ip: str,
) -> None:
    await _ensure_cms_manage(db, actor)
    banner = await cms_repository.get_banner_by_id(db, banner_id)
    if banner is None:
        raise NotFoundError("Banner not found.")

    before = _snapshot_banner(banner)
    try:
        await cms_repository.delete_banner(db, banner)
        await audit_repository.create_audit_log(
            db,
            actor_type="admin",
            actor_id=actor.id,
            action="cms.banner.deleted",
            entity=f"banner:{banner_id}",
            before=before,
            after=None,
            ip=ip,
        )
        await db.commit()
    except Exception:
        await db.rollback()
        raise

    log_json_event(logger, "cms.banner.deleted", actor_id=actor.id, banner_id=banner_id, ip=ip)


# ---------------------------------------------------------------------------
# Admin Pages
# ---------------------------------------------------------------------------


def _snapshot_page(page_obj: Page) -> dict[str, object]:
    return {
        "slug": page_obj.slug,
        "title": page_obj.title,
        "content": page_obj.content,
        "seo": page_obj.seo,
        "is_active": page_obj.is_active,
    }


async def list_admin_pages(
    db: AsyncSession,
    *,
    actor: AdminUser,
    page: int,
    page_size: int,
    is_active: bool | None = None,
) -> tuple[list[Page], int]:
    await _ensure_cms_manage(db, actor)
    return await cms_repository.list_pages(
        db,
        page=page,
        page_size=page_size,
        is_active=is_active,
    )


async def get_admin_page(
    db: AsyncSession,
    *,
    actor: AdminUser,
    slug: str,
) -> Page:
    await _ensure_cms_manage(db, actor)
    normalized = _normalize_page_slug(slug)
    page_obj = await cms_repository.get_page_by_slug(db, normalized)
    if page_obj is None:
        raise NotFoundError("Page not found.")
    return page_obj


async def upsert_page(
    db: AsyncSession,
    *,
    actor: AdminUser,
    slug: str,
    fields_set: set[str],
    title: str | None,
    content: str | None,
    seo: dict[str, Any] | None,
    is_active: bool | None,
    ip: str,
) -> Page:
    """Update an existing static page or create it by slug if missing."""
    await _ensure_cms_manage(db, actor)
    normalized = _normalize_page_slug(slug)
    page_obj = await cms_repository.get_page_by_slug(db, normalized)

    try:
        if page_obj is None:
            resolved_title = title or normalized.replace("-", " ").title()
            page_obj = await cms_repository.create_page(
                db,
                slug=normalized,
                title=resolved_title,
                content=content if content is not None else "",
                seo=seo,
                is_active=is_active if is_active is not None else True,
            )
            before = None
            action = "cms.page.created"
        else:
            before = _snapshot_page(page_obj)
            if "title" in fields_set and title is not None:
                page_obj.title = title
            if "content" in fields_set and content is not None:
                page_obj.content = content
            if "seo" in fields_set:
                page_obj.seo = seo
            if "is_active" in fields_set and is_active is not None:
                page_obj.is_active = is_active
            action = "cms.page.updated"

        await audit_repository.create_audit_log(
            db,
            actor_type="admin",
            actor_id=actor.id,
            action=action,
            entity=f"page:{page_obj.slug}",
            before=before,
            after=_snapshot_page(page_obj),
            ip=ip,
        )
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise ConflictError("Page slug conflict.") from exc
    except Exception:
        await db.rollback()
        raise

    log_json_event(logger, action, actor_id=actor.id, slug=page_obj.slug, ip=ip)
    return page_obj


# ---------------------------------------------------------------------------
# Admin FAQs
# ---------------------------------------------------------------------------


def _snapshot_faq(faq: Faq) -> dict[str, object]:
    return {
        "question": faq.question,
        "answer": faq.answer,
        "category": faq.category,
        "sort_order": faq.sort_order,
        "is_active": faq.is_active,
    }


async def list_admin_faqs(
    db: AsyncSession,
    *,
    actor: AdminUser,
    page: int,
    page_size: int,
    category: str | None = None,
    is_active: bool | None = None,
) -> tuple[list[Faq], int]:
    await _ensure_cms_manage(db, actor)
    return await cms_repository.list_faqs(
        db,
        page=page,
        page_size=page_size,
        category=category,
        is_active=is_active,
    )


async def create_faq(
    db: AsyncSession,
    *,
    actor: AdminUser,
    question: str,
    answer: str,
    category: str | None,
    sort_order: int,
    is_active: bool,
    ip: str,
) -> Faq:
    await _ensure_cms_manage(db, actor)
    try:
        faq = await cms_repository.create_faq(
            db,
            question=question,
            answer=answer,
            category=category,
            sort_order=sort_order,
            is_active=is_active,
        )
        await audit_repository.create_audit_log(
            db,
            actor_type="admin",
            actor_id=actor.id,
            action="cms.faq.created",
            entity=f"faq:{faq.id}",
            before=None,
            after=_snapshot_faq(faq),
            ip=ip,
        )
        await db.commit()
    except Exception:
        await db.rollback()
        raise

    log_json_event(logger, "cms.faq.created", actor_id=actor.id, faq_id=faq.id, ip=ip)
    return faq


async def update_faq(
    db: AsyncSession,
    *,
    actor: AdminUser,
    faq_id: int,
    fields_set: set[str],
    question: str | None,
    answer: str | None,
    category: str | None,
    sort_order: int | None,
    is_active: bool | None,
    ip: str,
) -> Faq:
    await _ensure_cms_manage(db, actor)
    faq = await cms_repository.get_faq_by_id(db, faq_id)
    if faq is None:
        raise NotFoundError("FAQ not found.")

    before = _snapshot_faq(faq)
    if "question" in fields_set and question is not None:
        faq.question = question
    if "answer" in fields_set and answer is not None:
        faq.answer = answer
    if "category" in fields_set:
        faq.category = category
    if "sort_order" in fields_set and sort_order is not None:
        faq.sort_order = sort_order
    if "is_active" in fields_set and is_active is not None:
        faq.is_active = is_active

    try:
        await audit_repository.create_audit_log(
            db,
            actor_type="admin",
            actor_id=actor.id,
            action="cms.faq.updated",
            entity=f"faq:{faq.id}",
            before=before,
            after=_snapshot_faq(faq),
            ip=ip,
        )
        await db.commit()
    except Exception:
        await db.rollback()
        raise

    log_json_event(logger, "cms.faq.updated", actor_id=actor.id, faq_id=faq.id, ip=ip)
    return faq


async def delete_faq(
    db: AsyncSession,
    *,
    actor: AdminUser,
    faq_id: int,
    ip: str,
) -> None:
    await _ensure_cms_manage(db, actor)
    faq = await cms_repository.get_faq_by_id(db, faq_id)
    if faq is None:
        raise NotFoundError("FAQ not found.")

    before = _snapshot_faq(faq)
    try:
        await cms_repository.delete_faq(db, faq)
        await audit_repository.create_audit_log(
            db,
            actor_type="admin",
            actor_id=actor.id,
            action="cms.faq.deleted",
            entity=f"faq:{faq_id}",
            before=before,
            after=None,
            ip=ip,
        )
        await db.commit()
    except Exception:
        await db.rollback()
        raise

    log_json_event(logger, "cms.faq.deleted", actor_id=actor.id, faq_id=faq_id, ip=ip)


# ---------------------------------------------------------------------------
# Admin Reviews
# ---------------------------------------------------------------------------


def _snapshot_review(review: Review) -> dict[str, object]:
    return {
        "product_id": review.product_id,
        "name": review.name,
        "rating": review.rating,
        "text": review.text,
        "order_id": review.order_id,
        "is_active": review.is_active,
    }


async def list_admin_reviews(
    db: AsyncSession,
    *,
    actor: AdminUser,
    page: int,
    page_size: int,
    product_id: int | None = None,
    is_active: bool | None = None,
) -> tuple[list[AdminReviewResponse], int]:
    await _ensure_cms_manage(db, actor)
    items, total = await cms_repository.list_admin_reviews(
        db,
        page=page,
        page_size=page_size,
        product_id=product_id,
        is_active=is_active,
    )
    return [_to_admin_review_response(item) for item in items], total


async def create_review(
    db: AsyncSession,
    *,
    actor: AdminUser,
    product_id: int,
    name: str,
    rating: int,
    text: str,
    order_id: int | None,
    is_active: bool,
    ip: str,
) -> AdminReviewResponse:
    await _ensure_cms_manage(db, actor)
    product = await cms_repository.get_active_product_by_id(db, product_id)
    if product is None:
        raise NotFoundError("Product not found.")
    if order_id is not None:
        order = await cms_repository.get_order_by_id(db, order_id)
        if order is None:
            raise NotFoundError("Order not found.")

    try:
        review = await cms_repository.create_review(
            db,
            product_id=product_id,
            name=name,
            rating=rating,
            text=text,
            order_id=order_id,
            is_active=is_active,
        )
        await audit_repository.create_audit_log(
            db,
            actor_type="admin",
            actor_id=actor.id,
            action="cms.review.created",
            entity=f"review:{review.id}",
            before=None,
            after=_snapshot_review(review),
            ip=ip,
        )
        await db.commit()
    except Exception:
        await db.rollback()
        raise

    log_json_event(logger, "cms.review.created", actor_id=actor.id, review_id=review.id, ip=ip)
    return _to_admin_review_response(review)


async def update_review(
    db: AsyncSession,
    *,
    actor: AdminUser,
    review_id: int,
    fields_set: set[str],
    product_id: int | None,
    name: str | None,
    rating: int | None,
    text: str | None,
    order_id: int | None,
    is_active: bool | None,
    ip: str,
) -> AdminReviewResponse:
    await _ensure_cms_manage(db, actor)
    review = await cms_repository.get_review_by_id(db, review_id)
    if review is None:
        raise NotFoundError("Review not found.")

    before = _snapshot_review(review)

    if "product_id" in fields_set and product_id is not None:
        product = await cms_repository.get_active_product_by_id(db, product_id)
        if product is None:
            raise NotFoundError("Product not found.")
        review.product_id = product_id

    if "order_id" in fields_set:
        if order_id is not None:
            order = await cms_repository.get_order_by_id(db, order_id)
            if order is None:
                raise NotFoundError("Order not found.")
        review.order_id = order_id

    if "name" in fields_set and name is not None:
        review.name = name
    if "rating" in fields_set and rating is not None:
        review.rating = rating
    if "text" in fields_set and text is not None:
        review.text = text
    if "is_active" in fields_set and is_active is not None:
        review.is_active = is_active

    try:
        await db.flush()
        await audit_repository.create_audit_log(
            db,
            actor_type="admin",
            actor_id=actor.id,
            action="cms.review.updated",
            entity=f"review:{review.id}",
            before=before,
            after=_snapshot_review(review),
            ip=ip,
        )
        await db.commit()
    except Exception:
        await db.rollback()
        raise

    reloaded = await cms_repository.get_review_by_id(db, review.id)
    assert reloaded is not None
    log_json_event(logger, "cms.review.updated", actor_id=actor.id, review_id=review.id, ip=ip)
    return _to_admin_review_response(reloaded)


async def delete_review(
    db: AsyncSession,
    *,
    actor: AdminUser,
    review_id: int,
    ip: str,
) -> None:
    await _ensure_cms_manage(db, actor)
    review = await cms_repository.get_review_by_id(db, review_id)
    if review is None:
        raise NotFoundError("Review not found.")

    before = _snapshot_review(review)
    try:
        await cms_repository.delete_review(db, review)
        await audit_repository.create_audit_log(
            db,
            actor_type="admin",
            actor_id=actor.id,
            action="cms.review.deleted",
            entity=f"review:{review_id}",
            before=before,
            after=None,
            ip=ip,
        )
        await db.commit()
    except Exception:
        await db.rollback()
        raise

    log_json_event(logger, "cms.review.deleted", actor_id=actor.id, review_id=review_id, ip=ip)


# ---------------------------------------------------------------------------
# Public CMS, Reviews & Contact Form
# ---------------------------------------------------------------------------


async def list_public_banners(
    db: AsyncSession,
    *,
    placement: str | None = None,
) -> list[Banner]:
    return await cms_repository.list_active_banners(db, placement=placement)


async def get_public_page(db: AsyncSession, *, slug: str) -> Page:
    normalized = _normalize_page_slug(slug)
    page_obj = await cms_repository.get_page_by_slug(db, normalized, active_only=True)
    if page_obj is None:
        raise NotFoundError("Page not found.")
    return page_obj


async def list_public_faqs(
    db: AsyncSession,
    *,
    category: str | None = None,
) -> list[Faq]:
    return await cms_repository.list_active_faqs(db, category=category)


async def list_public_reviews(
    db: AsyncSession,
    *,
    page: int,
    page_size: int,
    category_id: int | None = None,
    product_id: int | None = None,
) -> PublicReviewListResponse:
    items, total, avg_rating, total_reviews, categories = await cms_repository.list_public_reviews(
        db,
        page=page,
        page_size=page_size,
        category_id=category_id,
        product_id=product_id,
    )
    return PublicReviewListResponse(
        items=[_to_public_review_item(item) for item in items],
        total=total,
        page=page,
        page_size=page_size,
        average_rating=avg_rating,
        total_reviews=total_reviews,
        categories=[
            PublicReviewCategorySummary(
                category_id=cat_id,
                category_name=cat_name,
                category_slug=cat_slug,
                review_count=count,
            )
            for cat_id, cat_name, cat_slug, count in categories
        ],
    )


async def submit_contact_message(
    db: AsyncSession,
    *,
    name: str,
    phone: str,
    message: str,
    website: str | None,
    ip: str,
) -> None:
    """Save a valid contact form submission; silently discard honeypot bot hits."""
    if website is not None and website.strip():
        log_json_event(logger, "contact.honeypot_discarded", ip=ip)
        return

    normalized_phone = normalize_bd_phone(phone)
    try:
        entry = await cms_repository.create_contact_message(
            db,
            name=name,
            phone=normalized_phone,
            message=message,
        )
        await db.commit()
    except Exception:
        await db.rollback()
        raise

    log_json_event(logger, "contact.submitted", contact_message_id=entry.id, ip=ip)

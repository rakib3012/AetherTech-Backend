"""Transactional service for Brand CRUD and public storefront brand queries."""

import logging
import re

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from core.exceptions import (
    ConflictError,
    NotFoundError,
    PermissionDeniedError,
    ValidationDomainError,
)
from core.permissions import CATALOG_MANAGE
from models.admin import AdminUser
from models.brand import Brand
from repositories import audit_repository, brand_repository
from services.auth_service import get_admin_permissions
from utils.helpers import log_json_event

logger = logging.getLogger("aethertech.brands")

_SLUG_CLEAN_RE = re.compile(r"[^a-z0-9]+")


def _normalize_slug(raw: str) -> str:
    slug = _SLUG_CLEAN_RE.sub("-", raw.strip().lower()).strip("-")
    if not slug:
        raise ValidationDomainError(
            "Brand slug cannot be empty.",
            field_errors={"slug": "Provide a valid alphanumeric slug."},
        )
    if len(slug) > 140:
        slug = slug[:140].strip("-")
    if not slug:
        raise ValidationDomainError(
            "Brand slug cannot be empty.",
            field_errors={"slug": "Provide a valid alphanumeric slug."},
        )
    return slug


def _snapshot_brand(brand: Brand) -> dict[str, object]:
    return {
        "name": brand.name,
        "slug": brand.slug,
        "image_url": brand.image_url,
        "is_active": brand.is_active,
        "sort_order": brand.sort_order,
    }


async def _ensure_catalog_manage(db: AsyncSession, actor: AdminUser) -> None:
    perms = await get_admin_permissions(db, actor.role)
    if CATALOG_MANAGE not in perms:
        raise PermissionDeniedError(f"Missing required permission: {CATALOG_MANAGE}")


async def list_admin_brands(
    db: AsyncSession,
    *,
    actor: AdminUser,
    page: int,
    page_size: int,
    search: str | None = None,
    is_active: bool | None = None,
) -> tuple[list[Brand], int]:
    """Return paginated, filtered brands for admin management."""
    await _ensure_catalog_manage(db, actor)
    return await brand_repository.list_brands(
        db,
        page=page,
        page_size=page_size,
        search=search,
        is_active=is_active,
    )


async def get_admin_brand(
    db: AsyncSession,
    *,
    actor: AdminUser,
    brand_id: int,
) -> Brand:
    """Fetch a single brand by ID for admin management."""
    await _ensure_catalog_manage(db, actor)
    brand = await brand_repository.get_brand_by_id(db, brand_id)
    if brand is None:
        raise NotFoundError("Brand not found.")
    return brand


async def create_brand(
    db: AsyncSession,
    *,
    actor: AdminUser,
    name: str,
    slug: str | None,
    image_url: str | None,
    is_active: bool,
    sort_order: int,
    ip: str,
) -> Brand:
    """Create a brand, validate slug uniqueness, and write an audit log."""
    await _ensure_catalog_manage(db, actor)
    normalized_slug = _normalize_slug(slug if slug is not None else name)

    if await brand_repository.get_brand_by_slug(db, normalized_slug) is not None:
        raise ConflictError(
            "A brand with this slug already exists.",
            field_errors={"slug": "Slug is already in use."},
        )

    try:
        brand = await brand_repository.create_brand(
            db,
            name=name,
            slug=normalized_slug,
            image_url=image_url,
            is_active=is_active,
            sort_order=sort_order,
        )
        await audit_repository.create_audit_log(
            db,
            actor_type="admin",
            actor_id=actor.id,
            action="brand.created",
            entity=f"brand:{brand.id}",
            before=None,
            after=_snapshot_brand(brand),
            ip=ip,
        )
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise ConflictError("A brand with this slug already exists.") from exc
    except Exception:
        await db.rollback()
        raise

    log_json_event(
        logger,
        "brand.created",
        actor_id=actor.id,
        brand_id=brand.id,
        slug=brand.slug,
        ip=ip,
    )
    return brand


async def update_brand(
    db: AsyncSession,
    *,
    actor: AdminUser,
    brand_id: int,
    fields_set: set[str],
    name: str | None,
    slug: str | None,
    image_url: str | None,
    is_active: bool | None,
    sort_order: int | None,
    ip: str,
) -> Brand:
    """Update a brand, enforce slug uniqueness, and write an audit log."""
    await _ensure_catalog_manage(db, actor)
    brand = await brand_repository.get_brand_by_id(db, brand_id)
    if brand is None:
        raise NotFoundError("Brand not found.")

    before_state = _snapshot_brand(brand)

    if "name" in fields_set:
        if name is None:
            raise ValidationDomainError(
                "Brand name cannot be null.",
                field_errors={"name": "Provide a valid brand name."},
            )
        brand.name = name

    if "slug" in fields_set:
        if slug is None:
            raise ValidationDomainError(
                "Brand slug cannot be null.",
                field_errors={"slug": "Provide a valid slug."},
            )
        normalized_slug = _normalize_slug(slug)
        existing = await brand_repository.get_brand_by_slug(db, normalized_slug)
        if existing is not None and existing.id != brand.id:
            raise ConflictError(
                "A brand with this slug already exists.",
                field_errors={"slug": "Slug is already in use."},
            )
        brand.slug = normalized_slug

    if "image_url" in fields_set:
        brand.image_url = image_url

    if "is_active" in fields_set and is_active is not None:
        brand.is_active = is_active

    if "sort_order" in fields_set and sort_order is not None:
        brand.sort_order = sort_order

    after_state = _snapshot_brand(brand)

    try:
        await audit_repository.create_audit_log(
            db,
            actor_type="admin",
            actor_id=actor.id,
            action="brand.updated",
            entity=f"brand:{brand.id}",
            before=before_state,
            after=after_state,
            ip=ip,
        )
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise ConflictError("A brand with this slug already exists.") from exc
    except Exception:
        await db.rollback()
        raise

    log_json_event(
        logger,
        "brand.updated",
        actor_id=actor.id,
        brand_id=brand.id,
        ip=ip,
    )
    return brand


async def delete_brand(
    db: AsyncSession,
    *,
    actor: AdminUser,
    brand_id: int,
    ip: str,
) -> None:
    """Delete a brand and write an audit log."""
    await _ensure_catalog_manage(db, actor)
    brand = await brand_repository.get_brand_by_id(db, brand_id)
    if brand is None:
        raise NotFoundError("Brand not found.")

    before_state = _snapshot_brand(brand)
    try:
        await brand_repository.delete_brand(db, brand)
        await audit_repository.create_audit_log(
            db,
            actor_type="admin",
            actor_id=actor.id,
            action="brand.deleted",
            entity=f"brand:{brand_id}",
            before=before_state,
            after=None,
            ip=ip,
        )
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise ConflictError("Brand is still referenced and cannot be deleted.") from exc
    except Exception:
        await db.rollback()
        raise

    log_json_event(logger, "brand.deleted", actor_id=actor.id, brand_id=brand_id, ip=ip)


async def list_public_brands(
    db: AsyncSession,
    *,
    page: int,
    page_size: int,
    search: str | None = None,
) -> tuple[list[Brand], int]:
    """Return active brands for the public storefront."""
    return await brand_repository.list_brands(
        db,
        page=page,
        page_size=page_size,
        search=search,
        is_active=True,
    )


async def get_public_brand_by_slug(db: AsyncSession, *, slug: str) -> Brand:
    """Fetch a single active brand by slug for the storefront."""
    brand = await brand_repository.get_brand_by_slug(
        db,
        slug.strip().lower(),
        active_only=True,
    )
    if brand is None:
        raise NotFoundError("Brand not found.")
    return brand

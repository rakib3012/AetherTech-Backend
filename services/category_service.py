"""Transactional service for Category CRUD, hierarchy validation, and storefront tree."""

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
from models.category import Category
from repositories import audit_repository, category_repository
from schemas.category import CategoryTreeNodeResponse
from services.auth_service import get_admin_permissions
from utils.helpers import log_json_event

logger = logging.getLogger("aethertech.categories")

_SLUG_CLEAN_RE = re.compile(r"[^a-z0-9]+")


def _normalize_slug(raw: str) -> str:
    slug = _SLUG_CLEAN_RE.sub("-", raw.strip().lower()).strip("-")
    if not slug:
        raise ValidationDomainError(
            "Category slug cannot be empty.",
            field_errors={"slug": "Provide a valid alphanumeric slug."},
        )
    if len(slug) > 140:
        slug = slug[:140].strip("-")
    return slug


def _snapshot_category(category: Category) -> dict[str, object]:
    return {
        "parent_id": category.parent_id,
        "name": category.name,
        "slug": category.slug,
        "image_url": category.image_url,
        "is_active": category.is_active,
        "sort_order": category.sort_order,
    }


async def _ensure_catalog_manage(db: AsyncSession, actor: AdminUser) -> None:
    perms = await get_admin_permissions(db, actor.role)
    if CATALOG_MANAGE not in perms:
        raise PermissionDeniedError(f"Missing required permission: {CATALOG_MANAGE}")


async def _validate_parent(
    db: AsyncSession,
    *,
    parent_id: int | None,
    self_id: int | None = None,
) -> None:
    if parent_id is None:
        return
    if self_id is not None and parent_id == self_id:
        raise ValidationDomainError(
            "A category cannot be its own parent.",
            field_errors={"parent_id": "Choose a different parent category."},
        )

    parent = await category_repository.get_category_by_id(db, parent_id)
    if parent is None:
        raise NotFoundError("Parent category not found.")

    if self_id is None:
        return

    # Walk up ancestors to reject circular hierarchies (A -> B -> A).
    visited: set[int] = {self_id}
    current: Category | None = parent
    while current is not None:
        if current.id in visited:
            raise ValidationDomainError(
                "Circular category hierarchy is not allowed.",
                field_errors={"parent_id": "Selected parent creates a cycle."},
            )
        visited.add(current.id)
        if current.parent_id is None:
            break
        current = await category_repository.get_category_by_id(db, current.parent_id)


async def list_admin_categories(
    db: AsyncSession,
    *,
    actor: AdminUser,
    page: int,
    page_size: int,
    search: str | None = None,
    parent_id: int | None = None,
    is_active: bool | None = None,
) -> tuple[list[Category], int]:
    """Return paginated, filtered categories for admin management."""
    await _ensure_catalog_manage(db, actor)
    return await category_repository.list_categories(
        db,
        page=page,
        page_size=page_size,
        search=search,
        parent_id=parent_id,
        is_active=is_active,
    )


async def get_admin_category(
    db: AsyncSession,
    *,
    actor: AdminUser,
    category_id: int,
) -> Category:
    """Fetch a single category by ID for admin management."""
    await _ensure_catalog_manage(db, actor)
    category = await category_repository.get_category_by_id(db, category_id)
    if category is None:
        raise NotFoundError("Category not found.")
    return category


async def create_category(
    db: AsyncSession,
    *,
    actor: AdminUser,
    name: str,
    slug: str | None,
    parent_id: int | None,
    image_url: str | None,
    is_active: bool,
    sort_order: int,
    ip: str,
) -> Category:
    """Create a category, validate parent/slug uniqueness, and write an audit log."""
    await _ensure_catalog_manage(db, actor)
    normalized_slug = _normalize_slug(slug if slug is not None else name)
    await _validate_parent(db, parent_id=parent_id)

    if await category_repository.get_category_by_slug(db, normalized_slug) is not None:
        raise ConflictError(
            "A category with this slug already exists.",
            field_errors={"slug": "Slug is already in use."},
        )

    try:
        category = await category_repository.create_category(
            db,
            parent_id=parent_id,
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
            action="category.created",
            entity=f"category:{category.id}",
            before=None,
            after=_snapshot_category(category),
            ip=ip,
        )
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise ConflictError("A category with this slug already exists.") from exc
    except Exception:
        await db.rollback()
        raise

    log_json_event(
        logger,
        "category.created",
        actor_id=actor.id,
        category_id=category.id,
        slug=category.slug,
        ip=ip,
    )
    return category


async def update_category(
    db: AsyncSession,
    *,
    actor: AdminUser,
    category_id: int,
    fields_set: set[str],
    name: str | None,
    slug: str | None,
    parent_id: int | None,
    image_url: str | None,
    is_active: bool | None,
    sort_order: int | None,
    ip: str,
) -> Category:
    """Update a category, enforce hierarchy/slug rules, and write an audit log."""
    await _ensure_catalog_manage(db, actor)
    category = await category_repository.get_category_by_id(db, category_id)
    if category is None:
        raise NotFoundError("Category not found.")

    before_state = _snapshot_category(category)

    if "parent_id" in fields_set:
        await _validate_parent(db, parent_id=parent_id, self_id=category.id)
        category.parent_id = parent_id

    if "name" in fields_set and name is not None:
        category.name = name

    if "slug" in fields_set:
        if slug is None:
            raise ValidationDomainError(
                "Category slug cannot be null.",
                field_errors={"slug": "Provide a valid slug."},
            )
        normalized_slug = _normalize_slug(slug)
        existing = await category_repository.get_category_by_slug(db, normalized_slug)
        if existing is not None and existing.id != category.id:
            raise ConflictError(
                "A category with this slug already exists.",
                field_errors={"slug": "Slug is already in use."},
            )
        category.slug = normalized_slug

    if "image_url" in fields_set:
        category.image_url = image_url

    if "is_active" in fields_set and is_active is not None:
        category.is_active = is_active

    if "sort_order" in fields_set and sort_order is not None:
        category.sort_order = sort_order

    after_state = _snapshot_category(category)

    try:
        await audit_repository.create_audit_log(
            db,
            actor_type="admin",
            actor_id=actor.id,
            action="category.updated",
            entity=f"category:{category.id}",
            before=before_state,
            after=after_state,
            ip=ip,
        )
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise ConflictError("A category with this slug already exists.") from exc
    except Exception:
        await db.rollback()
        raise

    log_json_event(
        logger,
        "category.updated",
        actor_id=actor.id,
        category_id=category.id,
        ip=ip,
    )
    return category


async def delete_category(
    db: AsyncSession,
    *,
    actor: AdminUser,
    category_id: int,
    ip: str,
) -> None:
    """Delete a leaf category (blocked if child categories exist) and write an audit log."""
    await _ensure_catalog_manage(db, actor)
    category = await category_repository.get_category_by_id(db, category_id)
    if category is None:
        raise NotFoundError("Category not found.")

    if await category_repository.has_children(db, category.id):
        raise ConflictError("Cannot delete a category that still has child categories.")

    before_state = _snapshot_category(category)
    try:
        await category_repository.delete_category(db, category)
        await audit_repository.create_audit_log(
            db,
            actor_type="admin",
            actor_id=actor.id,
            action="category.deleted",
            entity=f"category:{category_id}",
            before=before_state,
            after=None,
            ip=ip,
        )
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise ConflictError("Category is still referenced and cannot be deleted.") from exc
    except Exception:
        await db.rollback()
        raise

    log_json_event(logger, "category.deleted", actor_id=actor.id, category_id=category_id, ip=ip)


async def list_public_category_tree(db: AsyncSession) -> list[CategoryTreeNodeResponse]:
    """Build an ordered tree of active categories for the public storefront."""
    active_categories = await category_repository.list_active_categories(db)
    nodes_by_id: dict[int, CategoryTreeNodeResponse] = {
        cat.id: CategoryTreeNodeResponse(
            id=cat.id,
            parent_id=cat.parent_id,
            name=cat.name,
            slug=cat.slug,
            image_url=cat.image_url,
            sort_order=cat.sort_order,
        )
        for cat in active_categories
    }

    roots: list[CategoryTreeNodeResponse] = []
    for cat in active_categories:
        node = nodes_by_id[cat.id]
        if cat.parent_id is None:
            roots.append(node)
        elif cat.parent_id in nodes_by_id:
            nodes_by_id[cat.parent_id].children.append(node)
    return roots


async def get_public_category_by_slug(db: AsyncSession, *, slug: str) -> Category:
    """Fetch a single active category by slug for the storefront."""
    category = await category_repository.get_category_by_slug(
        db,
        slug.strip().lower(),
        active_only=True,
    )
    if category is None:
        raise NotFoundError("Category not found.")
    return category

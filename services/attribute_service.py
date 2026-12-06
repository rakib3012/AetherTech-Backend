"""Transactional service for per-category AttributeDef CRUD and schema reads."""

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
from models.attribute import AttributeDef
from repositories import attribute_repository, audit_repository, category_repository
from services.auth_service import get_admin_permissions
from utils.helpers import log_json_event

logger = logging.getLogger("aethertech.attributes")

_KEY_CLEAN_RE = re.compile(r"[^a-z0-9]+")
_VALID_TYPES = frozenset({"text", "number", "boolean", "select"})


def _normalize_key(raw: str) -> str:
    key = _KEY_CLEAN_RE.sub("_", raw.strip().lower()).strip("_")
    if not key:
        raise ValidationDomainError(
            "Attribute key cannot be empty.",
            field_errors={"key": "Provide a valid alphanumeric snake_case key."},
        )
    if len(key) > 80:
        key = key[:80].strip("_")
    if not key:
        raise ValidationDomainError(
            "Attribute key cannot be empty.",
            field_errors={"key": "Provide a valid alphanumeric snake_case key."},
        )
    return key


def _validate_type_and_options(
    *,
    attr_type: str,
    options: list[str] | None,
) -> list[str] | None:
    if attr_type not in _VALID_TYPES:
        raise ValidationDomainError(
            "Invalid attribute type.",
            field_errors={"type": "Type must be one of: text, number, boolean, select."},
        )

    if attr_type == "select":
        if not options:
            raise ValidationDomainError(
                "Options are required when type is 'select'.",
                field_errors={"options": "Provide at least one non-empty unique option."},
            )
        cleaned: list[str] = []
        seen: set[str] = set()
        for item in options:
            opt = item.strip()
            if not opt:
                raise ValidationDomainError(
                    "Select options cannot contain empty values.",
                    field_errors={"options": "Every option must be non-empty."},
                )
            if opt in seen:
                raise ValidationDomainError(
                    "Select options must be unique.",
                    field_errors={"options": "Duplicate options are not allowed."},
                )
            seen.add(opt)
            cleaned.append(opt)
        return cleaned

    if options is not None and len(options) > 0:
        raise ValidationDomainError(
            "Options are only allowed when type is 'select'.",
            field_errors={"options": "Remove options for non-select attribute types."},
        )
    return None


def _snapshot_attribute(attr: AttributeDef) -> dict[str, object]:
    return {
        "category_id": attr.category_id,
        "key": attr.key,
        "label": attr.label,
        "type": attr.type,
        "unit": attr.unit,
        "options": list(attr.options) if attr.options is not None else None,
        "is_filterable": attr.is_filterable,
        "sort_order": attr.sort_order,
    }


async def _ensure_catalog_manage(db: AsyncSession, actor: AdminUser) -> None:
    perms = await get_admin_permissions(db, actor.role)
    if CATALOG_MANAGE not in perms:
        raise PermissionDeniedError(f"Missing required permission: {CATALOG_MANAGE}")


async def list_admin_attribute_defs(
    db: AsyncSession,
    *,
    actor: AdminUser,
    page: int,
    page_size: int,
    category_id: int | None = None,
    is_filterable: bool | None = None,
    search: str | None = None,
) -> tuple[list[AttributeDef], int]:
    """Return paginated, filtered attribute definitions for admin management."""
    await _ensure_catalog_manage(db, actor)
    return await attribute_repository.list_attribute_defs(
        db,
        page=page,
        page_size=page_size,
        category_id=category_id,
        is_filterable=is_filterable,
        search=search,
    )


async def get_admin_attribute_def(
    db: AsyncSession,
    *,
    actor: AdminUser,
    attribute_id: int,
) -> AttributeDef:
    """Fetch a single attribute definition by ID for admin management."""
    await _ensure_catalog_manage(db, actor)
    attribute_def = await attribute_repository.get_attribute_def_by_id(db, attribute_id)
    if attribute_def is None:
        raise NotFoundError("Attribute definition not found.")
    return attribute_def


async def create_attribute_def(
    db: AsyncSession,
    *,
    actor: AdminUser,
    category_id: int,
    key: str | None,
    label: str,
    attr_type: str,
    unit: str | None,
    options: list[str] | None,
    is_filterable: bool,
    sort_order: int,
    ip: str,
) -> AttributeDef:
    """Create a category attribute definition, validate uniqueness, and write an audit log."""
    await _ensure_catalog_manage(db, actor)

    category = await category_repository.get_category_by_id(db, category_id)
    if category is None:
        raise NotFoundError("Category not found.")

    normalized_key = _normalize_key(key if key is not None else label)
    validated_options = _validate_type_and_options(attr_type=attr_type, options=options)

    existing = await attribute_repository.get_attribute_def_by_category_and_key(
        db,
        category_id,
        normalized_key,
    )
    if existing is not None:
        raise ConflictError(
            "An attribute definition with this key already exists for the category.",
            field_errors={"key": "Key is already in use for this category."},
        )

    try:
        attribute_def = await attribute_repository.create_attribute_def(
            db,
            category_id=category_id,
            key=normalized_key,
            label=label,
            attr_type=attr_type,
            unit=unit,
            options=validated_options,
            is_filterable=is_filterable,
            sort_order=sort_order,
        )
        await audit_repository.create_audit_log(
            db,
            actor_type="admin",
            actor_id=actor.id,
            action="attribute_def.created",
            entity=f"attribute_def:{attribute_def.id}",
            before=None,
            after=_snapshot_attribute(attribute_def),
            ip=ip,
        )
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise ConflictError(
            "An attribute definition with this key already exists for the category."
        ) from exc
    except Exception:
        await db.rollback()
        raise

    log_json_event(
        logger,
        "attribute_def.created",
        actor_id=actor.id,
        attribute_id=attribute_def.id,
        category_id=category_id,
        key=attribute_def.key,
        ip=ip,
    )
    return attribute_def


async def update_attribute_def(
    db: AsyncSession,
    *,
    actor: AdminUser,
    attribute_id: int,
    fields_set: set[str],
    category_id: int | None,
    key: str | None,
    label: str | None,
    attr_type: str | None,
    unit: str | None,
    options: list[str] | None,
    is_filterable: bool | None,
    sort_order: int | None,
    ip: str,
) -> AttributeDef:
    """Update a category attribute definition, validate rules, and write an audit log."""
    await _ensure_catalog_manage(db, actor)
    attribute_def = await attribute_repository.get_attribute_def_by_id(db, attribute_id)
    if attribute_def is None:
        raise NotFoundError("Attribute definition not found.")

    before_state = _snapshot_attribute(attribute_def)

    target_category_id = attribute_def.category_id
    if "category_id" in fields_set:
        if category_id is None:
            raise ValidationDomainError(
                "Category ID cannot be null.",
                field_errors={"category_id": "Provide a valid category ID."},
            )
        category = await category_repository.get_category_by_id(db, category_id)
        if category is None:
            raise NotFoundError("Category not found.")
        target_category_id = category_id

    target_key = attribute_def.key
    if "key" in fields_set:
        if key is None:
            raise ValidationDomainError(
                "Attribute key cannot be null.",
                field_errors={"key": "Provide a valid key."},
            )
        target_key = _normalize_key(key)

    if target_category_id != attribute_def.category_id or target_key != attribute_def.key:
        existing = await attribute_repository.get_attribute_def_by_category_and_key(
            db,
            target_category_id,
            target_key,
        )
        if existing is not None and existing.id != attribute_def.id:
            raise ConflictError(
                "An attribute definition with this key already exists for the category.",
                field_errors={"key": "Key is already in use for this category."},
            )

    attribute_def.category_id = target_category_id
    attribute_def.key = target_key

    if "label" in fields_set:
        if label is None:
            raise ValidationDomainError(
                "Attribute label cannot be null.",
                field_errors={"label": "Provide a valid label."},
            )
        attribute_def.label = label

    target_type = attribute_def.type
    if "type" in fields_set:
        if attr_type is None:
            raise ValidationDomainError(
                "Attribute type cannot be null.",
                field_errors={"type": "Provide a valid attribute type."},
            )
        target_type = attr_type

    candidate_options = (
        options
        if "options" in fields_set
        else (None if target_type != "select" else attribute_def.options)
    )
    validated_options = _validate_type_and_options(
        attr_type=target_type,
        options=candidate_options,
    )
    attribute_def.type = target_type
    attribute_def.options = validated_options

    if "unit" in fields_set:
        attribute_def.unit = unit

    if "is_filterable" in fields_set and is_filterable is not None:
        attribute_def.is_filterable = is_filterable

    if "sort_order" in fields_set and sort_order is not None:
        attribute_def.sort_order = sort_order

    after_state = _snapshot_attribute(attribute_def)

    try:
        await audit_repository.create_audit_log(
            db,
            actor_type="admin",
            actor_id=actor.id,
            action="attribute_def.updated",
            entity=f"attribute_def:{attribute_def.id}",
            before=before_state,
            after=after_state,
            ip=ip,
        )
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise ConflictError(
            "An attribute definition with this key already exists for the category."
        ) from exc
    except Exception:
        await db.rollback()
        raise

    log_json_event(
        logger,
        "attribute_def.updated",
        actor_id=actor.id,
        attribute_id=attribute_def.id,
        ip=ip,
    )
    return attribute_def


async def delete_attribute_def(
    db: AsyncSession,
    *,
    actor: AdminUser,
    attribute_id: int,
    ip: str,
) -> None:
    """Delete an attribute definition and write an audit log."""
    await _ensure_catalog_manage(db, actor)
    attribute_def = await attribute_repository.get_attribute_def_by_id(db, attribute_id)
    if attribute_def is None:
        raise NotFoundError("Attribute definition not found.")

    before_state = _snapshot_attribute(attribute_def)
    try:
        await attribute_repository.delete_attribute_def(db, attribute_def)
        await audit_repository.create_audit_log(
            db,
            actor_type="admin",
            actor_id=actor.id,
            action="attribute_def.deleted",
            entity=f"attribute_def:{attribute_id}",
            before=before_state,
            after=None,
            ip=ip,
        )
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise ConflictError(
            "Attribute definition is still referenced and cannot be deleted."
        ) from exc
    except Exception:
        await db.rollback()
        raise

    log_json_event(
        logger,
        "attribute_def.deleted",
        actor_id=actor.id,
        attribute_id=attribute_id,
        ip=ip,
    )


async def list_public_attribute_defs(
    db: AsyncSession,
    *,
    page: int,
    page_size: int,
    category_id: int | None = None,
    category_slug: str | None = None,
    is_filterable: bool | None = None,
) -> tuple[list[AttributeDef], int]:
    """Return attribute definitions on active categories for public filtering/schemas."""
    cleaned_slug = (
        category_slug.strip().lower() if category_slug and category_slug.strip() else None
    )
    return await attribute_repository.list_attribute_defs(
        db,
        page=page,
        page_size=page_size,
        category_id=category_id,
        category_slug=cleaned_slug,
        is_filterable=is_filterable,
        active_category_only=True,
    )


async def list_public_category_attributes(
    db: AsyncSession,
    *,
    category_slug: str,
    is_filterable: bool | None = None,
) -> list[AttributeDef]:
    """Return the ordered attribute schema for an active category by slug."""
    category = await category_repository.get_category_by_slug(
        db,
        category_slug.strip().lower(),
        active_only=True,
    )
    if category is None:
        raise NotFoundError("Category not found.")
    return await attribute_repository.list_attribute_defs_for_category(
        db,
        category_id=category.id,
        is_filterable=is_filterable,
    )

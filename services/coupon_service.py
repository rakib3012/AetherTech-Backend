"""Coupon discount evaluation engine and transactional Admin Coupon CRUD."""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Decimal

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from core.exceptions import (
    ConflictError,
    NotFoundError,
    PermissionDeniedError,
    ValidationDomainError,
)
from core.permissions import COUPON_MANAGE
from models.admin import AdminUser
from models.base import utc_now
from models.coupon import Coupon
from repositories import audit_repository, coupon_repository
from services.auth_service import get_admin_permissions
from utils.helpers import log_json_event

logger = logging.getLogger("aethertech.coupons")

MONEY_ZERO = Decimal("0.00")
MONEY_QUANTUM = Decimal("0.01")


def _as_utc(dt: datetime) -> datetime:
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def _quantize_money(amount: Decimal) -> Decimal:
    return amount.quantize(MONEY_QUANTUM, rounding=ROUND_HALF_UP)


def _snapshot_coupon(coupon: Coupon) -> dict[str, object]:
    return {
        "name": coupon.name,
        "code": coupon.code,
        "type": coupon.type,
        "value": str(coupon.value),
        "max_discount": str(coupon.max_discount) if coupon.max_discount is not None else None,
        "min_order": str(coupon.min_order),
        "usage_limit": coupon.usage_limit,
        "usage_count": coupon.usage_count,
        "expires_at": coupon.expires_at.isoformat() if coupon.expires_at is not None else None,
        "is_active": coupon.is_active,
    }


async def _ensure_coupon_manage(db: AsyncSession, actor: AdminUser) -> None:
    perms = await get_admin_permissions(db, actor.role)
    if COUPON_MANAGE not in perms:
        raise PermissionDeniedError(f"Missing required permission: {COUPON_MANAGE}")


async def evaluate_coupon_discount(
    db: AsyncSession,
    *,
    code: str,
    subtotal_after_offers: Decimal,
    for_update: bool = False,
) -> tuple[Coupon, Decimal]:
    """Validate a coupon and compute its BDT Decimal discount without committing.

    Shared helper safe to call from cart validation and inside checkout transactions.
    """
    normalized_code = code.strip().upper()
    if not normalized_code:
        raise ValidationDomainError(
            "Invalid coupon code.",
            field_errors={"coupon_code": "Enter a valid coupon code."},
        )

    coupon = await coupon_repository.get_coupon_by_code(
        db,
        normalized_code,
        for_update=for_update,
    )
    if coupon is None:
        raise ValidationDomainError(
            "Coupon code not found.",
            field_errors={"coupon_code": "This coupon code does not exist."},
        )
    if not coupon.is_active:
        raise ValidationDomainError(
            "Coupon is inactive.",
            field_errors={"coupon_code": "This coupon is no longer active."},
        )
    if coupon.expires_at is not None and _as_utc(coupon.expires_at) <= utc_now():
        raise ValidationDomainError(
            "Coupon has expired.",
            field_errors={"coupon_code": "This coupon has expired."},
        )
    if coupon.usage_limit is not None and coupon.usage_count >= coupon.usage_limit:
        raise ValidationDomainError(
            "Coupon usage limit reached.",
            field_errors={"coupon_code": "This coupon has reached its usage limit."},
        )
    if subtotal_after_offers < coupon.min_order:
        raise ValidationDomainError(
            "Minimum order amount not met for this coupon.",
            field_errors={
                "coupon_code": f"Minimum order amount is {coupon.min_order:.2f} BDT."
            },
        )

    if coupon.type == "fixed":
        discount = _quantize_money(min(coupon.value, subtotal_after_offers))
    else:
        raw = _quantize_money(subtotal_after_offers * coupon.value / Decimal("100"))
        if coupon.max_discount is not None:
            raw = min(raw, coupon.max_discount)
        discount = _quantize_money(min(raw, subtotal_after_offers))

    discount = max(MONEY_ZERO, discount)
    return coupon, discount


async def list_admin_coupons(
    db: AsyncSession,
    *,
    actor: AdminUser,
    page: int,
    page_size: int,
    search: str | None = None,
    is_active: bool | None = None,
) -> tuple[list[Coupon], int]:
    """Return paginated coupons for admin management."""
    await _ensure_coupon_manage(db, actor)
    return await coupon_repository.list_coupons(
        db,
        page=page,
        page_size=page_size,
        search=search,
        is_active=is_active,
    )


async def get_admin_coupon(
    db: AsyncSession,
    *,
    actor: AdminUser,
    coupon_id: int,
) -> Coupon:
    """Fetch a single coupon by ID for admin management."""
    await _ensure_coupon_manage(db, actor)
    coupon = await coupon_repository.get_coupon_by_id(db, coupon_id)
    if coupon is None:
        raise NotFoundError("Coupon not found.")
    return coupon


async def create_coupon(
    db: AsyncSession,
    *,
    actor: AdminUser,
    name: str,
    code: str,
    coupon_type: str,
    value: Decimal,
    max_discount: Decimal | None,
    min_order: Decimal,
    usage_limit: int | None,
    expires_at: datetime | None,
    is_active: bool,
    ip: str,
) -> Coupon:
    """Create a coupon, enforce code uniqueness, and write an audit log."""
    await _ensure_coupon_manage(db, actor)
    normalized_code = code.strip().upper()

    if await coupon_repository.get_coupon_by_code(db, normalized_code) is not None:
        raise ConflictError(
            "A coupon with this code already exists.",
            field_errors={"code": "Coupon code is already in use."},
        )

    try:
        coupon = await coupon_repository.create_coupon(
            db,
            name=name,
            code=normalized_code,
            coupon_type=coupon_type,
            value=_quantize_money(value),
            max_discount=_quantize_money(max_discount) if max_discount is not None else None,
            min_order=_quantize_money(min_order),
            usage_limit=usage_limit,
            expires_at=_as_utc(expires_at) if expires_at is not None else None,
            is_active=is_active,
        )
        await audit_repository.create_audit_log(
            db,
            actor_type="admin",
            actor_id=actor.id,
            action="coupon.created",
            entity=f"coupon:{coupon.id}",
            before=None,
            after=_snapshot_coupon(coupon),
            ip=ip,
        )
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise ConflictError("A coupon with this code already exists.") from exc
    except Exception:
        await db.rollback()
        raise

    log_json_event(
        logger,
        "coupon.created",
        actor_id=actor.id,
        coupon_id=coupon.id,
        code=coupon.code,
        ip=ip,
    )
    return coupon


async def update_coupon(
    db: AsyncSession,
    *,
    actor: AdminUser,
    coupon_id: int,
    fields_set: set[str],
    name: str | None,
    code: str | None,
    coupon_type: str | None,
    value: Decimal | None,
    max_discount: Decimal | None,
    min_order: Decimal | None,
    usage_limit: int | None,
    expires_at: datetime | None,
    is_active: bool | None,
    ip: str,
) -> Coupon:
    """Update a coupon, validate type/value bounds and uniqueness, and write an audit log."""
    await _ensure_coupon_manage(db, actor)
    coupon = await coupon_repository.get_coupon_by_id(db, coupon_id)
    if coupon is None:
        raise NotFoundError("Coupon not found.")

    before_state = _snapshot_coupon(coupon)

    if "name" in fields_set and name is not None:
        coupon.name = name

    if "code" in fields_set:
        if code is None:
            raise ValidationDomainError(
                "Coupon code cannot be null.",
                field_errors={"code": "Provide a valid coupon code."},
            )
        normalized_code = code.strip().upper()
        existing = await coupon_repository.get_coupon_by_code(db, normalized_code)
        if existing is not None and existing.id != coupon.id:
            raise ConflictError(
                "A coupon with this code already exists.",
                field_errors={"code": "Coupon code is already in use."},
            )
        coupon.code = normalized_code

    effective_type = (
        coupon_type if ("type" in fields_set and coupon_type is not None) else coupon.type
    )
    effective_value = (
        _quantize_money(value) if ("value" in fields_set and value is not None) else coupon.value
    )
    if effective_type == "percent" and effective_value > Decimal("100.00"):
        raise ValidationDomainError(
            "Percentage coupon value cannot exceed 100.",
            field_errors={"value": "Percentage value must be <= 100."},
        )

    if "type" in fields_set and coupon_type is not None:
        coupon.type = coupon_type
    if "value" in fields_set and value is not None:
        coupon.value = _quantize_money(value)
    if "max_discount" in fields_set:
        coupon.max_discount = _quantize_money(max_discount) if max_discount is not None else None
    if "min_order" in fields_set and min_order is not None:
        coupon.min_order = _quantize_money(min_order)
    if "usage_limit" in fields_set:
        coupon.usage_limit = usage_limit
    if "expires_at" in fields_set:
        coupon.expires_at = _as_utc(expires_at) if expires_at is not None else None
    if "is_active" in fields_set and is_active is not None:
        coupon.is_active = is_active

    after_state = _snapshot_coupon(coupon)

    try:
        await audit_repository.create_audit_log(
            db,
            actor_type="admin",
            actor_id=actor.id,
            action="coupon.updated",
            entity=f"coupon:{coupon.id}",
            before=before_state,
            after=after_state,
            ip=ip,
        )
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise ConflictError("A coupon with this code already exists.") from exc
    except Exception:
        await db.rollback()
        raise

    log_json_event(logger, "coupon.updated", actor_id=actor.id, coupon_id=coupon.id, ip=ip)
    return coupon


async def delete_coupon(
    db: AsyncSession,
    *,
    actor: AdminUser,
    coupon_id: int,
    ip: str,
) -> None:
    """Delete a coupon (blocked if referenced by redemptions) and write an audit log."""
    await _ensure_coupon_manage(db, actor)
    coupon = await coupon_repository.get_coupon_by_id(db, coupon_id)
    if coupon is None:
        raise NotFoundError("Coupon not found.")

    before_state = _snapshot_coupon(coupon)
    try:
        await coupon_repository.delete_coupon(db, coupon)
        await audit_repository.create_audit_log(
            db,
            actor_type="admin",
            actor_id=actor.id,
            action="coupon.deleted",
            entity=f"coupon:{coupon_id}",
            before=before_state,
            after=None,
            ip=ip,
        )
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise ConflictError("Coupon has redemptions and cannot be deleted.") from exc
    except Exception:
        await db.rollback()
        raise

    log_json_event(logger, "coupon.deleted", actor_id=actor.id, coupon_id=coupon_id, ip=ip)

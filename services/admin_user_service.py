"""Transactional service for Super Admin and Admin staff user management (T03)."""

import logging
from dataclasses import dataclass

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from core.constants import ROLE_ADMIN, ROLE_OPERATOR, ROLE_SUPER_ADMIN
from core.exceptions import (
    ConflictError,
    NotFoundError,
    PermissionDeniedError,
    ValidationDomainError,
)
from core.permissions import (
    USER_MANAGE_ADMINS,
    USER_MANAGE_OPERATORS,
    USER_RESET_OPERATOR_PASSWORD,
)
from core.security import hash_password_async
from models.admin import AdminUser
from models.base import utc_now
from repositories import admin_repository, audit_repository
from services.auth_service import get_admin_permissions
from utils.helpers import log_json_event

logger = logging.getLogger("aethertech.admin_users")


@dataclass(frozen=True)
class StaffUserRecord:
    """Admin user coupled with its resolved permissions."""

    admin: AdminUser
    permissions: list[str]


def _snapshot_staff(admin: AdminUser) -> dict[str, object]:
    return {
        "name": admin.name,
        "email": admin.email,
        "role": admin.role,
        "is_active": admin.is_active,
    }


async def _resolve_actor_permissions(db: AsyncSession, actor: AdminUser) -> frozenset[str]:
    return frozenset(await get_admin_permissions(db, actor.role))


def _ensure_can_manage_target_role(
    actor_perms: frozenset[str],
    *,
    target_role: str,
) -> None:
    if target_role == ROLE_OPERATOR:
        if USER_MANAGE_OPERATORS not in actor_perms and USER_MANAGE_ADMINS not in actor_perms:
            raise PermissionDeniedError(
                f"Missing required permission: {USER_MANAGE_OPERATORS}",
            )
        return

    if USER_MANAGE_ADMINS not in actor_perms:
        raise PermissionDeniedError(
            "Only Super Admin can manage Admin or Super Admin accounts.",
        )


async def list_staff_users(
    db: AsyncSession,
    *,
    actor: AdminUser,
    page: int,
    page_size: int,
    role: str | None = None,
    is_active: bool | None = None,
    search: str | None = None,
) -> tuple[list[StaffUserRecord], int]:
    """List staff users respecting role hierarchy."""
    actor_perms = await _resolve_actor_permissions(db, actor)
    if USER_MANAGE_OPERATORS not in actor_perms and USER_MANAGE_ADMINS not in actor_perms:
        raise PermissionDeniedError(f"Missing required permission: {USER_MANAGE_OPERATORS}")

    allowed_roles: tuple[str, ...] | None = None
    if USER_MANAGE_ADMINS not in actor_perms:
        if role is not None and role != ROLE_OPERATOR:
            raise PermissionDeniedError("Admin accounts can view Operators only.")
        allowed_roles = (ROLE_OPERATOR,)

    admins, total = await admin_repository.list_admin_users(
        db,
        page=page,
        page_size=page_size,
        role=role,
        is_active=is_active,
        search=search,
        allowed_roles=allowed_roles,
    )
    records = [
        StaffUserRecord(admin=item, permissions=await get_admin_permissions(db, item.role))
        for item in admins
    ]
    return records, total


async def get_staff_user(
    db: AsyncSession,
    *,
    actor: AdminUser,
    target_id: int,
) -> StaffUserRecord:
    """Fetch a single staff user after checking role permissions."""
    actor_perms = await _resolve_actor_permissions(db, actor)
    if USER_MANAGE_OPERATORS not in actor_perms and USER_MANAGE_ADMINS not in actor_perms:
        raise PermissionDeniedError(f"Missing required permission: {USER_MANAGE_OPERATORS}")

    target = await admin_repository.get_admin_by_id(db, target_id)
    if target is None:
        raise NotFoundError("Staff user not found.")

    _ensure_can_manage_target_role(actor_perms, target_role=target.role)
    perms = await get_admin_permissions(db, target.role)
    return StaffUserRecord(admin=target, permissions=perms)


async def create_staff_user(
    db: AsyncSession,
    *,
    actor: AdminUser,
    name: str,
    email: str,
    password: str,
    role: str,
    ip: str,
) -> StaffUserRecord:
    """Create an Admin or Operator account according to the RBAC matrix."""
    if role not in {ROLE_ADMIN, ROLE_OPERATOR}:
        raise ValidationDomainError(
            "Invalid staff role.",
            field_errors={"role": "Role must be 'admin' or 'operator'."},
        )

    actor_perms = await _resolve_actor_permissions(db, actor)
    _ensure_can_manage_target_role(actor_perms, target_role=role)

    normalized_email = email.strip().lower()
    if await admin_repository.get_admin_by_email(db, normalized_email) is not None:
        raise ConflictError(
            "A staff account with this email already exists.",
            field_errors={"email": "Email is already registered."},
        )

    try:
        created = await admin_repository.create_admin_user(
            db,
            name=name,
            email=normalized_email,
            password_hash=await hash_password_async(password),
            role=role,
        )
        await audit_repository.create_audit_log(
            db,
            actor_type="admin",
            actor_id=actor.id,
            action="admin_user.created",
            entity=f"admin_user:{created.id}",
            before=None,
            after=_snapshot_staff(created),
            ip=ip,
        )
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise ConflictError("A staff account with this email already exists.") from exc
    except Exception:
        await db.rollback()
        raise

    perms = await get_admin_permissions(db, created.role)
    log_json_event(
        logger,
        "admin_user.created",
        actor_id=actor.id,
        target_id=created.id,
        role=created.role,
        ip=ip,
    )
    return StaffUserRecord(admin=created, permissions=perms)


async def update_staff_user(
    db: AsyncSession,
    *,
    actor: AdminUser,
    target_id: int,
    name: str | None,
    role: str | None,
    is_active: bool | None,
    ip: str,
) -> StaffUserRecord:
    """Update a staff user's name, role, or active flag with last-Super-Admin guard."""
    actor_perms = await _resolve_actor_permissions(db, actor)
    target = await admin_repository.get_admin_by_id(db, target_id)
    if target is None:
        raise NotFoundError("Staff user not found.")

    _ensure_can_manage_target_role(actor_perms, target_role=target.role)
    if role is not None:
        if role not in {ROLE_ADMIN, ROLE_OPERATOR}:
            raise ValidationDomainError(
                "Invalid staff role.",
                field_errors={"role": "Role must be 'admin' or 'operator'."},
            )
        _ensure_can_manage_target_role(actor_perms, target_role=role)

    if is_active is False and actor.id == target.id:
        raise ConflictError("You cannot disable your own account.")

    if target.role == ROLE_SUPER_ADMIN:
        if role is not None and role != ROLE_SUPER_ADMIN:
            total_super = await admin_repository.count_super_admins(
                db, super_admin_role=ROLE_SUPER_ADMIN
            )
            if total_super <= 1:
                raise ConflictError("The last Super Admin cannot be demoted.")
            active_super = await admin_repository.count_super_admins(
                db, super_admin_role=ROLE_SUPER_ADMIN, active_only=True
            )
            if target.is_active and active_super <= 1:
                raise ConflictError("The last active Super Admin cannot be demoted.")
        if is_active is False and target.is_active:
            active_super = await admin_repository.count_super_admins(
                db, super_admin_role=ROLE_SUPER_ADMIN, active_only=True
            )
            if active_super <= 1:
                raise ConflictError("The last Super Admin cannot be disabled.")

    before_state = _snapshot_staff(target)
    role_changed = role is not None and role != target.role
    disabled_now = is_active is False and target.is_active

    if name is not None:
        target.name = name
    if role is not None:
        target.role = role
    if is_active is not None:
        target.is_active = is_active

    after_state = _snapshot_staff(target)
    action = "admin_user.role_changed" if role_changed else "admin_user.updated"

    try:
        if role_changed or disabled_now:
            await admin_repository.revoke_all_admin_sessions(
                db, admin_id=target.id, revoked_at=utc_now()
            )
        await audit_repository.create_audit_log(
            db,
            actor_type="admin",
            actor_id=actor.id,
            action=action,
            entity=f"admin_user:{target.id}",
            before=before_state,
            after=after_state,
            ip=ip,
        )
        await db.commit()
    except Exception:
        await db.rollback()
        raise

    perms = await get_admin_permissions(db, target.role)
    log_json_event(
        logger,
        action,
        actor_id=actor.id,
        target_id=target.id,
        ip=ip,
    )
    return StaffUserRecord(admin=target, permissions=perms)


async def delete_staff_user(
    db: AsyncSession,
    *,
    actor: AdminUser,
    target_id: int,
    ip: str,
) -> None:
    """Delete a staff account while protecting self and the last Super Admin."""
    actor_perms = await _resolve_actor_permissions(db, actor)
    target = await admin_repository.get_admin_by_id(db, target_id)
    if target is None:
        raise NotFoundError("Staff user not found.")

    _ensure_can_manage_target_role(actor_perms, target_role=target.role)

    if actor.id == target.id:
        raise ConflictError("You cannot delete your own account.")

    if target.role == ROLE_SUPER_ADMIN:
        total_super = await admin_repository.count_super_admins(
            db, super_admin_role=ROLE_SUPER_ADMIN
        )
        if total_super <= 1:
            raise ConflictError("The last Super Admin cannot be deleted.")

    before_state = _snapshot_staff(target)
    try:
        await admin_repository.delete_admin_user(db, target)
        await audit_repository.create_audit_log(
            db,
            actor_type="admin",
            actor_id=actor.id,
            action="admin_user.deleted",
            entity=f"admin_user:{target_id}",
            before=before_state,
            after=None,
            ip=ip,
        )
        await db.commit()
    except Exception:
        await db.rollback()
        raise

    log_json_event(logger, "admin_user.deleted", actor_id=actor.id, target_id=target_id, ip=ip)


async def reset_operator_password(
    db: AsyncSession,
    *,
    actor: AdminUser,
    target_id: int,
    new_password: str,
    ip: str,
) -> None:
    """Reset an Operator's password (Super Admin only), revoke sessions, and audit."""
    actor_perms = await _resolve_actor_permissions(db, actor)
    if USER_RESET_OPERATOR_PASSWORD not in actor_perms:
        raise PermissionDeniedError(
            f"Missing required permission: {USER_RESET_OPERATOR_PASSWORD}",
        )

    target = await admin_repository.get_admin_by_id(db, target_id)
    if target is None:
        raise NotFoundError("Staff user not found.")

    if target.role != ROLE_OPERATOR:
        raise ValidationDomainError(
            "Only Operator passwords can be reset by Super Admin.",
            field_errors={"user_id": "Target user is not an Operator."},
        )

    now = utc_now()
    try:
        target.password_hash = await hash_password_async(new_password)
        target.failed_attempts = 0
        target.locked_until = None
        await admin_repository.revoke_all_admin_sessions(
            db, admin_id=target.id, revoked_at=now
        )
        await audit_repository.create_audit_log(
            db,
            actor_type="admin",
            actor_id=actor.id,
            action="admin_user.operator_password_reset",
            entity=f"admin_user:{target.id}",
            before={"password_reset": False},
            after={"password_reset": True},
            ip=ip,
        )
        await db.commit()
    except Exception:
        await db.rollback()
        raise

    log_json_event(
        logger,
        "admin_user.operator_password_reset",
        actor_id=actor.id,
        target_id=target.id,
        ip=ip,
    )

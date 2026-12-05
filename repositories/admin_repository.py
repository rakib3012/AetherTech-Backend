"""Async repository for admin users, RBAC roles/permissions, and admin sessions."""

from collections.abc import Sequence
from datetime import datetime

from sqlalchemy import func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from models.admin import AdminUser
from models.admin_session import AdminSession
from models.permission import Permission
from models.role_permission import RolePermission
from models.roles import Role


async def get_admin_by_id(db: AsyncSession, admin_id: int) -> AdminUser | None:
    """Fetch an admin user by primary key."""
    return await db.scalar(select(AdminUser).where(AdminUser.id == admin_id))


async def get_admin_by_email(db: AsyncSession, email: str) -> AdminUser | None:
    """Fetch an admin user by lowercase email."""
    return await db.scalar(select(AdminUser).where(AdminUser.email == email))


async def get_first_super_admin(db: AsyncSession, super_admin_role: str) -> AdminUser | None:
    """Return an existing Super Admin account if one is present."""
    return await db.scalar(select(AdminUser).where(AdminUser.role == super_admin_role).limit(1))


async def count_super_admins(
    db: AsyncSession,
    *,
    super_admin_role: str,
    active_only: bool = False,
) -> int:
    """Count Super Admin accounts (optionally active-only)."""
    stmt = select(func.count(AdminUser.id)).where(AdminUser.role == super_admin_role)
    if active_only:
        stmt = stmt.where(AdminUser.is_active.is_(True))
    return (await db.scalar(stmt)) or 0


async def list_admin_users(
    db: AsyncSession,
    *,
    page: int,
    page_size: int,
    role: str | None = None,
    is_active: bool | None = None,
    search: str | None = None,
    allowed_roles: Sequence[str] | None = None,
) -> tuple[list[AdminUser], int]:
    """Return paginated, filtered staff accounts and total count."""
    stmt = select(AdminUser)
    count_stmt = select(func.count(AdminUser.id))

    if allowed_roles is not None:
        stmt = stmt.where(AdminUser.role.in_(allowed_roles))
        count_stmt = count_stmt.where(AdminUser.role.in_(allowed_roles))
    if role is not None:
        stmt = stmt.where(AdminUser.role == role)
        count_stmt = count_stmt.where(AdminUser.role == role)
    if is_active is not None:
        stmt = stmt.where(AdminUser.is_active.is_(is_active))
        count_stmt = count_stmt.where(AdminUser.is_active.is_(is_active))
    if search:
        pattern = f"%{search.strip()}%"
        search_filter = or_(
            AdminUser.name.ilike(pattern),
            AdminUser.email.ilike(pattern),
        )
        stmt = stmt.where(search_filter)
        count_stmt = count_stmt.where(search_filter)

    total = (await db.scalar(count_stmt)) or 0
    scalars = await db.scalars(
        stmt.order_by(AdminUser.created_at.desc(), AdminUser.id.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
    )
    return list(scalars.all()), total


async def create_admin_user(
    db: AsyncSession,
    *,
    name: str,
    email: str,
    password_hash: str,
    role: str,
) -> AdminUser:
    """Create and flush a new admin user."""
    admin = AdminUser(
        name=name,
        email=email,
        password_hash=password_hash,
        role=role,
    )
    db.add(admin)
    await db.flush()
    return admin


async def delete_admin_user(db: AsyncSession, admin: AdminUser) -> None:
    """Delete an admin user and flush."""
    await db.delete(admin)
    await db.flush()


async def create_admin_session(
    db: AsyncSession,
    *,
    admin_id: int,
    jti: str,
    last_active_at: datetime,
    expires_at: datetime,
) -> AdminSession:
    """Create and flush an admin session record."""
    session = AdminSession(
        admin_id=admin_id,
        jti=jti,
        last_active_at=last_active_at,
        expires_at=expires_at,
    )
    db.add(session)
    await db.flush()
    return session


async def get_admin_session_by_jti(db: AsyncSession, jti: str) -> AdminSession | None:
    """Fetch an admin session by JWT ID."""
    return await db.scalar(select(AdminSession).where(AdminSession.jti == jti))


async def touch_admin_session(db: AsyncSession, *, jti: str, active_at: datetime) -> None:
    """Update last_active_at on an active admin session."""
    await db.execute(
        update(AdminSession)
        .where(AdminSession.jti == jti, AdminSession.revoked_at.is_(None))
        .values(last_active_at=active_at)
    )


async def revoke_admin_session(db: AsyncSession, *, jti: str, revoked_at: datetime) -> None:
    """Revoke a single admin session."""
    await db.execute(
        update(AdminSession)
        .where(AdminSession.jti == jti, AdminSession.revoked_at.is_(None))
        .values(revoked_at=revoked_at)
    )


async def revoke_all_admin_sessions(
    db: AsyncSession,
    *,
    admin_id: int,
    revoked_at: datetime,
) -> None:
    """Revoke all active sessions belonging to an admin user."""
    await db.execute(
        update(AdminSession)
        .where(AdminSession.admin_id == admin_id, AdminSession.revoked_at.is_(None))
        .values(revoked_at=revoked_at)
    )


async def get_permissions_for_role(db: AsyncSession, role_name: str) -> list[str]:
    """Return sorted permission keys assigned to role_name in DB."""
    stmt = (
        select(Permission.key)
        .join(RolePermission, RolePermission.permission_id == Permission.id)
        .join(Role, Role.id == RolePermission.role_id)
        .where(Role.name == role_name)
        .order_by(Permission.key)
    )
    result = await db.scalars(stmt)
    return list(result.all())


async def ensure_role(db: AsyncSession, *, name: str, description: str = "") -> Role:
    """Get or create a Role row."""
    role = await db.scalar(select(Role).where(Role.name == name))
    if role is None:
        role = Role(name=name, description=description)
        db.add(role)
        await db.flush()
    return role


async def ensure_permission(db: AsyncSession, *, key: str, description: str = "") -> Permission:
    """Get or create a Permission row."""
    permission = await db.scalar(select(Permission).where(Permission.key == key))
    if permission is None:
        permission = Permission(key=key, description=description)
        db.add(permission)
        await db.flush()
    return permission


async def ensure_role_permission(db: AsyncSession, *, role_id: int, permission_id: int) -> None:
    """Ensure a RolePermission link exists."""
    existing = await db.scalar(
        select(RolePermission).where(
            RolePermission.role_id == role_id,
            RolePermission.permission_id == permission_id,
        )
    )
    if existing is None:
        db.add(RolePermission(role_id=role_id, permission_id=permission_id))
        await db.flush()

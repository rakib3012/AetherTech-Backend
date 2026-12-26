"""Transactional async authentication, session, RBAC seed, and audit services."""

import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from core.config import Settings
from core.constants import (
    DEFAULT_SOFT_LOCK_LOW_STOCK_THRESHOLD,
    DEFAULT_SOFT_LOCK_RESERVE_WINDOW_MINUTES,
    ROLE_SUPER_ADMIN,
    SETTING_SOFT_LOCK_LOW_STOCK_THRESHOLD,
    SETTING_SOFT_LOCK_RESERVE_WINDOW_MINUTES,
)
from core.exceptions import (
    AccountLockedError,
    AuthenticationError,
    ConflictError,
    PermissionDeniedError,
    ValidationDomainError,
)
from core.permissions import (
    ACCOUNT_CHANGE_OWN_PASSWORD,
    ALL_PERMISSIONS,
    AUDIT_VIEW,
    ROLE_PERMISSIONS,
)
from core.security import (
    create_admin_token,
    create_customer_token,
    decode_admin_token,
    decode_customer_token,
    hash_password_async,
    mask_phone,
    verify_password_async,
)
from models.admin import AdminUser
from models.audit_log import AuditLog
from models.base import utc_now
from models.user import User
from repositories import (
    admin_repository,
    audit_repository,
    setting_repository,
    user_repository,
)
from utils.helpers import log_json_event
from utils.phone import looks_like_phone, normalize_bd_phone

logger = logging.getLogger("aethertech.auth")


@dataclass(frozen=True)
class CustomerAuthResult:
    """Result returned by customer register/login service operations."""

    user: User
    token: str
    expires_at: datetime


@dataclass(frozen=True)
class AdminAuthResult:
    """Result returned by admin login service operations."""

    admin: AdminUser
    permissions: list[str]
    token: str
    expires_at: datetime


@dataclass(frozen=True)
class CustomerSessionContext:
    """Validated customer principal and session JTI."""

    user: User
    jti: str


@dataclass(frozen=True)
class AdminSessionContext:
    """Validated admin principal, session JTI, and permissions."""

    admin: AdminUser
    jti: str
    permissions: frozenset[str]


def _ensure_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


async def register_customer(
    db: AsyncSession,
    *,
    name: str,
    phone: str,
    email: str | None,
    password: str,
    settings: Settings,
    ip: str,
) -> CustomerAuthResult:
    """Register a customer account and issue an authenticated session."""
    normalized_phone = normalize_bd_phone(phone)

    if await user_repository.get_user_by_phone(db, normalized_phone) is not None:
        raise ConflictError(
            "An account with this phone number already exists.",
            field_errors={"phone": "Phone number is already registered."},
        )

    if email is not None and await user_repository.get_user_by_email(db, email) is not None:
        raise ConflictError(
            "An account with this email already exists.",
            field_errors={"email": "Email is already registered."},
        )

    try:
        user = await user_repository.create_user(
            db,
            name=name,
            phone=normalized_phone,
            email=email,
            password_hash=await hash_password_async(password),
        )
        token, jti, expires_at = create_customer_token(
            user_id=user.id,
            secret=settings.JWT_CUSTOMER_SECRET,
            ttl_minutes=settings.CUSTOMER_SESSION_TTL_MINUTES,
        )
        await user_repository.create_customer_session(
            db,
            user_id=user.id,
            jti=jti,
            expires_at=expires_at,
        )
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise ConflictError("An account with this phone number or email already exists.") from exc
    except Exception:
        await db.rollback()
        raise

    log_json_event(
        logger,
        "customer.registered",
        user_id=user.id,
        phone=mask_phone(normalized_phone),
        ip=ip,
    )
    return CustomerAuthResult(user=user, token=token, expires_at=expires_at)


async def login_customer(
    db: AsyncSession,
    *,
    identifier: str,
    password: str,
    settings: Settings,
    ip: str,
) -> CustomerAuthResult:
    """Authenticate a customer by phone or email and issue a new session."""
    user: User | None = None
    if looks_like_phone(identifier):
        try:
            normalized_phone = normalize_bd_phone(identifier)
        except ValidationDomainError as exc:
            raise AuthenticationError("Invalid phone/email or password.") from exc
        user = await user_repository.get_user_by_phone(db, normalized_phone)
    else:
        user = await user_repository.get_user_by_email(db, identifier.strip().lower())

    if (
        user is None
        or not user.is_active
        or not await verify_password_async(password, user.password_hash)
    ):
        log_json_event(logger, "customer.login_failed", ip=ip)
        raise AuthenticationError("Invalid phone/email or password.")

    try:
        token, jti, expires_at = create_customer_token(
            user_id=user.id,
            secret=settings.JWT_CUSTOMER_SECRET,
            ttl_minutes=settings.CUSTOMER_SESSION_TTL_MINUTES,
        )
        await user_repository.create_customer_session(
            db,
            user_id=user.id,
            jti=jti,
            expires_at=expires_at,
        )
        await db.commit()
    except Exception:
        await db.rollback()
        raise

    log_json_event(
        logger,
        "customer.logged_in",
        user_id=user.id,
        phone=mask_phone(user.phone),
        ip=ip,
    )
    return CustomerAuthResult(user=user, token=token, expires_at=expires_at)


async def authenticate_customer_session(
    db: AsyncSession,
    *,
    token: str,
    settings: Settings,
) -> CustomerSessionContext:
    """Validate a customer JWT and verify its session and account are active."""
    payload = decode_customer_token(token=token, secret=settings.JWT_CUSTOMER_SECRET)
    session = await user_repository.get_customer_session_by_jti(db, payload.jti)
    now = utc_now()
    if (
        session is None
        or session.user_id != payload.subject_id
        or session.revoked_at is not None
        or _ensure_utc(session.expires_at) <= now
    ):
        raise AuthenticationError("Session expired or revoked.")

    user = await user_repository.get_user_by_id(db, payload.subject_id)
    if user is None or not user.is_active:
        raise AuthenticationError("Account is inactive or unavailable.")

    return CustomerSessionContext(user=user, jti=payload.jti)


async def logout_customer(db: AsyncSession, *, jti: str, user_id: int, ip: str) -> None:
    """Revoke the active customer session."""
    try:
        await user_repository.revoke_customer_session(db, jti=jti, revoked_at=utc_now())
        await db.commit()
    except Exception:
        await db.rollback()
        raise
    log_json_event(logger, "customer.logged_out", user_id=user_id, ip=ip)


async def update_customer_profile(
    db: AsyncSession,
    *,
    user_id: int,
    name: str,
    email: str | None,
    ip: str,
) -> User:
    """Update a logged-in customer's name and optional email (phone is immutable)."""
    user = await user_repository.get_user_by_id(db, user_id)
    if user is None or not user.is_active:
        raise AuthenticationError("Account is inactive or unavailable.")

    if email is not None and email != user.email:
        existing = await user_repository.get_user_by_email(db, email)
        if existing is not None and existing.id != user.id:
            raise ConflictError(
                "An account with this email already exists.",
                field_errors={"email": "Email is already registered."},
            )

    try:
        await user_repository.update_user_profile(db, user=user, name=name, email=email)
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise ConflictError(
            "An account with this email already exists.",
            field_errors={"email": "Email is already registered."},
        ) from exc
    except Exception:
        await db.rollback()
        raise

    log_json_event(
        logger,
        "customer.profile_updated",
        user_id=user.id,
        phone=mask_phone(user.phone),
        ip=ip,
    )
    return user


async def get_admin_permissions(db: AsyncSession, role: str) -> list[str]:
    """Resolve DB permissions for an admin role, falling back to static policy map."""
    db_perms = await admin_repository.get_permissions_for_role(db, role)
    if db_perms:
        return db_perms
    return sorted(ROLE_PERMISSIONS.get(role, frozenset()))


async def login_admin(
    db: AsyncSession,
    *,
    email: str,
    password: str,
    settings: Settings,
    ip: str,
) -> AdminAuthResult:
    """Authenticate an admin user with 5-attempt lockout and session tracking."""
    normalized_email = email.strip().lower()
    admin = await admin_repository.get_admin_by_email(db, normalized_email)
    now = utc_now()

    if admin is None or not admin.is_active:
        log_json_event(logger, "admin.login_failed", ip=ip)
        raise AuthenticationError("Invalid email or password.")

    if admin.locked_until is not None:
        if _ensure_utc(admin.locked_until) > now:
            log_json_event(logger, "admin.login_blocked_locked", admin_id=admin.id, ip=ip)
            raise AccountLockedError(
                "Account is temporarily locked due to repeated failed login attempts."
            )
        admin.failed_attempts = 0
        admin.locked_until = None

    if not await verify_password_async(password, admin.password_hash):
        try:
            admin.failed_attempts += 1
            locked_now = False
            if admin.failed_attempts >= settings.ADMIN_MAX_FAILED_ATTEMPTS:
                admin.locked_until = now + timedelta(minutes=settings.ADMIN_LOCKOUT_MINUTES)
                locked_now = True
            await db.commit()
        except Exception:
            await db.rollback()
            raise

        log_json_event(
            logger,
            "admin.login_failed",
            admin_id=admin.id,
            failed_attempts=admin.failed_attempts,
            locked=locked_now,
            ip=ip,
        )
        if locked_now:
            raise AccountLockedError(
                "Account locked after too many failed login attempts. Try again later."
            )
        raise AuthenticationError("Invalid email or password.")

    try:
        admin.failed_attempts = 0
        admin.locked_until = None
        token, jti, expires_at = create_admin_token(
            admin_id=admin.id,
            role=admin.role,
            secret=settings.JWT_ADMIN_SECRET,
            ttl_minutes=settings.ADMIN_SESSION_TTL_MINUTES,
        )
        await admin_repository.create_admin_session(
            db,
            admin_id=admin.id,
            jti=jti,
            last_active_at=now,
            expires_at=expires_at,
        )
        await db.commit()
    except Exception:
        await db.rollback()
        raise

    permissions = await get_admin_permissions(db, admin.role)
    log_json_event(logger, "admin.logged_in", admin_id=admin.id, role=admin.role, ip=ip)
    return AdminAuthResult(admin=admin, permissions=permissions, token=token, expires_at=expires_at)


async def authenticate_admin_session(
    db: AsyncSession,
    *,
    token: str,
    settings: Settings,
) -> AdminSessionContext:
    """Validate admin JWT, check idle timeout, refresh activity, and load permissions."""
    payload = decode_admin_token(token=token, secret=settings.JWT_ADMIN_SECRET)
    session = await admin_repository.get_admin_session_by_jti(db, payload.jti)
    now = utc_now()
    if (
        session is None
        or session.admin_id != payload.subject_id
        or session.revoked_at is not None
        or _ensure_utc(session.expires_at) <= now
    ):
        raise AuthenticationError("Admin session expired or revoked.")

    idle_deadline = _ensure_utc(session.last_active_at) + timedelta(
        minutes=settings.ADMIN_IDLE_TIMEOUT_MINUTES
    )
    if idle_deadline <= now:
        try:
            await admin_repository.revoke_admin_session(db, jti=payload.jti, revoked_at=now)
            await db.commit()
        except Exception:
            await db.rollback()
            raise
        raise AuthenticationError("Admin session timed out due to inactivity.")

    admin = await admin_repository.get_admin_by_id(db, payload.subject_id)
    if admin is None or not admin.is_active:
        raise AuthenticationError("Admin account is inactive or unavailable.")

    try:
        await admin_repository.touch_admin_session(db, jti=payload.jti, active_at=now)
        await db.commit()
    except Exception:
        await db.rollback()
        raise

    permissions = frozenset(await get_admin_permissions(db, admin.role))
    return AdminSessionContext(admin=admin, jti=payload.jti, permissions=permissions)


async def logout_admin(db: AsyncSession, *, jti: str, admin_id: int, ip: str) -> None:
    """Revoke the current admin session."""
    try:
        await admin_repository.revoke_admin_session(db, jti=jti, revoked_at=utc_now())
        await db.commit()
    except Exception:
        await db.rollback()
        raise
    log_json_event(logger, "admin.logged_out", admin_id=admin_id, ip=ip)


async def logout_all_admin(db: AsyncSession, *, admin_id: int, ip: str) -> None:
    """Revoke all active sessions for the given admin."""
    try:
        await admin_repository.revoke_all_admin_sessions(
            db, admin_id=admin_id, revoked_at=utc_now()
        )
        await db.commit()
    except Exception:
        await db.rollback()
        raise
    log_json_event(logger, "admin.logged_out_all", admin_id=admin_id, ip=ip)


async def change_admin_password(
    db: AsyncSession,
    *,
    admin: AdminUser,
    current_password: str,
    new_password: str,
    ip: str,
) -> None:
    """Change own admin password, revoke active sessions, and write an audit log."""
    permissions = await get_admin_permissions(db, admin.role)
    if ACCOUNT_CHANGE_OWN_PASSWORD not in permissions:
        raise PermissionDeniedError("You do not have permission to change your password.")

    if not await verify_password_async(current_password, admin.password_hash):
        raise AuthenticationError("Current password is incorrect.")

    if current_password == new_password:
        raise ValidationDomainError(
            "New password must differ from your current password.",
            field_errors={"new_password": "Choose a password different from the current one."},
        )

    now = utc_now()
    try:
        admin.password_hash = await hash_password_async(new_password)
        await admin_repository.revoke_all_admin_sessions(db, admin_id=admin.id, revoked_at=now)
        await audit_repository.create_audit_log(
            db,
            actor_type="admin",
            actor_id=admin.id,
            action="admin.password_changed",
            entity=f"admin_user:{admin.id}",
            before={"password_changed": False},
            after={"password_changed": True},
            ip=ip,
        )
        await db.commit()
    except Exception:
        await db.rollback()
        raise

    log_json_event(logger, "admin.password_changed", admin_id=admin.id, ip=ip)


async def list_audit_logs(
    db: AsyncSession,
    *,
    actor_role: str,
    page: int,
    page_size: int,
    action: str | None = None,
    entity: str | None = None,
) -> tuple[list[AuditLog], int]:
    """Return paginated audit log entries after service-layer permission check."""
    if AUDIT_VIEW not in await get_admin_permissions(db, actor_role):
        raise PermissionDeniedError(f"Missing required permission: {AUDIT_VIEW}")
    return await audit_repository.list_audit_logs(
        db,
        page=page,
        page_size=page_size,
        action=action,
        entity=entity,
    )


async def seed_rbac_and_super_admin(db: AsyncSession, settings: Settings) -> None:
    """Idempotently seed PRD Section 7 roles/permissions and initial Super Admin."""
    try:
        perm_by_key = {
            key: await admin_repository.ensure_permission(db, key=key) for key in ALL_PERMISSIONS
        }
        for role_name, perm_keys in ROLE_PERMISSIONS.items():
            role = await admin_repository.ensure_role(db, name=role_name)
            for key in perm_keys:
                await admin_repository.ensure_role_permission(
                    db,
                    role_id=role.id,
                    permission_id=perm_by_key[key].id,
                )

        if (
            settings.FIRST_SUPER_ADMIN_EMAIL
            and settings.FIRST_SUPER_ADMIN_PASSWORD
            and await admin_repository.get_first_super_admin(db, ROLE_SUPER_ADMIN) is None
        ):
            await admin_repository.create_admin_user(
                db,
                name=settings.FIRST_SUPER_ADMIN_NAME or "Super Admin",
                email=settings.FIRST_SUPER_ADMIN_EMAIL.strip().lower(),
                password_hash=await hash_password_async(settings.FIRST_SUPER_ADMIN_PASSWORD),
                role=ROLE_SUPER_ADMIN,
            )
        await setting_repository.ensure_default_settings(
            db,
            {
                SETTING_SOFT_LOCK_RESERVE_WINDOW_MINUTES: DEFAULT_SOFT_LOCK_RESERVE_WINDOW_MINUTES,
                SETTING_SOFT_LOCK_LOW_STOCK_THRESHOLD: DEFAULT_SOFT_LOCK_LOW_STOCK_THRESHOLD,
            },
        )
        await db.commit()
    except Exception:
        await db.rollback()
        raise

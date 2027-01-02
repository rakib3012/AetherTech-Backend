"""Cached, audited shop settings service and public storefront subset (T14)."""

from __future__ import annotations

import logging
import threading
import time
from decimal import Decimal, InvalidOperation

from sqlalchemy.ext.asyncio import AsyncSession

from core.config import get_settings
from core.constants import (
    DEFAULT_ANNOUNCEMENT_BAR_ENABLED,
    DEFAULT_ANNOUNCEMENT_BAR_TEXT,
    DEFAULT_AUTO_CONFIRM_LOW_RISK,
    DEFAULT_BACKUP_DAILY_RETENTION,
    DEFAULT_BACKUP_WEEKLY_RETENTION,
    DEFAULT_CONTACT_EMAIL,
    DEFAULT_CONTACT_PHONE,
    DEFAULT_CONTACT_WHATSAPP,
    DEFAULT_DUPLICATE_ORDER_WINDOW_HOURS,
    DEFAULT_FREE_DELIVERY_THRESHOLD,
    DEFAULT_GA4_MEASUREMENT_ID,
    DEFAULT_GOOGLE_SITE_VERIFICATION,
    DEFAULT_INCOMPLETE_ORDER_RETENTION_DAYS,
    DEFAULT_INCOMPLETE_ORDER_THROTTLE_SECONDS,
    DEFAULT_META_CAPI_ENABLED,
    DEFAULT_META_PIXEL_ID,
    DEFAULT_META_TEST_EVENT_CODE,
    DEFAULT_SOFT_LOCK_LOW_STOCK_THRESHOLD,
    DEFAULT_SOFT_LOCK_RESERVE_WINDOW_MINUTES,
    DEFAULT_WHATSAPP_ORDER_TEMPLATE,
    DEFAULT_WHATSAPP_SUPPORT_TEMPLATE,
    SETTING_ANNOUNCEMENT_BAR_ENABLED,
    SETTING_ANNOUNCEMENT_BAR_TEXT,
    SETTING_AUTO_CONFIRM_LOW_RISK,
    SETTING_BACKUP_DAILY_RETENTION,
    SETTING_BACKUP_WEEKLY_RETENTION,
    SETTING_CONTACT_EMAIL,
    SETTING_CONTACT_PHONE,
    SETTING_CONTACT_WHATSAPP,
    SETTING_DELIVERY_RATE_DHAKA,
    SETTING_DELIVERY_RATE_OUTSIDE_DHAKA,
    SETTING_DUPLICATE_ORDER_WINDOW_HOURS,
    SETTING_FREE_DELIVERY_THRESHOLD,
    SETTING_GA4_MEASUREMENT_ID,
    SETTING_GOOGLE_SITE_VERIFICATION,
    SETTING_INCOMPLETE_ORDER_RETENTION_DAYS,
    SETTING_INCOMPLETE_ORDER_THROTTLE_SECONDS,
    SETTING_META_CAPI_ENABLED,
    SETTING_META_PIXEL_ID,
    SETTING_META_TEST_EVENT_CODE,
    SETTING_SOFT_LOCK_LOW_STOCK_THRESHOLD,
    SETTING_SOFT_LOCK_RESERVE_WINDOW_MINUTES,
    SETTING_WHATSAPP_ORDER_TEMPLATE,
    SETTING_WHATSAPP_SUPPORT_TEMPLATE,
)
from core.exceptions import PermissionDeniedError, ValidationDomainError
from core.permissions import SETTINGS_MANAGE
from models.admin import AdminUser
from repositories import audit_repository, setting_repository
from schemas.settings import (
    AdminSettingsResponse,
    AdminSettingsUpdateRequest,
    PublicSettingsResponse,
)
from services.auth_service import get_admin_permissions
from utils.helpers import log_json_event

logger = logging.getLogger("aethertech.settings")

_MONEY_QUANTUM = Decimal("0.01")
_CACHE_TTL_SECONDS = 60.0

_ALL_SETTING_KEYS: tuple[str, ...] = (
    SETTING_ANNOUNCEMENT_BAR_ENABLED,
    SETTING_ANNOUNCEMENT_BAR_TEXT,
    SETTING_CONTACT_PHONE,
    SETTING_CONTACT_WHATSAPP,
    SETTING_CONTACT_EMAIL,
    SETTING_WHATSAPP_ORDER_TEMPLATE,
    SETTING_WHATSAPP_SUPPORT_TEMPLATE,
    SETTING_DELIVERY_RATE_DHAKA,
    SETTING_DELIVERY_RATE_OUTSIDE_DHAKA,
    SETTING_FREE_DELIVERY_THRESHOLD,
    SETTING_SOFT_LOCK_RESERVE_WINDOW_MINUTES,
    SETTING_SOFT_LOCK_LOW_STOCK_THRESHOLD,
    SETTING_DUPLICATE_ORDER_WINDOW_HOURS,
    SETTING_AUTO_CONFIRM_LOW_RISK,
    SETTING_INCOMPLETE_ORDER_THROTTLE_SECONDS,
    SETTING_INCOMPLETE_ORDER_RETENTION_DAYS,
    SETTING_META_PIXEL_ID,
    SETTING_META_CAPI_ENABLED,
    SETTING_META_TEST_EVENT_CODE,
    SETTING_GA4_MEASUREMENT_ID,
    SETTING_GOOGLE_SITE_VERIFICATION,
    SETTING_BACKUP_DAILY_RETENTION,
    SETTING_BACKUP_WEEKLY_RETENTION,
)

_FIELD_TO_SETTING_KEY: dict[str, str] = {
    "announcement_bar_enabled": SETTING_ANNOUNCEMENT_BAR_ENABLED,
    "announcement_bar_text": SETTING_ANNOUNCEMENT_BAR_TEXT,
    "contact_phone": SETTING_CONTACT_PHONE,
    "contact_whatsapp": SETTING_CONTACT_WHATSAPP,
    "contact_email": SETTING_CONTACT_EMAIL,
    "whatsapp_order_template": SETTING_WHATSAPP_ORDER_TEMPLATE,
    "whatsapp_support_template": SETTING_WHATSAPP_SUPPORT_TEMPLATE,
    "delivery_rate_dhaka": SETTING_DELIVERY_RATE_DHAKA,
    "delivery_rate_outside_dhaka": SETTING_DELIVERY_RATE_OUTSIDE_DHAKA,
    "free_delivery_threshold": SETTING_FREE_DELIVERY_THRESHOLD,
    "soft_lock_reserve_window_minutes": SETTING_SOFT_LOCK_RESERVE_WINDOW_MINUTES,
    "soft_lock_low_stock_threshold": SETTING_SOFT_LOCK_LOW_STOCK_THRESHOLD,
    "duplicate_order_window_hours": SETTING_DUPLICATE_ORDER_WINDOW_HOURS,
    "auto_confirm_low_risk": SETTING_AUTO_CONFIRM_LOW_RISK,
    "incomplete_order_throttle_seconds": SETTING_INCOMPLETE_ORDER_THROTTLE_SECONDS,
    "incomplete_order_retention_days": SETTING_INCOMPLETE_ORDER_RETENTION_DAYS,
    "meta_pixel_id": SETTING_META_PIXEL_ID,
    "meta_capi_enabled": SETTING_META_CAPI_ENABLED,
    "meta_test_event_code": SETTING_META_TEST_EVENT_CODE,
    "ga4_measurement_id": SETTING_GA4_MEASUREMENT_ID,
    "google_site_verification": SETTING_GOOGLE_SITE_VERIFICATION,
    "backup_daily_retention": SETTING_BACKUP_DAILY_RETENTION,
    "backup_weekly_retention": SETTING_BACKUP_WEEKLY_RETENTION,
}

_DECIMAL_FIELDS: frozenset[str] = frozenset(
    {
        "delivery_rate_dhaka",
        "delivery_rate_outside_dhaka",
        "free_delivery_threshold",
    }
)

_cache_lock = threading.Lock()
_cached_settings: AdminSettingsResponse | None = None
_cache_expires_at: float = 0.0


def invalidate_settings_cache() -> None:
    """Clear the in-process settings cache so subsequent reads reload from PostgreSQL."""
    global _cached_settings, _cache_expires_at
    with _cache_lock:
        _cached_settings = None
        _cache_expires_at = 0.0


def _parse_bool(raw: object, default: bool) -> bool:
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, str):
        lowered = raw.strip().lower()
        if lowered == "true":
            return True
        if lowered == "false":
            return False
    return default


def _parse_str(raw: object, default: str) -> str:
    if isinstance(raw, str):
        return raw
    return default


def _parse_int(raw: object, default: int) -> int:
    if isinstance(raw, bool):
        return default
    if isinstance(raw, int):
        return raw
    if isinstance(raw, str) and raw.strip().isdigit():
        return int(raw.strip())
    return default


def _parse_optional_decimal(raw: object) -> Decimal | None:
    if raw is None or isinstance(raw, bool):
        return None
    if not isinstance(raw, (str, int, Decimal)):
        return None
    try:
        value = Decimal(raw)
    except (InvalidOperation, ValueError, TypeError):
        return None
    if not value.is_finite() or value < Decimal("0.00"):
        return None
    return value.quantize(_MONEY_QUANTUM)


def _parse_decimal(raw: object, default: str) -> Decimal:
    parsed = _parse_optional_decimal(raw)
    if parsed is not None:
        return parsed
    return Decimal(default).quantize(_MONEY_QUANTUM)


async def _fetch_all_settings_from_db(db: AsyncSession) -> AdminSettingsResponse:
    values = await setting_repository.get_settings_map(db, _ALL_SETTING_KEYS)
    return AdminSettingsResponse(
        announcement_bar_enabled=_parse_bool(
            values.get(SETTING_ANNOUNCEMENT_BAR_ENABLED),
            DEFAULT_ANNOUNCEMENT_BAR_ENABLED,
        ),
        announcement_bar_text=_parse_str(
            values.get(SETTING_ANNOUNCEMENT_BAR_TEXT),
            DEFAULT_ANNOUNCEMENT_BAR_TEXT,
        ),
        contact_phone=_parse_str(
            values.get(SETTING_CONTACT_PHONE),
            DEFAULT_CONTACT_PHONE,
        ),
        contact_whatsapp=_parse_str(
            values.get(SETTING_CONTACT_WHATSAPP),
            DEFAULT_CONTACT_WHATSAPP,
        ),
        contact_email=_parse_str(
            values.get(SETTING_CONTACT_EMAIL),
            DEFAULT_CONTACT_EMAIL,
        ),
        whatsapp_order_template=_parse_str(
            values.get(SETTING_WHATSAPP_ORDER_TEMPLATE),
            DEFAULT_WHATSAPP_ORDER_TEMPLATE,
        ),
        whatsapp_support_template=_parse_str(
            values.get(SETTING_WHATSAPP_SUPPORT_TEMPLATE),
            DEFAULT_WHATSAPP_SUPPORT_TEMPLATE,
        ),
        delivery_rate_dhaka=_parse_optional_decimal(
            values.get(SETTING_DELIVERY_RATE_DHAKA)
        ),
        delivery_rate_outside_dhaka=_parse_optional_decimal(
            values.get(SETTING_DELIVERY_RATE_OUTSIDE_DHAKA)
        ),
        free_delivery_threshold=_parse_decimal(
            values.get(SETTING_FREE_DELIVERY_THRESHOLD),
            DEFAULT_FREE_DELIVERY_THRESHOLD,
        ),
        soft_lock_reserve_window_minutes=_parse_int(
            values.get(SETTING_SOFT_LOCK_RESERVE_WINDOW_MINUTES),
            DEFAULT_SOFT_LOCK_RESERVE_WINDOW_MINUTES,
        ),
        soft_lock_low_stock_threshold=_parse_int(
            values.get(SETTING_SOFT_LOCK_LOW_STOCK_THRESHOLD),
            DEFAULT_SOFT_LOCK_LOW_STOCK_THRESHOLD,
        ),
        duplicate_order_window_hours=_parse_int(
            values.get(SETTING_DUPLICATE_ORDER_WINDOW_HOURS),
            DEFAULT_DUPLICATE_ORDER_WINDOW_HOURS,
        ),
        auto_confirm_low_risk=_parse_bool(
            values.get(SETTING_AUTO_CONFIRM_LOW_RISK),
            DEFAULT_AUTO_CONFIRM_LOW_RISK,
        ),
        incomplete_order_throttle_seconds=_parse_int(
            values.get(SETTING_INCOMPLETE_ORDER_THROTTLE_SECONDS),
            DEFAULT_INCOMPLETE_ORDER_THROTTLE_SECONDS,
        ),
        incomplete_order_retention_days=_parse_int(
            values.get(SETTING_INCOMPLETE_ORDER_RETENTION_DAYS),
            DEFAULT_INCOMPLETE_ORDER_RETENTION_DAYS,
        ),
        meta_pixel_id=_parse_str(
            values.get(SETTING_META_PIXEL_ID),
            DEFAULT_META_PIXEL_ID,
        ),
        meta_capi_enabled=_parse_bool(
            values.get(SETTING_META_CAPI_ENABLED),
            DEFAULT_META_CAPI_ENABLED,
        ),
        meta_test_event_code=_parse_str(
            values.get(SETTING_META_TEST_EVENT_CODE),
            DEFAULT_META_TEST_EVENT_CODE,
        ),
        ga4_measurement_id=_parse_str(
            values.get(SETTING_GA4_MEASUREMENT_ID),
            DEFAULT_GA4_MEASUREMENT_ID,
        ),
        google_site_verification=_parse_str(
            values.get(SETTING_GOOGLE_SITE_VERIFICATION),
            DEFAULT_GOOGLE_SITE_VERIFICATION,
        ),
        meta_capi_token_configured=bool(get_settings().META_CAPI_ACCESS_TOKEN.strip()),
        backup_daily_retention=_parse_int(
            values.get(SETTING_BACKUP_DAILY_RETENTION),
            DEFAULT_BACKUP_DAILY_RETENTION,
        ),
        backup_weekly_retention=_parse_int(
            values.get(SETTING_BACKUP_WEEKLY_RETENTION),
            DEFAULT_BACKUP_WEEKLY_RETENTION,
        ),
    )


async def _load_cached_settings(db: AsyncSession) -> AdminSettingsResponse:
    global _cached_settings, _cache_expires_at
    now = time.monotonic()
    token_configured = bool(get_settings().META_CAPI_ACCESS_TOKEN.strip())
    with _cache_lock:
        if _cached_settings is not None and now < _cache_expires_at:
            return _cached_settings.model_copy(
                update={"meta_capi_token_configured": token_configured}
            )

    fresh = await _fetch_all_settings_from_db(db)
    with _cache_lock:
        _cached_settings = fresh.model_copy()
        _cache_expires_at = time.monotonic() + _CACHE_TTL_SECONDS
    return fresh.model_copy(update={"meta_capi_token_configured": token_configured})


async def get_meta_capi_settings(db: AsyncSession) -> tuple[str, bool, str]:
    """Return (meta_pixel_id, meta_capi_enabled, meta_test_event_code) from cached settings."""
    full = await _load_cached_settings(db)
    return (
        full.meta_pixel_id.strip(),
        full.meta_capi_enabled,
        full.meta_test_event_code.strip(),
    )


async def get_public_settings(db: AsyncSession) -> PublicSettingsResponse:
    """Return only the safe public subset of shop settings for the storefront."""
    full = await _load_cached_settings(db)
    return PublicSettingsResponse(
        announcement_bar_enabled=full.announcement_bar_enabled,
        announcement_bar_text=full.announcement_bar_text,
        contact_phone=full.contact_phone,
        contact_whatsapp=full.contact_whatsapp,
        contact_email=full.contact_email,
        whatsapp_order_template=full.whatsapp_order_template,
        whatsapp_support_template=full.whatsapp_support_template,
        delivery_rate_dhaka=full.delivery_rate_dhaka,
        delivery_rate_outside_dhaka=full.delivery_rate_outside_dhaka,
        free_delivery_threshold=full.free_delivery_threshold,
        incomplete_order_throttle_seconds=full.incomplete_order_throttle_seconds,
        meta_pixel_id=full.meta_pixel_id,
        ga4_measurement_id=full.ga4_measurement_id,
        google_site_verification=full.google_site_verification,
    )


async def get_admin_settings(
    db: AsyncSession,
    *,
    actor: AdminUser,
) -> AdminSettingsResponse:
    """Return all M1 shop settings (Super Admin only via settings:manage)."""
    perms = frozenset(await get_admin_permissions(db, actor.role))
    if SETTINGS_MANAGE not in perms:
        raise PermissionDeniedError(f"Missing required permission: {SETTINGS_MANAGE}")
    return await _load_cached_settings(db)


async def update_admin_settings(
    db: AsyncSession,
    *,
    actor: AdminUser,
    payload: AdminSettingsUpdateRequest,
    ip: str,
) -> AdminSettingsResponse:
    """Partially update M1 shop settings with audit logging and cache invalidation."""
    perms = frozenset(await get_admin_permissions(db, actor.role))
    if SETTINGS_MANAGE not in perms:
        raise PermissionDeniedError(f"Missing required permission: {SETTINGS_MANAGE}")

    fields_set = set(payload.model_fields_set)
    for field_name in fields_set:
        if getattr(payload, field_name) is None:
            raise ValidationDomainError(
                f"{field_name} cannot be null.",
                field_errors={field_name: "Value cannot be null."},
            )

    before_state = await _fetch_all_settings_from_db(db)

    try:
        updated_values = before_state.model_dump()
        for field_name in sorted(fields_set):
            setting_key = _FIELD_TO_SETTING_KEY[field_name]
            raw_value = getattr(payload, field_name)
            if field_name in _DECIMAL_FIELDS:
                quantized = Decimal(raw_value).quantize(_MONEY_QUANTUM)
                stored_value: object = str(quantized)
                updated_values[field_name] = quantized
            else:
                stored_value = raw_value
                updated_values[field_name] = raw_value

            await setting_repository.upsert_setting(
                db,
                key=setting_key,
                value=stored_value,
            )

        after_state = AdminSettingsResponse.model_validate(updated_values)
        await audit_repository.create_audit_log(
            db,
            actor_type="admin",
            actor_id=actor.id,
            action="settings.updated",
            entity="settings:shop",
            before=before_state.model_dump(mode="json"),
            after=after_state.model_dump(mode="json"),
            ip=ip,
        )
        await db.commit()
    except Exception:
        await db.rollback()
        raise

    invalidate_settings_cache()
    log_json_event(
        logger,
        "settings.updated",
        actor_id=actor.id,
        updated_fields=sorted(fields_set),
        ip=ip,
    )
    return after_state

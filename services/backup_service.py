"""Off-server PostgreSQL backup, retention pruning, failure alerting, and audited download (T30)."""

from __future__ import annotations

import gzip
import logging
import re
from datetime import UTC, datetime

from sqlalchemy.ext.asyncio import AsyncSession

from core.config import Settings
from core.constants import (
    DEFAULT_BACKUP_DAILY_RETENTION,
    DEFAULT_BACKUP_WEEKLY_RETENTION,
    SETTING_BACKUP_DAILY_RETENTION,
    SETTING_BACKUP_LAST_AT,
    SETTING_BACKUP_LAST_ERROR,
    SETTING_BACKUP_LAST_STATUS,
    SETTING_BACKUP_WEEKLY_RETENTION,
)
from core.exceptions import AppError, IntegrationError, PermissionDeniedError
from core.permissions import SETTINGS_MANAGE
from integrations.backup_storage import (
    BackupStorageInterface,
    PgDumpRunner,
    default_pg_dump_runner,
    sanitize_backup_error,
    validate_backup_bucket_config,
)
from integrations.web_push import WebPushInterface
from models.admin import AdminUser
from models.base import utc_now
from repositories import audit_repository, setting_repository
from schemas.backup import BackupObjectRead, BackupOverviewResponse, BackupRunResponse
from services import push_service, settings_service
from services.auth_service import get_admin_permissions
from utils.helpers import log_json_event

logger = logging.getLogger("aethertech.backups")

_BACKUP_META_KEYS: tuple[str, ...] = (
    SETTING_BACKUP_DAILY_RETENTION,
    SETTING_BACKUP_WEEKLY_RETENTION,
    SETTING_BACKUP_LAST_STATUS,
    SETTING_BACKUP_LAST_AT,
    SETTING_BACKUP_LAST_ERROR,
)


def _normalize_prefix(raw_prefix: str) -> str:
    cleaned = raw_prefix.strip().strip("/")
    return cleaned or "aethertech"


def _parse_int(raw: object, default: int, *, minimum: int = 1) -> int:
    if isinstance(raw, bool):
        return default
    if isinstance(raw, int):
        return max(raw, minimum)
    if isinstance(raw, str) and raw.strip().isdigit():
        return max(int(raw.strip()), minimum)
    return default


def _parse_optional_str(raw: object) -> str | None:
    if isinstance(raw, str):
        cleaned = raw.strip()
        return cleaned or None
    return None


def _parse_optional_datetime(raw: object) -> datetime | None:
    text = _parse_optional_str(raw)
    if text is None:
        return None
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    return parsed.astimezone(UTC) if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


async def _require_settings_manage(db: AsyncSession, actor: AdminUser) -> None:
    perms = frozenset(await get_admin_permissions(db, actor.role))
    if SETTINGS_MANAGE not in perms:
        raise PermissionDeniedError(f"Missing required permission: {SETTINGS_MANAGE}")


async def generate_sql_dump_gz(
    settings: Settings,
    *,
    dump_runner: PgDumpRunner | None = None,
) -> bytes:
    """Execute pg_dump via runner and return gzip-compressed SQL bytes."""
    runner = dump_runner or default_pg_dump_runner
    raw_sql = await runner(settings)
    if not raw_sql:
        raise IntegrationError(
            "Database dump produced empty output.",
            status_code=502,
            provider="pg_dump",
        )
    return gzip.compress(raw_sql)


async def _record_backup_failure(
    db: AsyncSession,
    *,
    effective_now: datetime,
    error_message: str,
    push_adapter: WebPushInterface | None,
) -> None:
    sanitized = sanitize_backup_error(error_message)
    log_json_event(
        logger,
        "backup.run_failed",
        at=effective_now.isoformat(),
        error=sanitized,
    )
    try:
        await db.rollback()
        await setting_repository.upsert_setting(
            db,
            key=SETTING_BACKUP_LAST_STATUS,
            value="failed",
        )
        await setting_repository.upsert_setting(
            db,
            key=SETTING_BACKUP_LAST_AT,
            value=effective_now.isoformat(),
        )
        await setting_repository.upsert_setting(
            db,
            key=SETTING_BACKUP_LAST_ERROR,
            value=sanitized,
        )
        await db.commit()
    except Exception as persist_exc:
        await db.rollback()
        log_json_event(
            logger,
            "backup.failure_status_persist_error",
            error_type=type(persist_exc).__name__,
        )

    await push_service.notify_super_admins_of_backup_failure(
        db,
        error_message=sanitized,
        push_adapter=push_adapter,
    )


async def run_off_server_backup(
    db: AsyncSession,
    *,
    settings: Settings,
    storage: BackupStorageInterface | None,
    dump_runner: PgDumpRunner | None = None,
    actor: AdminUser | None = None,
    push_adapter: WebPushInterface | None = None,
    now_utc: datetime | None = None,
    ip: str | None = None,
) -> BackupRunResponse:
    """Dump DB, gzip, upload to separate off-server bucket, prune retention, and record status."""
    if actor is not None:
        await _require_settings_manage(db, actor)

    effective_now = (
        now_utc.astimezone(UTC)
        if now_utc is not None and now_utc.tzinfo is not None
        else (now_utc.replace(tzinfo=UTC) if now_utc is not None else utc_now())
    )

    try:
        configured, config_error = validate_backup_bucket_config(settings)
        if not configured or storage is None:
            raise IntegrationError(
                config_error or "Off-server backup storage is not configured.",
                status_code=503,
                provider="backup_storage",
            )

        meta = await setting_repository.get_settings_map(
            db,
            (SETTING_BACKUP_DAILY_RETENTION, SETTING_BACKUP_WEEKLY_RETENTION),
        )
        daily_retention = _parse_int(
            meta.get(SETTING_BACKUP_DAILY_RETENTION),
            DEFAULT_BACKUP_DAILY_RETENTION,
        )
        weekly_retention = _parse_int(
            meta.get(SETTING_BACKUP_WEEKLY_RETENTION),
            DEFAULT_BACKUP_WEEKLY_RETENTION,
        )

        prefix = _normalize_prefix(settings.BACKUP_PREFIX)
        timestamp = effective_now.strftime("%Y-%m-%d_%H%M%S")
        daily_key = f"{prefix}/daily/aethertech-{timestamp}.sql.gz"

        gz_bytes = await generate_sql_dump_gz(settings, dump_runner=dump_runner)
        await storage.upload_bytes(daily_key, gz_bytes, content_type="application/gzip")

        weekly_key: str | None = None
        if effective_now.weekday() == 6:  # Sunday UTC
            weekly_key = f"{prefix}/weekly/aethertech-{timestamp}.sql.gz"
            await storage.upload_bytes(weekly_key, gz_bytes, content_type="application/gzip")

        daily_objects = await storage.list_objects(f"{prefix}/daily/")
        daily_objects.sort(key=lambda item: (item.last_modified, item.key), reverse=True)
        expired_daily = [item.key for item in daily_objects[daily_retention:]]

        weekly_objects = await storage.list_objects(f"{prefix}/weekly/")
        weekly_objects.sort(key=lambda item: (item.last_modified, item.key), reverse=True)
        expired_weekly = [item.key for item in weekly_objects[weekly_retention:]]

        pruned_count = 0
        if expired_daily:
            pruned_count += await storage.delete_objects(expired_daily)
        if expired_weekly:
            pruned_count += await storage.delete_objects(expired_weekly)

        await setting_repository.upsert_setting(
            db,
            key=SETTING_BACKUP_LAST_STATUS,
            value="success",
        )
        await setting_repository.upsert_setting(
            db,
            key=SETTING_BACKUP_LAST_AT,
            value=effective_now.isoformat(),
        )
        await setting_repository.upsert_setting(
            db,
            key=SETTING_BACKUP_LAST_ERROR,
            value="",
        )

        if actor is not None:
            await audit_repository.create_audit_log(
                db,
                actor_type="admin",
                actor_id=actor.id,
                action="backup.manual_run",
                entity="backup",
                before=None,
                after={
                    "uploaded_key": daily_key,
                    "weekly_key": weekly_key,
                    "size_bytes": len(gz_bytes),
                    "pruned_count": pruned_count,
                },
                ip=ip or "unknown",
            )

        await db.commit()
    except Exception as exc:
        await _record_backup_failure(
            db,
            effective_now=effective_now,
            error_message=str(exc),
            push_adapter=push_adapter,
        )
        raise

    settings_service.invalidate_settings_cache()
    log_json_event(
        logger,
        "backup.run_succeeded",
        uploaded_key=daily_key,
        weekly_key=weekly_key,
        size_bytes=len(gz_bytes),
        pruned_count=pruned_count,
        actor_id=actor.id if actor is not None else None,
    )
    return BackupRunResponse(
        uploaded_key=daily_key,
        weekly_key=weekly_key,
        size_bytes=len(gz_bytes),
        pruned_count=pruned_count,
        created_at=effective_now,
    )


async def get_backup_overview(
    db: AsyncSession,
    *,
    actor: AdminUser,
    settings: Settings,
    storage: BackupStorageInterface | None,
) -> BackupOverviewResponse:
    """Return off-server backup configuration status, retention policy, and stored archives."""
    await _require_settings_manage(db, actor)

    configured, config_error = validate_backup_bucket_config(settings)
    values = await setting_repository.get_settings_map(db, _BACKUP_META_KEYS)

    daily_retention = _parse_int(
        values.get(SETTING_BACKUP_DAILY_RETENTION),
        DEFAULT_BACKUP_DAILY_RETENTION,
    )
    weekly_retention = _parse_int(
        values.get(SETTING_BACKUP_WEEKLY_RETENTION),
        DEFAULT_BACKUP_WEEKLY_RETENTION,
    )
    last_status = _parse_optional_str(values.get(SETTING_BACKUP_LAST_STATUS))
    last_at = _parse_optional_datetime(values.get(SETTING_BACKUP_LAST_AT))
    last_error = _parse_optional_str(values.get(SETTING_BACKUP_LAST_ERROR))

    items: list[BackupObjectRead] = []
    effective_error = config_error
    if configured and storage is not None:
        prefix = _normalize_prefix(settings.BACKUP_PREFIX)
        try:
            objects = await storage.list_objects(f"{prefix}/")
            items = [
                BackupObjectRead(
                    key=obj.key,
                    filename=obj.filename,
                    tier=obj.tier,
                    size_bytes=obj.size_bytes,
                    last_modified=obj.last_modified,
                )
                for obj in objects
            ]
        except Exception as exc:
            log_json_event(
                logger,
                "backup.overview_list_failed",
                error_type=type(exc).__name__,
            )
            effective_error = sanitize_backup_error(str(exc))

    return BackupOverviewResponse(
        configured=configured,
        config_error=effective_error,
        daily_retention=daily_retention,
        weekly_retention=weekly_retention,
        last_backup_status=last_status,
        last_backup_at=last_at,
        last_backup_error=last_error,
        items=items,
    )


_SAFE_BACKUP_FILENAME_RE = re.compile(r"^[A-Za-z0-9._-]+\.sql\.gz$")
_VALID_BACKUP_TIERS: frozenset[str] = frozenset({"daily", "weekly"})


def _validate_download_key(key: str, *, prefix: str) -> tuple[str, str]:
    cleaned = key.strip().lstrip("/")
    if not cleaned or "\x00" in cleaned or "\\" in cleaned:
        raise AppError(
            "Invalid backup archive key.",
            code="invalid_backup_key",
            field_errors={
                "key": "Backup key must match <prefix>/(daily|weekly)/<filename>.sql.gz."
            },
        )

    prefix_parts = [part for part in prefix.split("/") if part]
    parts = cleaned.split("/")
    if (
        len(parts) != len(prefix_parts) + 2
        or parts[: len(prefix_parts)] != prefix_parts
        or ".." in parts
    ):
        raise AppError(
            "Invalid backup archive key.",
            code="invalid_backup_key",
            field_errors={
                "key": "Backup key must match <prefix>/(daily|weekly)/<filename>.sql.gz."
            },
        )

    tier, filename = parts[-2], parts[-1]
    if tier not in _VALID_BACKUP_TIERS or not _SAFE_BACKUP_FILENAME_RE.match(filename):
        raise AppError(
            "Invalid backup archive key.",
            code="invalid_backup_key",
            field_errors={
                "key": "Backup key must match <prefix>/(daily|weekly)/<filename>.sql.gz."
            },
        )
    return cleaned, filename


async def download_backup_sql(
    db: AsyncSession,
    *,
    actor: AdminUser,
    settings: Settings,
    storage: BackupStorageInterface | None,
    dump_runner: PgDumpRunner | None = None,
    key: str | None = None,
    ip: str | None = None,
) -> tuple[bytes, str]:
    """Download a stored backup archive or generate a fresh gzipped SQL dump, with audit log."""
    await _require_settings_manage(db, actor)

    prefix = _normalize_prefix(settings.BACKUP_PREFIX)
    if key is not None and key.strip():
        clean_key, filename = _validate_download_key(key, prefix=prefix)
        configured, config_error = validate_backup_bucket_config(settings)
        if not configured or storage is None:
            raise IntegrationError(
                config_error or "Off-server backup storage is not configured.",
                status_code=503,
                provider="backup_storage",
            )
        data = await storage.download_bytes(clean_key)
        source = "bucket"
        audit_after: dict[str, object] = {
            "source": source,
            "key": clean_key,
            "filename": filename,
            "size_bytes": len(data),
        }
    else:
        data = await generate_sql_dump_gz(settings, dump_runner=dump_runner)
        timestamp = utc_now().strftime("%Y-%m-%d_%H%M%S")
        filename = f"aethertech-manual-{timestamp}.sql.gz"
        source = "live_dump"
        audit_after = {
            "source": source,
            "filename": filename,
            "size_bytes": len(data),
        }

    try:
        await audit_repository.create_audit_log(
            db,
            actor_type="admin",
            actor_id=actor.id,
            action="backup.manual_download",
            entity="backup",
            before=None,
            after=audit_after,
            ip=ip or "unknown",
        )
        await db.commit()
    except Exception:
        await db.rollback()
        raise

    log_json_event(
        logger,
        "backup.manual_download",
        actor_id=actor.id,
        source=source,
        filename=filename,
        size_bytes=len(data),
        ip=ip or "unknown",
    )
    return data, filename

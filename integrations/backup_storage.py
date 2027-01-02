"""Off-server S3/R2 backup storage adapters, bucket guard, and pg_dump runner (T30)."""

from __future__ import annotations

import asyncio
import logging
import os
import re
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import lru_cache
from typing import Annotated, Any, Literal
from urllib.parse import unquote, urlparse

import boto3
from botocore.config import Config as BotoConfig
from botocore.exceptions import BotoCoreError, ClientError
from fastapi import Depends

from core.config import Settings, get_settings
from core.exceptions import IntegrationError, NotFoundError
from models.base import utc_now
from utils.helpers import log_json_event

logger = logging.getLogger("aethertech.backup_storage")

BackupTier = Literal["daily", "weekly"]
PgDumpRunner = Callable[[Settings], Awaitable[bytes]]

_DSN_CRED_RE = re.compile(r"([a-zA-Z][a-zA-Z0-9+.-]*://)([^/\s@]+)@")
_PASSWORD_ASSIGN_RE = re.compile(r"(?i)(PGPASSWORD|password|secret|token)\s*=\s*\S+")


@dataclass(frozen=True, slots=True)
class BackupObjectInfo:
    """Metadata for a single SQL backup archive stored in the off-server bucket."""

    key: str
    filename: str
    tier: BackupTier
    size_bytes: int
    last_modified: datetime


class BackupStorageInterface(ABC):
    """Abstract interface for off-server database backup storage."""

    @abstractmethod
    async def upload_bytes(
        self,
        key: str,
        data: bytes,
        content_type: str = "application/gzip",
    ) -> None:
        """Upload raw bytes to the off-server backup bucket."""

    @abstractmethod
    async def download_bytes(self, key: str) -> bytes:
        """Download raw bytes for a backup key from the off-server bucket."""

    @abstractmethod
    async def list_objects(self, prefix: str) -> list[BackupObjectInfo]:
        """List backup archive objects under prefix, sorted newest first."""

    @abstractmethod
    async def delete_objects(self, keys: list[str]) -> int:
        """Delete the specified keys from the backup bucket and return deleted count."""


def sanitize_backup_error(message: str, *, max_length: int = 240) -> str:
    """Strip credentials/DSNs and collapse whitespace so errors never leak secrets."""
    cleaned = _DSN_CRED_RE.sub(r"\1***@", message)
    cleaned = _PASSWORD_ASSIGN_RE.sub(r"\1=***", cleaned)
    cleaned = " ".join(cleaned.split()).strip()
    if not cleaned:
        return "Off-server backup operation failed."
    return cleaned[:max_length]


def validate_backup_bucket_config(settings: Settings) -> tuple[bool, str | None]:
    """Validate that off-server backup credentials are set and separate from product images."""
    backup_bucket = settings.BACKUP_BUCKET.strip()
    storage_bucket = settings.STORAGE_BUCKET.strip()

    if (
        backup_bucket
        and storage_bucket
        and backup_bucket.lower() == storage_bucket.lower()
    ):
        return (
            False,
            "Off-server backup bucket must be separate from the product media bucket.",
        )

    if not backup_bucket:
        return (
            False,
            "Off-server backup storage is not configured.",
        )

    if (
        not settings.BACKUP_ACCESS_KEY_ID.strip()
        or not settings.BACKUP_SECRET_ACCESS_KEY.strip()
    ):
        return (
            False,
            "Off-server backup credentials are not configured.",
        )

    return (True, None)


def _infer_tier_and_filename(key: str) -> tuple[BackupTier, str] | None:
    clean_key = key.strip().lstrip("/")
    if not clean_key or clean_key.endswith("/"):
        return None
    parts = [part for part in clean_key.split("/") if part]
    if len(parts) < 2:
        return None
    filename = parts[-1]
    if not filename.endswith(".sql.gz"):
        return None
    tier_segment = parts[-2]
    if tier_segment == "daily":
        return ("daily", filename)
    if tier_segment == "weekly":
        return ("weekly", filename)
    return None


class S3BackupStorageAdapter(BackupStorageInterface):
    """S3-compatible (Cloudflare R2 / AWS S3) off-server backup adapter."""

    def __init__(
        self,
        *,
        endpoint_url: str,
        region: str,
        bucket: str,
        access_key_id: str,
        secret_access_key: str,
    ) -> None:
        self._bucket = bucket.strip()
        self._endpoint_url = endpoint_url.strip().rstrip("/")
        self._client: Any = boto3.client(
            "s3",
            endpoint_url=self._endpoint_url or None,
            region_name=region.strip() or "auto",
            aws_access_key_id=access_key_id,
            aws_secret_access_key=secret_access_key,
            config=BotoConfig(
                connect_timeout=10,
                read_timeout=60,
                retries={"max_attempts": 2, "mode": "standard"},
            ),
        )

    def _put_sync(self, key: str, data: bytes, content_type: str) -> None:
        self._client.put_object(
            Bucket=self._bucket,
            Key=key,
            Body=data,
            ContentType=content_type,
        )

    def _get_sync(self, key: str) -> bytes:
        response = self._client.get_object(Bucket=self._bucket, Key=key)
        body = response["Body"]
        try:
            raw: bytes = body.read()
            return raw
        finally:
            body.close()

    def _list_sync(self, prefix: str) -> list[BackupObjectInfo]:
        items: list[BackupObjectInfo] = []
        continuation_token: str | None = None

        while True:
            kwargs: dict[str, Any] = {"Bucket": self._bucket, "Prefix": prefix}
            if continuation_token:
                kwargs["ContinuationToken"] = continuation_token
            response = self._client.list_objects_v2(**kwargs)
            for entry in response.get("Contents", []):
                key = str(entry.get("Key", ""))
                parsed = _infer_tier_and_filename(key)
                if parsed is None:
                    continue
                tier, filename = parsed
                raw_modified = entry.get("LastModified")
                if isinstance(raw_modified, datetime):
                    last_modified = (
                        raw_modified.astimezone(UTC)
                        if raw_modified.tzinfo is not None
                        else raw_modified.replace(tzinfo=UTC)
                    )
                else:
                    last_modified = utc_now()
                size_bytes = int(entry.get("Size", 0))
                items.append(
                    BackupObjectInfo(
                        key=key,
                        filename=filename,
                        tier=tier,
                        size_bytes=size_bytes,
                        last_modified=last_modified,
                    )
                )

            if not response.get("IsTruncated"):
                break
            next_token = response.get("NextContinuationToken")
            if not isinstance(next_token, str) or not next_token:
                break
            continuation_token = next_token

        items.sort(key=lambda item: (item.last_modified, item.key), reverse=True)
        return items

    def _delete_sync(self, keys: list[str]) -> int:
        deleted_total = 0
        for start in range(0, len(keys), 1000):
            batch = keys[start : start + 1000]
            response = self._client.delete_objects(
                Bucket=self._bucket,
                Delete={"Objects": [{"Key": key} for key in batch], "Quiet": False},
            )
            deleted = response.get("Deleted", [])
            deleted_total += len(deleted) if isinstance(deleted, list) else len(batch)
        return deleted_total

    async def upload_bytes(
        self,
        key: str,
        data: bytes,
        content_type: str = "application/gzip",
    ) -> None:
        clean_key = key.lstrip("/")
        try:
            await asyncio.to_thread(self._put_sync, clean_key, data, content_type)
        except (ClientError, BotoCoreError) as exc:
            log_json_event(
                logger,
                "backup_storage.s3.upload_failed",
                key=clean_key,
                error_type=type(exc).__name__,
            )
            raise IntegrationError(
                "Failed to upload database backup to off-server bucket.",
                status_code=502,
                provider="backup_storage",
            ) from exc

    async def download_bytes(self, key: str) -> bytes:
        clean_key = key.lstrip("/")
        try:
            return await asyncio.to_thread(self._get_sync, clean_key)
        except ClientError as exc:
            error_code = str(exc.response.get("Error", {}).get("Code", ""))
            status_code = exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
            if error_code in {"NoSuchKey", "404", "NotFound"} or status_code == 404:
                raise NotFoundError("Backup archive not found in off-server bucket.") from exc
            log_json_event(
                logger,
                "backup_storage.s3.download_failed",
                key=clean_key,
                error_type=type(exc).__name__,
            )
            raise IntegrationError(
                "Failed to download database backup from off-server bucket.",
                status_code=502,
                provider="backup_storage",
            ) from exc
        except BotoCoreError as exc:
            log_json_event(
                logger,
                "backup_storage.s3.download_failed",
                key=clean_key,
                error_type=type(exc).__name__,
            )
            raise IntegrationError(
                "Failed to download database backup from off-server bucket.",
                status_code=502,
                provider="backup_storage",
            ) from exc

    async def list_objects(self, prefix: str) -> list[BackupObjectInfo]:
        clean_prefix = prefix.lstrip("/")
        try:
            return await asyncio.to_thread(self._list_sync, clean_prefix)
        except (ClientError, BotoCoreError) as exc:
            log_json_event(
                logger,
                "backup_storage.s3.list_failed",
                prefix=clean_prefix,
                error_type=type(exc).__name__,
            )
            raise IntegrationError(
                "Failed to list backups in off-server bucket.",
                status_code=502,
                provider="backup_storage",
            ) from exc

    async def delete_objects(self, keys: list[str]) -> int:
        if not keys:
            return 0
        clean_keys = [key.lstrip("/") for key in keys if key.strip()]
        if not clean_keys:
            return 0
        try:
            return await asyncio.to_thread(self._delete_sync, clean_keys)
        except (ClientError, BotoCoreError) as exc:
            log_json_event(
                logger,
                "backup_storage.s3.delete_failed",
                count=len(clean_keys),
                error_type=type(exc).__name__,
            )
            raise IntegrationError(
                "Failed to prune expired backups in off-server bucket.",
                status_code=502,
                provider="backup_storage",
            ) from exc


class FakeBackupStorageAdapter(BackupStorageInterface):
    """Deterministic in-memory backup storage adapter for unit and API tests."""

    def __init__(
        self,
        *,
        should_fail_upload: bool = False,
        should_fail_list: bool = False,
    ) -> None:
        self.objects: dict[str, tuple[bytes, datetime]] = {}
        self.should_fail_upload = should_fail_upload
        self.should_fail_list = should_fail_list

    def seed_object(
        self,
        key: str,
        data: bytes,
        *,
        last_modified: datetime,
    ) -> None:
        """Seed an object directly with an explicit UTC timestamp for retention tests."""
        clean_key = key.lstrip("/")
        ts = (
            last_modified.astimezone(UTC)
            if last_modified.tzinfo is not None
            else last_modified.replace(tzinfo=UTC)
        )
        self.objects[clean_key] = (data, ts)

    async def upload_bytes(
        self,
        key: str,
        data: bytes,
        content_type: str = "application/gzip",
    ) -> None:
        _ = content_type
        if self.should_fail_upload:
            raise IntegrationError(
                "Simulated off-server bucket upload failure.",
                status_code=502,
                provider="backup_storage",
            )
        clean_key = key.lstrip("/")
        self.objects[clean_key] = (data, utc_now())

    async def download_bytes(self, key: str) -> bytes:
        clean_key = key.lstrip("/")
        entry = self.objects.get(clean_key)
        if entry is None:
            raise NotFoundError("Backup archive not found in off-server bucket.")
        return entry[0]

    async def list_objects(self, prefix: str) -> list[BackupObjectInfo]:
        if self.should_fail_list:
            raise IntegrationError(
                "Simulated off-server bucket list failure.",
                status_code=502,
                provider="backup_storage",
            )
        clean_prefix = prefix.lstrip("/")
        items: list[BackupObjectInfo] = []
        for key, (data, last_modified) in self.objects.items():
            if not key.startswith(clean_prefix):
                continue
            parsed = _infer_tier_and_filename(key)
            if parsed is None:
                continue
            tier, filename = parsed
            items.append(
                BackupObjectInfo(
                    key=key,
                    filename=filename,
                    tier=tier,
                    size_bytes=len(data),
                    last_modified=last_modified,
                )
            )
        items.sort(key=lambda item: (item.last_modified, item.key), reverse=True)
        return items

    async def delete_objects(self, keys: list[str]) -> int:
        deleted = 0
        for key in keys:
            clean_key = key.lstrip("/")
            if clean_key in self.objects:
                del self.objects[clean_key]
                deleted += 1
        return deleted


async def default_pg_dump_runner(settings: Settings) -> bytes:
    """Run pg_dump over PostgreSQL without ever logging credentials or DSN."""
    raw_url = settings.DATABASE_URL.strip()
    normalized = raw_url
    for prefix in ("postgresql+asyncpg://", "postgresql+psycopg2://", "postgres://"):
        if normalized.startswith(prefix):
            normalized = "postgresql://" + normalized[len(prefix) :]
            break

    if not normalized.startswith("postgresql://"):
        raise IntegrationError(
            "pg_dump requires a PostgreSQL DATABASE_URL.",
            status_code=503,
            provider="pg_dump",
        )

    parsed = urlparse(normalized)
    db_name = unquote(parsed.path.lstrip("/"))
    if not db_name:
        raise IntegrationError(
            "PostgreSQL database name is missing in DATABASE_URL.",
            status_code=503,
            provider="pg_dump",
        )

    cmd = [
        settings.BACKUP_PG_DUMP_BIN.strip() or "pg_dump",
        "--no-owner",
        "--no-privileges",
        "--format=plain",
    ]
    if parsed.hostname:
        cmd.extend(["-h", parsed.hostname])
    if parsed.port:
        cmd.extend(["-p", str(parsed.port)])
    if parsed.username:
        cmd.extend(["-U", unquote(parsed.username)])
    cmd.extend(["-d", db_name])

    env = os.environ.copy()
    if parsed.password is not None:
        env["PGPASSWORD"] = unquote(parsed.password)

    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
        )
    except FileNotFoundError as exc:
        raise IntegrationError(
            "pg_dump binary was not found on the server.",
            status_code=503,
            provider="pg_dump",
        ) from exc
    except OSError as exc:
        raise IntegrationError(
            f"Failed to start pg_dump: {sanitize_backup_error(str(exc))}",
            status_code=502,
            provider="pg_dump",
        ) from exc

    stdout_bytes, stderr_bytes = await proc.communicate()
    if proc.returncode != 0:
        stderr_text = stderr_bytes.decode("utf-8", errors="replace")
        sanitized = sanitize_backup_error(stderr_text)
        log_json_event(
            logger,
            "backup.pg_dump_failed",
            return_code=proc.returncode,
            error=sanitized,
        )
        raise IntegrationError(
            f"pg_dump failed: {sanitized}",
            status_code=502,
            provider="pg_dump",
        )

    if not stdout_bytes:
        raise IntegrationError(
            "pg_dump produced an empty SQL output.",
            status_code=502,
            provider="pg_dump",
        )

    return stdout_bytes


@lru_cache(maxsize=4)
def _get_cached_s3_backup_adapter(
    endpoint_url: str,
    region: str,
    bucket: str,
    access_key_id: str,
    secret_access_key: str,
) -> S3BackupStorageAdapter:
    return S3BackupStorageAdapter(
        endpoint_url=endpoint_url,
        region=region,
        bucket=bucket,
        access_key_id=access_key_id,
        secret_access_key=secret_access_key,
    )


def get_backup_storage_adapter(settings: Settings) -> BackupStorageInterface | None:
    """Return an S3BackupStorageAdapter when backup config is valid, else None."""
    configured, _ = validate_backup_bucket_config(settings)
    if not configured:
        return None
    return _get_cached_s3_backup_adapter(
        settings.BACKUP_ENDPOINT_URL,
        settings.BACKUP_REGION,
        settings.BACKUP_BUCKET,
        settings.BACKUP_ACCESS_KEY_ID,
        settings.BACKUP_SECRET_ACCESS_KEY,
    )


def get_backup_storage_dependency(
    settings: Annotated[Settings, Depends(get_settings)],
) -> BackupStorageInterface | None:
    """FastAPI dependency resolving the active BackupStorageInterface (or None)."""
    return get_backup_storage_adapter(settings)


def get_pg_dump_runner_dependency() -> PgDumpRunner:
    """FastAPI dependency resolving the pg_dump runner (overridable in tests)."""
    return default_pg_dump_runner

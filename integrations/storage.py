"""Object storage adapters and 1:1 WebP product image processor."""

from __future__ import annotations

import asyncio
import logging
from functools import lru_cache
from io import BytesIO
from pathlib import Path
from typing import Annotated, Any, Protocol

import boto3
from botocore.config import Config as BotoConfig
from botocore.exceptions import BotoCoreError, ClientError
from fastapi import Depends
from PIL import Image, ImageOps, UnidentifiedImageError

from core.config import Settings, get_settings
from core.exceptions import StorageError, ValidationDomainError
from utils.helpers import log_json_event

logger = logging.getLogger("aethertech.storage")

_ALLOWED_CONTENT_TYPES: frozenset[str] = frozenset(
    {"image/jpeg", "image/png", "image/webp"}
)
_ALLOWED_PIL_FORMATS: frozenset[str] = frozenset({"JPEG", "PNG", "WEBP"})


def process_product_image(
    raw_bytes: bytes,
    *,
    content_type: str | None,
    max_bytes: int,
    target_size: int,
    webp_quality: int,
) -> bytes:
    """Validate an uploaded image and transform it into a square 1:1 WebP without EXIF."""
    if not raw_bytes:
        raise ValidationDomainError(
            "Image file cannot be empty.",
            field_errors={"file": "Uploaded image is empty."},
        )

    if len(raw_bytes) > max_bytes:
        raise ValidationDomainError(
            f"Image exceeds maximum allowed size of {max_bytes} bytes.",
            field_errors={"file": f"File size exceeds {max_bytes} bytes."},
        )

    normalized_ct = (content_type or "").split(";", 1)[0].strip().lower()
    if normalized_ct not in _ALLOWED_CONTENT_TYPES:
        raise ValidationDomainError(
            "Unsupported image content type. Allowed: image/jpeg, image/png, image/webp.",
            field_errors={"file": "Unsupported image content type."},
        )

    try:
        with Image.open(BytesIO(raw_bytes)) as opened:
            detected_format = (opened.format or "").upper()
            if detected_format not in _ALLOWED_PIL_FORMATS:
                raise ValidationDomainError(
                    "Unsupported image format. Allowed: JPEG, PNG, WebP.",
                    field_errors={"file": "Unsupported image format."},
                )
            opened.load()
            transposed = ImageOps.exif_transpose(opened)
            has_alpha = transposed.mode in {"RGBA", "LA", "PA"} or (
                transposed.mode == "P" and "transparency" in transposed.info
            )
            converted = transposed.convert("RGBA" if has_alpha else "RGB")
            fitted = ImageOps.fit(
                converted,
                (target_size, target_size),
                method=Image.Resampling.LANCZOS,
            )

            output = BytesIO()
            fitted.save(output, format="WEBP", quality=webp_quality, method=6)
            return output.getvalue()
    except ValidationDomainError:
        raise
    except (UnidentifiedImageError, Image.DecompressionBombError, OSError) as exc:
        raise ValidationDomainError(
            "Invalid or corrupt image file.",
            field_errors={"file": "Could not decode image file."},
        ) from exc


class StorageInterface(Protocol):
    """Protocol abstracting object storage uploads and deletions."""

    async def upload_bytes(
        self,
        *,
        key: str,
        data: bytes,
        content_type: str,
        cache_control: str,
    ) -> str:
        """Upload raw bytes under key and return the public URL."""
        ...

    async def delete_object(self, *, key: str) -> None:
        """Delete an object by storage key."""
        ...


class S3StorageAdapter:
    """S3-compatible (Cloudflare R2) storage adapter using asyncio.to_thread."""

    def __init__(
        self,
        *,
        endpoint_url: str,
        region: str,
        bucket: str,
        access_key_id: str,
        secret_access_key: str,
        public_base_url: str,
    ) -> None:
        self._bucket = bucket.strip()
        self._endpoint_url = endpoint_url.strip().rstrip("/")
        self._public_base_url = public_base_url.strip().rstrip("/")
        self._client: Any = boto3.client(
            "s3",
            endpoint_url=self._endpoint_url or None,
            region_name=region.strip() or "auto",
            aws_access_key_id=access_key_id,
            aws_secret_access_key=secret_access_key,
            config=BotoConfig(
                connect_timeout=5,
                read_timeout=15,
                retries={"max_attempts": 2, "mode": "standard"},
            ),
        )

    def _build_public_url(self, key: str) -> str:
        if self._public_base_url:
            return f"{self._public_base_url}/{key}"
        if self._endpoint_url:
            return f"{self._endpoint_url}/{self._bucket}/{key}"
        return f"https://{self._bucket}.s3.amazonaws.com/{key}"

    def _put_sync(
        self,
        key: str,
        data: bytes,
        content_type: str,
        cache_control: str,
    ) -> None:
        self._client.put_object(
            Bucket=self._bucket,
            Key=key,
            Body=data,
            ContentType=content_type,
            CacheControl=cache_control,
        )

    def _delete_sync(self, key: str) -> None:
        self._client.delete_object(Bucket=self._bucket, Key=key)

    async def upload_bytes(
        self,
        *,
        key: str,
        data: bytes,
        content_type: str,
        cache_control: str,
    ) -> str:
        clean_key = key.lstrip("/")
        try:
            await asyncio.to_thread(self._put_sync, clean_key, data, content_type, cache_control)
        except (ClientError, BotoCoreError) as exc:
            log_json_event(
                logger,
                "storage.s3.upload_failed",
                key=clean_key,
                error_type=type(exc).__name__,
            )
            raise StorageError(
                "Failed to upload image to object storage.",
                status_code=502,
            ) from exc
        return self._build_public_url(clean_key)

    async def delete_object(self, *, key: str) -> None:
        clean_key = key.lstrip("/")
        try:
            await asyncio.to_thread(self._delete_sync, clean_key)
        except (ClientError, BotoCoreError) as exc:
            log_json_event(
                logger,
                "storage.s3.delete_failed",
                key=clean_key,
                error_type=type(exc).__name__,
            )
            raise StorageError(
                "Failed to delete image from object storage.",
                status_code=502,
            ) from exc


class LocalDiskStorageAdapter:
    """Dev-only local filesystem adapter rooted inside backend/media/."""

    def __init__(self, *, media_root: Path, api_origin: str = "") -> None:
        self._media_root = media_root.resolve()
        self._api_origin = api_origin.strip().rstrip("/")

    def _resolve_safe_path(self, key: str) -> tuple[Path, str]:
        raw = key.strip()
        if (
            not raw
            or "\x00" in raw
            or raw.startswith(("/", "\\"))
            or "\\" in raw
            or ":" in raw
        ):
            raise StorageError("Invalid storage key.", status_code=400)

        rel = Path(raw)
        if rel.is_absolute() or ".." in rel.parts or any(part in {"", "."} for part in rel.parts):
            raise StorageError("Invalid storage key.", status_code=400)

        resolved = (self._media_root / rel).resolve()
        if not resolved.is_relative_to(self._media_root) or resolved == self._media_root:
            raise StorageError("Invalid storage key.", status_code=400)

        return resolved, "/".join(rel.parts)

    def _write_sync(self, target: Path, data: bytes) -> None:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)

    def _unlink_sync(self, target: Path) -> None:
        if target.exists() and target.is_file():
            target.unlink()

    async def upload_bytes(
        self,
        *,
        key: str,
        data: bytes,
        content_type: str,
        cache_control: str,
    ) -> str:
        _ = (content_type, cache_control)
        target, normalized_key = self._resolve_safe_path(key)
        await asyncio.to_thread(self._write_sync, target, data)
        if self._api_origin:
            return f"{self._api_origin}/media/{normalized_key}"
        return f"/media/{normalized_key}"

    async def delete_object(self, *, key: str) -> None:
        target, _ = self._resolve_safe_path(key)
        await asyncio.to_thread(self._unlink_sync, target)


@lru_cache(maxsize=4)
def _get_cached_s3_adapter(
    endpoint_url: str,
    region: str,
    bucket: str,
    access_key_id: str,
    secret_access_key: str,
    public_base_url: str,
) -> S3StorageAdapter:
    return S3StorageAdapter(
        endpoint_url=endpoint_url,
        region=region,
        bucket=bucket,
        access_key_id=access_key_id,
        secret_access_key=secret_access_key,
        public_base_url=public_base_url,
    )


def get_storage_adapter(settings: Settings) -> StorageInterface:
    """Return S3 adapter when configured, local adapter in local dev, or 503 otherwise."""
    has_s3 = bool(
        settings.STORAGE_BUCKET.strip()
        and settings.STORAGE_ACCESS_KEY_ID.strip()
        and settings.STORAGE_SECRET_ACCESS_KEY.strip()
    )
    if has_s3:
        return _get_cached_s3_adapter(
            settings.STORAGE_ENDPOINT_URL,
            settings.STORAGE_REGION,
            settings.STORAGE_BUCKET,
            settings.STORAGE_ACCESS_KEY_ID,
            settings.STORAGE_SECRET_ACCESS_KEY,
            settings.STORAGE_PUBLIC_BASE_URL,
        )

    if settings.APP_ENV == "local":
        media_root = Path(__file__).resolve().parent.parent / "media"
        return LocalDiskStorageAdapter(
            media_root=media_root,
            api_origin=settings.API_ORIGIN,
        )

    raise StorageError(
        "Object storage is not configured for this environment.",
        status_code=503,
    )


def get_storage_dependency(
    settings: Annotated[Settings, Depends(get_settings)],
) -> StorageInterface:
    """FastAPI dependency resolving the active StorageInterface."""
    return get_storage_adapter(settings)

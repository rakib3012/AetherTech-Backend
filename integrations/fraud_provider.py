"""Fraud / delivery-ratio provider interface, cache-aside wrapper, and test fake."""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Annotated, Any, Protocol

import httpx
from fastapi import Depends

from core.config import Settings, get_settings
from core.exceptions import IntegrationError
from core.security import mask_phone
from integrations.http_client import AsyncHttpClient
from utils.helpers import log_json_event

logger = logging.getLogger("aethertech.integrations.fraud")

FAIL_OPEN_NOTE = "Fraud provider unavailable; fell back to internal risk score."


def _utc_now() -> datetime:
    return datetime.now(UTC)


def compute_delivery_ratio(
    *,
    total_parcels: int,
    delivered_parcels: int,
) -> Decimal | None:
    """Compute delivery ratio percentage (0.00-100.00) using Decimal arithmetic."""
    if total_parcels <= 0:
        return None
    clamped_delivered = max(0, min(delivered_parcels, total_parcels))
    return (
        (Decimal(clamped_delivered) * Decimal("100")) / Decimal(total_parcels)
    ).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


@dataclass(frozen=True, slots=True)
class FraudCheckResult:
    """Normalized delivery-ratio / fraud lookup DTO."""

    phone: str
    total_parcels: int
    delivered_parcels: int
    cancelled_parcels: int
    delivery_ratio: Decimal | None
    provider_name: str
    raw_payload: dict[str, Any]
    checked_at: datetime
    from_cache: bool = False
    failed_open: bool = False
    note: str | None = None


class FraudProvider(Protocol):
    """Protocol abstracting external courier delivery-ratio / fraud checks."""

    async def check_phone(self, phone: str) -> FraudCheckResult:
        """Look up historical parcel delivery ratio for a normalized BD phone."""
        ...


class FraudCacheBackend(Protocol):
    """Protocol for cache-aside storage of fraud check results."""

    async def get(self, phone: str) -> FraudCheckResult | None:
        """Return a non-expired cached FraudCheckResult, or None on miss/expiry."""
        ...

    async def set(
        self,
        phone: str,
        result: FraudCheckResult,
        ttl_seconds: int,
    ) -> None:
        """Store a FraudCheckResult for ttl_seconds."""
        ...


class InMemoryFraudCache:
    """In-memory UTC TTL cache backend with injectable clock for deterministic tests."""

    def __init__(self, *, clock: Callable[[], datetime] | None = None) -> None:
        self._clock = clock or _utc_now
        self._entries: dict[str, tuple[FraudCheckResult, datetime]] = {}

    async def get(self, phone: str) -> FraudCheckResult | None:
        """Return cached entry if present and unexpired; otherwise evict and return None."""
        entry = self._entries.get(phone)
        if entry is None:
            return None
        result, expires_at = entry
        if self._clock() >= expires_at:
            self._entries.pop(phone, None)
            return None
        return result

    async def set(
        self,
        phone: str,
        result: FraudCheckResult,
        ttl_seconds: int,
    ) -> None:
        """Store entry with UTC expiration timestamp."""
        if ttl_seconds <= 0:
            return
        expires_at = self._clock() + timedelta(seconds=ttl_seconds)
        self._entries[phone] = (result, expires_at)


class CachedFraudProvider:
    """Cache-aside and fail-open wrapper around any FraudProvider."""

    def __init__(
        self,
        *,
        provider: FraudProvider,
        cache: FraudCacheBackend,
        ttl_seconds: int = 86400,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._provider = provider
        self._cache = cache
        self._ttl_seconds = ttl_seconds
        self._clock = clock or _utc_now

    async def check_phone(self, phone: str) -> FraudCheckResult:
        """Check cache first, call provider on miss, and fail open on any provider error."""
        normalized_phone = phone.strip()
        cached = await self._cache.get(normalized_phone)
        if cached is not None:
            return replace(cached, from_cache=True)

        try:
            result = await self._provider.check_phone(normalized_phone)
        except (IntegrationError, httpx.HTTPError, TimeoutError) as exc:
            log_json_event(
                logger,
                "fraud_provider.failed_open",
                phone=mask_phone(normalized_phone),
                error_type=type(exc).__name__,
            )
            return FraudCheckResult(
                phone=normalized_phone,
                total_parcels=0,
                delivered_parcels=0,
                cancelled_parcels=0,
                delivery_ratio=None,
                provider_name="fallback",
                raw_payload={},
                checked_at=self._clock(),
                from_cache=False,
                failed_open=True,
                note=FAIL_OPEN_NOTE,
            )

        if not result.failed_open:
            await self._cache.set(normalized_phone, result, self._ttl_seconds)
        return result


class HttpFraudProvider:
    """Env-driven HTTP fraud/delivery-ratio provider (vendor specifics marked OPEN CONTRACT)."""

    def __init__(
        self,
        *,
        base_url: str,
        api_key: str,
        timeout_seconds: float = 5.0,
        provider_name: str = "http_fraud_provider",
        transport: httpx.AsyncBaseTransport | None = None,
        backoff_base_seconds: float = 0.1,
    ) -> None:
        self._base_url = base_url.strip().rstrip("/")
        self._api_key = api_key.strip()
        self._timeout_seconds = timeout_seconds
        self._provider_name = provider_name
        self._transport = transport
        self._backoff_base_seconds = backoff_base_seconds

    def _build_client(self) -> AsyncHttpClient:
        if not self._base_url or not self._api_key:
            raise IntegrationError(
                "Fraud provider integration is not configured.",
                status_code=503,
                code="integration_unconfigured",
                provider=self._provider_name,
            )
        return AsyncHttpClient(
            base_url=self._base_url,
            provider_name=self._provider_name,
            timeout_seconds=self._timeout_seconds,
            default_headers={
                "X-API-Key": self._api_key,
                "Accept": "application/json",
            },
            transport=self._transport,
            backoff_base_seconds=self._backoff_base_seconds,
        )

    async def check_phone(self, phone: str) -> FraudCheckResult:
        """Query the configured fraud provider endpoint and normalize parcel counts."""
        client = self._build_client()
        normalized_phone = phone.strip()
        data = await client.get_json("/check", params={"phone": normalized_phone})

        source: dict[str, Any] = data
        nested = data.get("data")
        if isinstance(nested, dict):
            source = nested

        total_parcels = self._parse_non_negative_int(source.get("total_parcels", 0))
        delivered_parcels = self._parse_non_negative_int(source.get("delivered_parcels", 0))
        cancelled_parcels = self._parse_non_negative_int(source.get("cancelled_parcels", 0))

        return FraudCheckResult(
            phone=normalized_phone,
            total_parcels=total_parcels,
            delivered_parcels=delivered_parcels,
            cancelled_parcels=cancelled_parcels,
            delivery_ratio=compute_delivery_ratio(
                total_parcels=total_parcels,
                delivered_parcels=delivered_parcels,
            ),
            provider_name=self._provider_name,
            raw_payload=data,
            checked_at=_utc_now(),
            from_cache=False,
            failed_open=False,
            note=None,
        )

    @staticmethod
    def _parse_non_negative_int(raw_value: Any) -> int:
        try:
            parsed = int(raw_value)
        except (TypeError, ValueError) as exc:
            raise IntegrationError(
                "Fraud provider returned non-integer parcel counts.",
                status_code=502,
                code="integration_invalid_response",
                provider="fraud_provider",
            ) from exc
        return max(0, parsed)


class FakeFraudProvider:
    """In-memory deterministic FraudProvider for unit and integration tests."""

    def __init__(
        self,
        *,
        responses: dict[str, FraudCheckResult] | None = None,
    ) -> None:
        self._responses: dict[str, FraudCheckResult] = dict(responses or {})
        self._error: Exception | None = None
        self.call_count: int = 0
        self.calls: list[str] = []

    def set_result(self, phone: str, result: FraudCheckResult) -> None:
        """Register a deterministic FraudCheckResult for a phone number."""
        self._responses[phone.strip()] = result

    def set_error(self, error: Exception | None) -> None:
        """Configure an exception to raise on check_phone calls."""
        self._error = error

    async def check_phone(self, phone: str) -> FraudCheckResult:
        """Return configured result or default empty history, tracking call counts."""
        normalized_phone = phone.strip()
        self.call_count += 1
        self.calls.append(normalized_phone)
        if self._error is not None:
            raise self._error

        configured = self._responses.get(normalized_phone)
        if configured is not None:
            return configured

        return FraudCheckResult(
            phone=normalized_phone,
            total_parcels=0,
            delivered_parcels=0,
            cancelled_parcels=0,
            delivery_ratio=None,
            provider_name="fake_fraud_provider",
            raw_payload={},
            checked_at=_utc_now(),
            from_cache=False,
            failed_open=False,
            note=None,
        )


_DEFAULT_FRAUD_CACHE = InMemoryFraudCache()


def get_raw_fraud_provider(settings: Settings) -> FraudProvider:
    """Return an uncached HttpFraudProvider so the DB-backed cache is authoritative."""
    return HttpFraudProvider(
        base_url=settings.FRAUD_PROVIDER_BASE_URL,
        api_key=settings.FRAUD_API_KEY,
        timeout_seconds=settings.FRAUD_TIMEOUT_SECONDS,
    )


def get_fraud_provider_dependency(
    settings: Annotated[Settings, Depends(get_settings)],
) -> FraudProvider:
    """FastAPI dependency returning the raw FraudProvider for DB cache-aside lookups."""
    return get_raw_fraud_provider(settings)


def get_fraud_provider(settings: Settings) -> FraudProvider:
    """Return a CachedFraudProvider wrapping the env-driven HttpFraudProvider."""
    http_provider = get_raw_fraud_provider(settings)
    return CachedFraudProvider(
        provider=http_provider,
        cache=_DEFAULT_FRAUD_CACHE,
        ttl_seconds=settings.FRAUD_CACHE_TTL_SECONDS,
    )

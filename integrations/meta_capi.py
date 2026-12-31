"""Meta Conversions API (CAPI) adapter, normalization/hashing helpers, and test fake."""

from __future__ import annotations

import hashlib
import re
import unicodedata
from abc import ABC, abstractmethod
from dataclasses import dataclass
from decimal import Decimal
from typing import Annotated, Any

import httpx
from fastapi import Depends

from core.config import Settings, get_settings
from core.exceptions import IntegrationError
from integrations.http_client import AsyncHttpClient

_NON_DIGITS_RE = re.compile(r"\D+")
_NON_ALNUM_ASCII_RE = re.compile(r"[^a-z0-9]+")
_NON_ALPHA_ASCII_RE = re.compile(r"[^a-z]+")
_META_GRAPH_BASE_URL = "https://graph.facebook.com"


def normalize_meta_phone(phone: str) -> str | None:
    """Normalize a phone number per Meta CAPI spec: digits only with country code, no leading 0."""
    digits = _NON_DIGITS_RE.sub("", phone.strip())
    if not digits:
        return None
    if len(digits) == 11 and digits.startswith("01"):
        return f"88{digits}"
    cleaned = digits.lstrip("0")
    return cleaned or None


def hash_meta_phone(phone: str) -> str | None:
    """Return lowercase SHA-256 hex digest of a Meta-normalized phone number."""
    normalized = normalize_meta_phone(phone)
    if normalized is None:
        return None
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def normalize_meta_city(city: str) -> str | None:
    """Normalize city/district per Meta CAPI spec: lowercase, no spaces or punctuation."""
    stripped = city.strip()
    if not stripped:
        return None
    ascii_text = (
        unicodedata.normalize("NFKD", stripped)
        .encode("ascii", "ignore")
        .decode("ascii")
        .lower()
    )
    cleaned = _NON_ALNUM_ASCII_RE.sub("", ascii_text)
    return cleaned or None


def hash_meta_city(city: str) -> str | None:
    """Return lowercase SHA-256 hex digest of a Meta-normalized city/district."""
    normalized = normalize_meta_city(city)
    if normalized is None:
        return None
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def hash_meta_country(country_code: str) -> str | None:
    """Return lowercase SHA-256 hex digest of a 2-letter ISO country code."""
    cleaned = _NON_ALPHA_ASCII_RE.sub("", country_code.strip().lower())
    if len(cleaned) != 2:
        return None
    return hashlib.sha256(cleaned.encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class MetaPurchaseEventInput:
    """Normalized server-side Purchase event input for Meta Conversions API."""

    pixel_id: str
    event_id: str
    event_time: int
    phone: str
    city: str
    order_number: str
    value: Decimal
    currency: str = "BDT"
    content_ids: tuple[str, ...] = ()
    num_items: int = 1
    fbp: str | None = None
    fbc: str | None = None
    client_ip_address: str | None = None
    client_user_agent: str | None = None
    event_source_url: str | None = None
    country_code: str = "bd"
    test_event_code: str | None = None


@dataclass(frozen=True, slots=True)
class MetaCapiSendResult:
    """Parsed result returned by Meta Graph API events endpoint."""

    events_received: int
    fbtrace_id: str | None
    raw_payload: dict[str, Any]


def build_purchase_event_payload(event: MetaPurchaseEventInput) -> dict[str, Any]:
    """Construct the Meta Graph API Conversions API JSON request payload."""
    user_data: dict[str, Any] = {}

    hashed_phone = hash_meta_phone(event.phone)
    if hashed_phone is not None:
        user_data["ph"] = [hashed_phone]

    hashed_city = hash_meta_city(event.city)
    if hashed_city is not None:
        user_data["ct"] = [hashed_city]

    hashed_country = hash_meta_country(event.country_code)
    if hashed_country is not None:
        user_data["country"] = [hashed_country]

    if event.fbp and event.fbp.strip():
        user_data["fbp"] = event.fbp.strip()
    if event.fbc and event.fbc.strip():
        user_data["fbc"] = event.fbc.strip()
    if event.client_ip_address and event.client_ip_address.strip():
        user_data["client_ip_address"] = event.client_ip_address.strip()
    if event.client_user_agent and event.client_user_agent.strip():
        user_data["client_user_agent"] = event.client_user_agent.strip()

    custom_data: dict[str, Any] = {
        "currency": event.currency.strip().upper() or "BDT",
        "value": float(event.value.quantize(Decimal("0.01"))),
        "content_type": "product",
        "content_ids": list(event.content_ids),
        "num_items": event.num_items,
        "order_id": event.order_number,
    }

    event_body: dict[str, Any] = {
        "event_name": "Purchase",
        "event_time": event.event_time,
        "event_id": event.event_id,
        "action_source": "website",
        "user_data": user_data,
        "custom_data": custom_data,
    }
    if event.event_source_url and event.event_source_url.strip():
        event_body["event_source_url"] = event.event_source_url.strip()

    payload: dict[str, Any] = {"data": [event_body]}
    if event.test_event_code and event.test_event_code.strip():
        payload["test_event_code"] = event.test_event_code.strip()

    return payload


class MetaCapiInterface(ABC):
    """Abstract interface for Meta Conversions API event dispatch."""

    @abstractmethod
    async def send_purchase_event(
        self,
        event: MetaPurchaseEventInput,
    ) -> MetaCapiSendResult:
        """Send a server-side Purchase event to Meta Conversions API."""


class MetaCapiAdapter(MetaCapiInterface):
    """HTTP adapter for Meta Graph API Conversions API."""

    def __init__(
        self,
        *,
        access_token: str,
        api_version: str = "v21.0",
        timeout_seconds: float = 5.0,
        base_url: str = _META_GRAPH_BASE_URL,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._access_token = access_token.strip()
        self._api_version = api_version.strip().strip("/") or "v21.0"
        self._timeout_seconds = timeout_seconds
        self._base_url = base_url.strip().rstrip("/") or _META_GRAPH_BASE_URL
        self._transport = transport

    def _build_client(self) -> AsyncHttpClient:
        if not self._access_token:
            raise IntegrationError(
                "Meta Conversions API access token is not configured.",
                status_code=503,
                code="integration_unconfigured",
                provider="meta_capi",
            )
        return AsyncHttpClient(
            base_url=self._base_url,
            provider_name="meta_capi",
            timeout_seconds=self._timeout_seconds,
            max_retries=0,
            default_headers={
                "Authorization": f"Bearer {self._access_token}",
                "Content-Type": "application/json",
            },
            transport=self._transport,
        )

    async def send_purchase_event(
        self,
        event: MetaPurchaseEventInput,
    ) -> MetaCapiSendResult:
        """Send a non-retried POST request to Meta Graph API /{version}/{pixel_id}/events."""
        pixel_id = event.pixel_id.strip()
        if not pixel_id:
            raise IntegrationError(
                "Meta Pixel ID is required to send CAPI events.",
                status_code=503,
                code="integration_unconfigured",
                provider="meta_capi",
            )
        client = self._build_client()
        payload = build_purchase_event_payload(event)
        data = await client.post_json(
            f"/{self._api_version}/{pixel_id}/events",
            json_body=payload,
        )
        raw_received = data.get("events_received", 0)
        events_received = raw_received if isinstance(raw_received, int) else 0
        raw_trace = data.get("fbtrace_id")
        fbtrace_id = str(raw_trace) if raw_trace is not None else None
        return MetaCapiSendResult(
            events_received=events_received,
            fbtrace_id=fbtrace_id,
            raw_payload=data,
        )


class FakeMetaCapiAdapter(MetaCapiInterface):
    """In-memory recording adapter for deterministic Meta CAPI tests."""

    def __init__(self, *, should_fail: bool = False) -> None:
        self.should_fail = should_fail
        self.sent_events: list[dict[str, Any]] = []

    async def send_purchase_event(
        self,
        event: MetaPurchaseEventInput,
    ) -> MetaCapiSendResult:
        """Record the exact Graph API payload or raise a simulated IntegrationError."""
        if self.should_fail:
            raise IntegrationError(
                "Simulated Meta CAPI failure.",
                status_code=502,
                code="integration_upstream_error",
                provider="meta_capi",
            )
        payload = build_purchase_event_payload(event)
        self.sent_events.append(
            {
                "pixel_id": event.pixel_id,
                "payload": payload,
            }
        )
        return MetaCapiSendResult(
            events_received=1,
            fbtrace_id="fake-fbtrace-id",
            raw_payload={"events_received": 1, "fbtrace_id": "fake-fbtrace-id"},
        )


def is_meta_capi_configured(settings: Settings) -> bool:
    """Return True when META_CAPI_ACCESS_TOKEN is configured in environment settings."""
    return bool(settings.META_CAPI_ACCESS_TOKEN.strip())


def get_meta_capi_dependency(
    settings: Annotated[Settings, Depends(get_settings)],
) -> MetaCapiInterface | None:
    """FastAPI dependency returning a configured MetaCapiAdapter or None when unconfigured."""
    if not is_meta_capi_configured(settings):
        return None
    return MetaCapiAdapter(
        access_token=settings.META_CAPI_ACCESS_TOKEN,
        api_version=settings.META_CAPI_API_VERSION,
        timeout_seconds=settings.META_CAPI_TIMEOUT_SECONDS,
    )

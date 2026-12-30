"""Courier adapter interface, Steadfast implementation, and deterministic test fake."""

from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import Decimal
from typing import Annotated, Any, Protocol

import httpx
from fastapi import Depends

from core.config import Settings, get_settings
from core.exceptions import IntegrationError
from integrations.http_client import AsyncHttpClient

_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]+")

# Authoritative 11-value Steadfast Packzy delivery_status mapping.
# See docs/integrations/steadfast.md Section 5.
STEADFAST_STATUS_MAP: dict[str, str] = {
    "in_review": "Sent to courier",
    "pending": "Shipped",
    "hold": "Hold",
    "delivered_approval_pending": "Shipped",
    "delivered": "Delivered",
    "partial_delivered_approval_pending": "Hold",
    "partial_delivered": "Hold",
    "cancelled_approval_pending": "Hold",
    "cancelled": "Returned",
    "unknown_approval_pending": "Hold",
    "unknown": "Hold",
}


def map_steadfast_status(raw_status: str) -> str | None:
    """Map a raw Steadfast delivery_status to an AetherTech order status, or None if unknown."""
    normalized = raw_status.strip().lower()
    return STEADFAST_STATUS_MAP.get(normalized)


def _sanitize_text(value: str, *, max_length: int) -> str:
    cleaned = _CONTROL_CHARS_RE.sub(" ", value).strip()
    return cleaned[:max_length]


@dataclass(frozen=True, slots=True)
class ConsignmentCreateRequest:
    """Normalized request DTO for creating a courier consignment."""

    invoice: str
    recipient_name: str
    recipient_phone: str
    recipient_address: str
    cod_amount: Decimal
    note: str | None = None


@dataclass(frozen=True, slots=True)
class ConsignmentResult:
    """Normalized result DTO returned after creating a courier consignment."""

    consignment_id: str
    tracking_code: str
    raw_status: str
    mapped_status: str | None
    raw_payload: dict[str, Any]


@dataclass(frozen=True, slots=True)
class ConsignmentStatusResult:
    """Normalized result DTO returned when checking courier delivery status."""

    consignment_id: str
    raw_status: str
    mapped_status: str | None
    raw_payload: dict[str, Any]


class CourierInterface(Protocol):
    """Protocol abstracting courier consignment booking and status polling."""

    async def create_consignment(
        self,
        request: ConsignmentCreateRequest,
    ) -> ConsignmentResult:
        """Create a new consignment with the courier."""
        ...

    async def get_status_by_cid(self, consignment_id: str) -> ConsignmentStatusResult:
        """Fetch courier delivery status by consignment ID."""
        ...

    async def get_status_by_invoice(self, invoice: str) -> ConsignmentStatusResult:
        """Fetch courier delivery status by merchant invoice/order number."""
        ...


class SteadfastCourierAdapter:
    """Steadfast Courier (Packzy) HTTP adapter implementing CourierInterface."""

    def __init__(
        self,
        *,
        base_url: str,
        api_key: str,
        secret_key: str,
        timeout_seconds: float = 10.0,
        transport: httpx.AsyncBaseTransport | None = None,
        backoff_base_seconds: float = 0.1,
    ) -> None:
        self._base_url = base_url.strip().rstrip("/")
        self._api_key = api_key.strip()
        self._secret_key = secret_key.strip()
        self._timeout_seconds = timeout_seconds
        self._transport = transport
        self._backoff_base_seconds = backoff_base_seconds

    def _build_client(self) -> AsyncHttpClient:
        if not self._base_url or not self._api_key or not self._secret_key:
            raise IntegrationError(
                "Steadfast courier integration is not configured.",
                status_code=503,
                code="integration_unconfigured",
                provider="steadfast",
            )
        return AsyncHttpClient(
            base_url=self._base_url,
            provider_name="steadfast",
            timeout_seconds=self._timeout_seconds,
            default_headers={
                "Api-Key": self._api_key,
                "Secret-Key": self._secret_key,
                "Content-Type": "application/json",
            },
            transport=self._transport,
            backoff_base_seconds=self._backoff_base_seconds,
        )

    async def create_consignment(
        self,
        request: ConsignmentCreateRequest,
    ) -> ConsignmentResult:
        """Book a new consignment via POST /create_order (never auto-retried)."""
        client = self._build_client()
        payload: dict[str, Any] = {
            "invoice": _sanitize_text(request.invoice, max_length=64),
            "recipient_name": _sanitize_text(request.recipient_name, max_length=100),
            "recipient_phone": request.recipient_phone.strip(),
            "recipient_address": _sanitize_text(request.recipient_address, max_length=250),
            "cod_amount": str(request.cod_amount.quantize(Decimal("0.01"))),
        }
        if request.note and request.note.strip():
            payload["note"] = _sanitize_text(request.note, max_length=250)

        data = await client.post_json("/create_order", json_body=payload)
        consignment = data.get("consignment")
        if not isinstance(consignment, dict):
            raise IntegrationError(
                "Steadfast create_order response missing consignment object.",
                status_code=502,
                code="integration_invalid_response",
                provider="steadfast",
            )

        consignment_id = str(consignment.get("consignment_id", "")).strip()
        tracking_code = str(consignment.get("tracking_code", "")).strip()
        raw_status = str(consignment.get("status", "in_review")).strip()

        if not consignment_id or not tracking_code:
            raise IntegrationError(
                "Steadfast create_order response missing consignment_id or tracking_code.",
                status_code=502,
                code="integration_invalid_response",
                provider="steadfast",
            )

        return ConsignmentResult(
            consignment_id=consignment_id,
            tracking_code=tracking_code,
            raw_status=raw_status,
            mapped_status=map_steadfast_status(raw_status),
            raw_payload=data,
        )

    async def get_status_by_cid(self, consignment_id: str) -> ConsignmentStatusResult:
        """Fetch delivery status via GET /status_by_cid/{consignment_id}."""
        client = self._build_client()
        clean_cid = consignment_id.strip()
        data = await client.get_json(f"/status_by_cid/{clean_cid}")
        return self._parse_status_response(consignment_id=clean_cid, data=data)

    async def get_status_by_invoice(self, invoice: str) -> ConsignmentStatusResult:
        """Fetch delivery status via GET /status_by_invoice/{invoice}."""
        client = self._build_client()
        clean_invoice = invoice.strip()
        data = await client.get_json(f"/status_by_invoice/{clean_invoice}")
        resolved_cid = str(data.get("consignment_id", clean_invoice)).strip() or clean_invoice
        return self._parse_status_response(consignment_id=resolved_cid, data=data)

    @staticmethod
    def _parse_status_response(
        *,
        consignment_id: str,
        data: dict[str, Any],
    ) -> ConsignmentStatusResult:
        raw_status = str(data.get("delivery_status", "")).strip()
        if not raw_status:
            raise IntegrationError(
                "Steadfast status response missing delivery_status.",
                status_code=502,
                code="integration_invalid_response",
                provider="steadfast",
            )
        return ConsignmentStatusResult(
            consignment_id=consignment_id,
            raw_status=raw_status,
            mapped_status=map_steadfast_status(raw_status),
            raw_payload=data,
        )


class FakeCourierAdapter:
    """In-memory deterministic CourierInterface for unit and integration tests."""

    def __init__(self) -> None:
        self._counter = 1000
        self._by_cid: dict[str, dict[str, Any]] = {}
        self._invoice_to_cid: dict[str, str] = {}
        self._error: Exception | None = None

    def set_error(self, error: Exception | None) -> None:
        """Configure an exception to be raised on subsequent adapter calls."""
        self._error = error

    def set_status(self, consignment_id: str, raw_status: str) -> None:
        """Update the stored raw courier status for an existing consignment."""
        record = self._by_cid.get(consignment_id)
        if record is None:
            raise KeyError(f"Unknown consignment_id: {consignment_id}")
        record["raw_status"] = raw_status

    def _raise_if_error(self) -> None:
        if self._error is not None:
            raise self._error

    async def create_consignment(
        self,
        request: ConsignmentCreateRequest,
    ) -> ConsignmentResult:
        """Store a deterministic consignment in memory."""
        self._raise_if_error()
        self._counter += 1
        cid = str(self._counter)
        tracking_code = f"FAKE-{cid}"
        raw_status = "in_review"
        raw_payload: dict[str, Any] = {
            "status": 200,
            "consignment": {
                "consignment_id": cid,
                "invoice": request.invoice,
                "tracking_code": tracking_code,
                "cod_amount": str(request.cod_amount.quantize(Decimal("0.01"))),
                "status": raw_status,
            },
        }
        self._by_cid[cid] = {
            "consignment_id": cid,
            "invoice": request.invoice,
            "tracking_code": tracking_code,
            "raw_status": raw_status,
            "raw_payload": raw_payload,
        }
        self._invoice_to_cid[request.invoice] = cid
        return ConsignmentResult(
            consignment_id=cid,
            tracking_code=tracking_code,
            raw_status=raw_status,
            mapped_status=map_steadfast_status(raw_status),
            raw_payload=raw_payload,
        )

    async def get_status_by_cid(self, consignment_id: str) -> ConsignmentStatusResult:
        """Return stored delivery status by consignment ID."""
        self._raise_if_error()
        record = self._by_cid.get(consignment_id)
        if record is None:
            raise IntegrationError(
                "Consignment not found.",
                status_code=404,
                code="integration_not_found",
                provider="fake_courier",
            )
        raw_status = str(record["raw_status"])
        return ConsignmentStatusResult(
            consignment_id=consignment_id,
            raw_status=raw_status,
            mapped_status=map_steadfast_status(raw_status),
            raw_payload={"status": 200, "delivery_status": raw_status},
        )

    async def get_status_by_invoice(self, invoice: str) -> ConsignmentStatusResult:
        """Return stored delivery status by invoice number."""
        self._raise_if_error()
        cid = self._invoice_to_cid.get(invoice)
        if cid is None:
            raise IntegrationError(
                "Invoice consignment not found.",
                status_code=404,
                code="integration_not_found",
                provider="fake_courier",
            )
        return await self.get_status_by_cid(cid)


def is_courier_configured(settings: Settings) -> bool:
    """Return True when Steadfast base URL and merchant credentials are configured."""
    return bool(
        settings.STEADFAST_BASE_URL.strip()
        and settings.STEADFAST_API_KEY.strip()
        and settings.STEADFAST_SECRET_KEY.strip()
    )


def get_courier_adapter(settings: Settings) -> CourierInterface:
    """Return the configured CourierInterface implementation."""
    return SteadfastCourierAdapter(
        base_url=settings.STEADFAST_BASE_URL,
        api_key=settings.STEADFAST_API_KEY,
        secret_key=settings.STEADFAST_SECRET_KEY,
        timeout_seconds=settings.STEADFAST_TIMEOUT_SECONDS,
    )


def get_courier_dependency(
    settings: Annotated[Settings, Depends(get_settings)],
) -> CourierInterface | None:
    """FastAPI dependency returning a configured courier adapter or None when unconfigured."""
    if not is_courier_configured(settings):
        return None
    return get_courier_adapter(settings)

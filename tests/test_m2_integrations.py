"""Unit tests for M2 integration adapters (Steadfast courier, fraud provider, HTTP client)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import httpx
import pytest

from core.config import Settings
from core.exceptions import IntegrationError
from integrations.fraud_provider import (
    FAIL_OPEN_NOTE,
    CachedFraudProvider,
    FakeFraudProvider,
    FraudCheckResult,
    HttpFraudProvider,
    InMemoryFraudCache,
    get_fraud_provider,
)
from integrations.steadfast import (
    STEADFAST_STATUS_MAP,
    ConsignmentCreateRequest,
    FakeCourierAdapter,
    SteadfastCourierAdapter,
    get_courier_adapter,
    map_steadfast_status,
)


class _MutableClock:
    def __init__(self, initial: datetime) -> None:
        self.now = initial

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: int) -> None:
        self.now = self.now + timedelta(seconds=seconds)


@pytest.mark.parametrize(
    ("raw_status", "expected"),
    [
        ("in_review", "Sent to courier"),
        ("pending", "Shipped"),
        ("hold", "Hold"),
        ("delivered_approval_pending", "Shipped"),
        ("delivered", "Delivered"),
        ("partial_delivered_approval_pending", "Hold"),
        ("partial_delivered", "Hold"),
        ("cancelled_approval_pending", "Hold"),
        ("cancelled", "Returned"),
        ("unknown_approval_pending", "Hold"),
        ("unknown", "Hold"),
        ("  DELIVERED  ", "Delivered"),
        ("In_Review", "Sent to courier"),
        ("unexpected_future_status", None),
        ("", None),
    ],
)
def test_map_steadfast_status_covers_all_11_values_and_fallbacks(
    raw_status: str,
    expected: str | None,
) -> None:
    """Verify exact 11-value Steadfast mapping plus case-insensitive and unknown fallback."""
    assert len(STEADFAST_STATUS_MAP) == 11
    assert map_steadfast_status(raw_status) == expected


@pytest.mark.anyio
async def test_fake_courier_adapter_lifecycle_and_error() -> None:
    """FakeCourierAdapter supports create, lookup by cid/invoice, status updates, and errors."""
    adapter = FakeCourierAdapter()
    created = await adapter.create_consignment(
        ConsignmentCreateRequest(
            invoice="AT-2026-0001",
            recipient_name="Test Buyer",
            recipient_phone="01711000001",
            recipient_address="House 10, Dhanmondi, Dhaka",
            cod_amount=Decimal("1560.00"),
            note="Call before delivery",
        )
    )
    assert created.consignment_id
    assert created.tracking_code.startswith("FAKE-")
    assert created.raw_status == "in_review"
    assert created.mapped_status == "Sent to courier"

    adapter.set_status(created.consignment_id, "delivered")

    by_cid = await adapter.get_status_by_cid(created.consignment_id)
    assert by_cid.raw_status == "delivered"
    assert by_cid.mapped_status == "Delivered"

    by_invoice = await adapter.get_status_by_invoice("AT-2026-0001")
    assert by_invoice.consignment_id == created.consignment_id
    assert by_invoice.mapped_status == "Delivered"

    adapter.set_error(IntegrationError("Simulated courier outage", status_code=503))
    with pytest.raises(IntegrationError) as exc_info:
        await adapter.get_status_by_cid(created.consignment_id)
    assert exc_info.value.status_code == 503


@pytest.mark.anyio
async def test_steadfast_adapter_create_and_headers() -> None:
    """SteadfastCourierAdapter sends Api-Key/Secret-Key headers and parses create_order."""
    captured: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["method"] = request.method
        captured["url"] = str(request.url)
        captured["api_key"] = request.headers.get("Api-Key")
        captured["secret_key"] = request.headers.get("Secret-Key")
        captured["body"] = request.content.decode("utf-8")
        return httpx.Response(
            200,
            json={
                "status": 200,
                "message": "Consignment has been created successfully.",
                "consignment": {
                    "consignment_id": 1424107,
                    "invoice": "AT-2026-0099",
                    "tracking_code": "15BAEB8A",
                    "status": "in_review",
                },
            },
        )

    adapter = SteadfastCourierAdapter(
        base_url="https://mock-steadfast.test/api/v1",
        api_key="test-api-key",
        secret_key="test-secret-key",
        transport=httpx.MockTransport(handler),
        backoff_base_seconds=0.0,
    )
    result = await adapter.create_consignment(
        ConsignmentCreateRequest(
            invoice="AT-2026-0099",
            recipient_name="Rafiqul Islam",
            recipient_phone="01712345678",
            recipient_address="House 12, Road 5, Uttara, Dhaka",
            cod_amount=Decimal("2450.50"),
            note="Fragile electronics",
        )
    )

    assert captured["method"] == "POST"
    assert captured["url"] == "https://mock-steadfast.test/api/v1/create_order"
    assert captured["api_key"] == "test-api-key"
    assert captured["secret_key"] == "test-secret-key"
    assert '"cod_amount": "2450.50"' in str(captured["body"]) or '"cod_amount":"2450.50"' in str(
        captured["body"]
    )
    assert result.consignment_id == "1424107"
    assert result.tracking_code == "15BAEB8A"
    assert result.raw_status == "in_review"
    assert result.mapped_status == "Sent to courier"


@pytest.mark.anyio
async def test_steadfast_get_retries_on_503_and_post_never_retries() -> None:
    """GET status retries transient 503; POST create_order NEVER retries on 503."""
    get_attempts = 0

    def get_handler(request: httpx.Request) -> httpx.Response:
        nonlocal get_attempts
        get_attempts += 1
        if get_attempts == 1:
            return httpx.Response(503, json={"message": "temporary outage"})
        return httpx.Response(200, json={"status": 200, "delivery_status": "pending"})

    get_adapter = SteadfastCourierAdapter(
        base_url="https://mock-steadfast.test/api/v1",
        api_key="k",
        secret_key="s",
        transport=httpx.MockTransport(get_handler),
        backoff_base_seconds=0.0,
    )
    status_result = await get_adapter.get_status_by_cid("1424107")
    assert get_attempts == 2
    assert status_result.raw_status == "pending"
    assert status_result.mapped_status == "Shipped"

    post_attempts = 0

    def post_handler(request: httpx.Request) -> httpx.Response:
        nonlocal post_attempts
        post_attempts += 1
        return httpx.Response(503, json={"message": "server busy"})

    post_adapter = SteadfastCourierAdapter(
        base_url="https://mock-steadfast.test/api/v1",
        api_key="k",
        secret_key="s",
        transport=httpx.MockTransport(post_handler),
        backoff_base_seconds=0.0,
    )
    with pytest.raises(IntegrationError) as exc_info:
        await post_adapter.create_consignment(
            ConsignmentCreateRequest(
                invoice="AT-2026-0100",
                recipient_name="Test",
                recipient_phone="01711111111",
                recipient_address="Dhaka",
                cod_amount=Decimal("500.00"),
            )
        )
    assert post_attempts == 1
    assert exc_info.value.code == "integration_upstream_error"


@pytest.mark.anyio
async def test_steadfast_auth_timeout_and_unconfigured_errors() -> None:
    """SteadfastCourierAdapter maps 401, timeout, and missing config to IntegrationError."""
    auth_adapter = SteadfastCourierAdapter(
        base_url="https://mock-steadfast.test/api/v1",
        api_key="bad",
        secret_key="bad",
        transport=httpx.MockTransport(lambda _req: httpx.Response(401, json={"error": "denied"})),
        backoff_base_seconds=0.0,
    )
    with pytest.raises(IntegrationError) as auth_exc:
        await auth_adapter.get_status_by_cid("123")
    assert auth_exc.value.code == "integration_auth_error"
    assert auth_exc.value.upstream_status == 401

    def timeout_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out", request=request)

    timeout_adapter = SteadfastCourierAdapter(
        base_url="https://mock-steadfast.test/api/v1",
        api_key="k",
        secret_key="s",
        transport=httpx.MockTransport(timeout_handler),
        backoff_base_seconds=0.0,
    )
    with pytest.raises(IntegrationError) as timeout_exc:
        await timeout_adapter.get_status_by_invoice("AT-1")
    assert timeout_exc.value.code == "integration_timeout"
    assert timeout_exc.value.status_code == 504

    unconfigured = SteadfastCourierAdapter(base_url="", api_key="", secret_key="")
    with pytest.raises(IntegrationError) as uncfg_exc:
        await unconfigured.get_status_by_cid("123")
    assert uncfg_exc.value.status_code == 503
    assert uncfg_exc.value.code == "integration_unconfigured"


@pytest.mark.anyio
async def test_cached_fraud_provider_hit_miss_ttl_and_fail_open() -> None:
    """CachedFraudProvider caches hits, respects TTL expiry, and fails open without caching."""
    clock = _MutableClock(datetime(2026, 5, 1, 12, 0, tzinfo=UTC))
    cache = InMemoryFraudCache(clock=clock)
    fake = FakeFraudProvider()
    phone = "01711223344"
    fake.set_result(
        phone,
        FraudCheckResult(
            phone=phone,
            total_parcels=10,
            delivered_parcels=8,
            cancelled_parcels=2,
            delivery_ratio=Decimal("80.00"),
            provider_name="fake_fraud_provider",
            raw_payload={"total": 10},
            checked_at=clock(),
        ),
    )

    cached_provider = CachedFraudProvider(
        provider=fake,
        cache=cache,
        ttl_seconds=86400,
        clock=clock,
    )

    # Cache miss -> provider called once
    first = await cached_provider.check_phone(phone)
    assert fake.call_count == 1
    assert first.from_cache is False
    assert first.failed_open is False
    assert first.delivery_ratio == Decimal("80.00")

    # Cache hit -> provider NOT called again
    clock.advance(3600)
    second = await cached_provider.check_phone(phone)
    assert fake.call_count == 1
    assert second.from_cache is True
    assert second.delivery_ratio == Decimal("80.00")

    # TTL expired -> provider called again
    clock.advance(86400)
    third = await cached_provider.check_phone(phone)
    assert fake.call_count == 2
    assert third.from_cache is False

    # Provider timeout/failure -> fail-open & NOT cached
    fail_phone = "01811223344"
    fake.set_error(IntegrationError("upstream down", status_code=504, code="integration_timeout"))
    failed = await cached_provider.check_phone(fail_phone)
    assert failed.failed_open is True
    assert failed.from_cache is False
    assert failed.delivery_ratio is None
    assert failed.note == FAIL_OPEN_NOTE
    assert fake.call_count == 3

    # Clear error -> next call recovers immediately because fail-open was NOT cached
    fake.set_error(None)
    recovered = await cached_provider.check_phone(fail_phone)
    assert fake.call_count == 4
    assert recovered.failed_open is False


@pytest.mark.anyio
async def test_http_fraud_provider_and_unconfigured_fail_open(test_settings: Settings) -> None:
    """HttpFraudProvider uses env URL/API key, computes Decimal ratio, and fails open safely."""
    captured: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["api_key"] = request.headers.get("X-API-Key")
        return httpx.Response(
            200,
            json={
                "data": {
                    "total_parcels": 3,
                    "delivered_parcels": 2,
                    "cancelled_parcels": 1,
                }
            },
        )

    provider = HttpFraudProvider(
        base_url="https://mock-fraud.test/api",
        api_key="fraud-secret-key",
        transport=httpx.MockTransport(handler),
        backoff_base_seconds=0.0,
    )
    result = await provider.check_phone("01911000000")
    assert captured["url"] == "https://mock-fraud.test/api/check?phone=01911000000"
    assert captured["api_key"] == "fraud-secret-key"
    assert isinstance(result.delivery_ratio, Decimal)
    assert result.delivery_ratio == Decimal("66.67")
    assert result.total_parcels == 3
    assert result.delivered_parcels == 2
    assert result.cancelled_parcels == 1

    # Unconfigured via factory fails open cleanly through CachedFraudProvider
    wrapped = get_fraud_provider(test_settings)
    fallback_result = await wrapped.check_phone("01911000009")
    assert fallback_result.failed_open is True
    assert fallback_result.delivery_ratio is None
    assert fallback_result.note == FAIL_OPEN_NOTE

    # Courier factory also returns SteadfastCourierAdapter from Settings
    courier = get_courier_adapter(test_settings)
    assert isinstance(courier, SteadfastCourierAdapter)


def test_no_hardcoded_provider_urls_or_secrets_in_integrations() -> None:
    """Ensure backend/integrations/*.py contain zero hard-coded provider URLs or secrets."""
    integrations_dir = Path(__file__).resolve().parent.parent / "integrations"
    forbidden_substrings = (
        "packzy.com",
        "steadfast.com.bd",
        "smartposbd",
        "bdcourier",
        "fraudbd",
    )
    for py_file in integrations_dir.glob("*.py"):
        content = py_file.read_text(encoding="utf-8").lower()
        for forbidden in forbidden_substrings:
            assert forbidden not in content, f"Hard-coded '{forbidden}' found in {py_file.name}"

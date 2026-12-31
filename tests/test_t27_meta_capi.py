"""Tests for T27: Meta Conversions API (CAPI) hashing, order dispatch, fail-open, and settings."""

from __future__ import annotations

import hashlib
from decimal import Decimal
from typing import Any

import httpx
import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from core.config import Settings, get_settings
from core.constants import (
    CSRF_HEADER_NAME,
    ROLE_ADMIN,
    ROLE_OPERATOR,
    ROLE_SUPER_ADMIN,
)
from core.database import get_db
from core.security import rate_limiter
from integrations.meta_capi import (
    FakeMetaCapiAdapter,
    MetaCapiAdapter,
    MetaPurchaseEventInput,
    get_meta_capi_dependency,
    hash_meta_city,
    hash_meta_country,
    hash_meta_phone,
    normalize_meta_city,
    normalize_meta_phone,
)
from main import create_app
from models.audit_log import AuditLog
from models.blacklist import BlacklistEntry
from models.category import Category
from models.order import Order
from models.product import Product
from models.product_variant import ProductVariant
from services import settings_service
from tests.conftest import make_admin

pytestmark = pytest.mark.anyio


async def _seed_variant(
    db: AsyncSession,
    *,
    slug: str,
    sku: str,
    price: str = "1250.00",
    stock: int = 10,
) -> ProductVariant:
    category = Category(name="Audio", slug=f"cat-{slug}", is_active=True, sort_order=0)
    db.add(category)
    await db.flush()
    product = Product(
        name=f"Product {slug}",
        slug=slug,
        category_id=category.id,
        product_type="single",
        price=Decimal(price),
        specs={"color": "Black"},
        is_active=True,
    )
    db.add(product)
    await db.flush()
    variant = ProductVariant(
        product_id=product.id,
        sku=sku,
        options={"color": "Black"},
        price=Decimal(price),
        stock=stock,
        track_stock=True,
        low_stock_alert=2,
        is_active=True,
    )
    db.add(variant)
    await db.commit()
    await db.refresh(variant)
    return variant


async def _login_super_admin(
    client: AsyncClient,
    db_session: AsyncSession,
    *,
    email: str = "meta-super@aethertech.local",
) -> str:
    await make_admin(
        db_session,
        name="Meta Super Admin",
        email=email,
        password="SuperPassword123!",
        role=ROLE_SUPER_ADMIN,
    )
    res = await client.post(
        "/api/v1/admin/auth/login",
        json={"email": email, "password": "SuperPassword123!"},
    )
    assert res.status_code == 200
    return str(res.json()["csrf_token"])


async def _make_client_with_capi(
    db_session: AsyncSession,
    test_settings: Settings,
    capi_adapter: FakeMetaCapiAdapter | None,
) -> AsyncClient:
    rate_limiter.reset()
    settings_service.invalidate_settings_cache()
    app = create_app()

    async def _override_get_db() -> Any:
        yield db_session

    app.dependency_overrides[get_db] = _override_get_db
    app.dependency_overrides[get_settings] = lambda: test_settings
    app.dependency_overrides[get_meta_capi_dependency] = lambda: capi_adapter
    transport = ASGITransport(app=app)
    return AsyncClient(transport=transport, base_url="http://testserver")


def test_meta_phone_and_city_normalization_and_sha256_hashing() -> None:
    """Phone (ph), city (ct), and country normalization/hashing match Meta CAPI spec."""
    assert normalize_meta_phone("01712345678") == "8801712345678"
    assert normalize_meta_phone("+880 1712-345678") == "8801712345678"
    assert normalize_meta_phone("  01712 345 678 ") == "8801712345678"
    assert normalize_meta_phone("   ") is None

    expected_ph = hashlib.sha256(b"8801712345678").hexdigest()
    assert hash_meta_phone("01712345678") == expected_ph
    assert hash_meta_phone("+8801712345678") == expected_ph

    assert normalize_meta_city("Cox's Bazar") == "coxsbazar"
    assert normalize_meta_city("  Dhaka ") == "dhaka"
    assert normalize_meta_city("Chattogram-South") == "chattogramsouth"
    assert normalize_meta_city("   ") is None

    assert hash_meta_city("Cox's Bazar") == hashlib.sha256(b"coxsbazar").hexdigest()
    assert hash_meta_city("  Dhaka ") == hashlib.sha256(b"dhaka").hexdigest()
    assert hash_meta_country("BD") == hashlib.sha256(b"bd").hexdigest()


async def test_meta_capi_adapter_sends_bearer_header_and_exact_graph_payload() -> None:
    """MetaCapiAdapter uses Authorization: Bearer (never URL token) and Graph API payload."""
    captured: dict[str, Any] = {}

    def _handler(request: httpx.Request) -> httpx.Response:
        captured["method"] = request.method
        captured["url"] = str(request.url)
        captured["auth"] = request.headers.get("authorization")
        captured["body"] = request.read().decode("utf-8")
        return httpx.Response(
            200,
            json={"events_received": 1, "fbtrace_id": "trace-abc-123"},
        )

    adapter = MetaCapiAdapter(
        access_token="secret-meta-system-token",
        api_version="v21.0",
        timeout_seconds=5.0,
        transport=httpx.MockTransport(_handler),
    )
    result = await adapter.send_purchase_event(
        MetaPurchaseEventInput(
            pixel_id="123456789012345",
            event_id="evt-dedup-001",
            event_time=1735622400,
            phone="01712345678",
            city="Cox's Bazar",
            order_number="AT-META0001",
            value=Decimal("2560.00"),
            currency="BDT",
            content_ids=("SKU-01",),
            num_items=2,
            fbp="fb.1.1735622000000.111222333",
            fbc="fb.1.1735622000000.IwAR0TestClick",
            client_ip_address="203.0.113.10",
            client_user_agent="Mozilla/5.0 TestAgent",
            event_source_url="https://aethertech.com.bd/checkout",
            test_event_code="TEST98765",
        )
    )

    assert result.events_received == 1
    assert result.fbtrace_id == "trace-abc-123"
    assert captured["method"] == "POST"
    assert captured["url"] == "https://graph.facebook.com/v21.0/123456789012345/events"
    assert "secret-meta-system-token" not in captured["url"]
    assert captured["auth"] == "Bearer secret-meta-system-token"


async def test_order_placement_persists_meta_fields_and_fires_deduplicated_capi(
    db_session: AsyncSession,
    test_settings: Settings,
) -> None:
    """Order placement saves fbp/fbc/ip/user_agent, dispatches CAPI, and returns meta_event_id."""
    variant = await _seed_variant(db_session, slug="meta-mouse", sku="SKU-META-01", price="1500.00")
    fake_capi = FakeMetaCapiAdapter()

    async with await _make_client_with_capi(db_session, test_settings, fake_capi) as client:
        csrf = await _login_super_admin(client, db_session, email="meta-order@aethertech.local")
        patch_res = await client.patch(
            "/api/v1/admin/settings",
            headers={CSRF_HEADER_NAME: csrf},
            json={
                "delivery_rate_dhaka": "60.00",
                "delivery_rate_outside_dhaka": "120.00",
                "meta_pixel_id": "987654321098765",
                "meta_capi_enabled": True,
                "meta_test_event_code": "TEST12345",
            },
        )
        assert patch_res.status_code == 200

        order_res = await client.post(
            "/api/v1/orders",
            headers={
                "Idempotency-Key": "meta-order-key-001",
                "User-Agent": "AetherTech-Browser/1.0",
                "Referer": "http://localhost:3000/checkout",
            },
            json={
                "name": "Rahim Uddin",
                "phone": "01712345678",
                "district": "Cox's Bazar",
                "thana": "Sadar",
                "address": "House 5, Beach Road",
                "delivery_zone": "outside_dhaka",
                "items": [{"variant_id": variant.id, "quantity": 1}],
                "fbp": "fb.1.1735622000000.9988776655",
                "fbc": "fb.1.1735622000000.IwAR0ClickId",
                "meta_event_id": "evt-client-dedup-42",
            },
        )
        assert order_res.status_code == 201
        body = order_res.json()
        assert body["meta_event_id"] == "evt-client-dedup-42"

        order = await db_session.scalar(
            select(Order).where(Order.order_number == body["order_number"])
        )
        assert order is not None
        assert order.fbp == "fb.1.1735622000000.9988776655"
        assert order.fbc == "fb.1.1735622000000.IwAR0ClickId"
        assert order.user_agent == "AetherTech-Browser/1.0"
        assert order.ip is not None

        assert len(fake_capi.sent_events) == 1
        sent = fake_capi.sent_events[0]
        assert sent["pixel_id"] == "987654321098765"
        payload = sent["payload"]
        assert payload["test_event_code"] == "TEST12345"
        event_data = payload["data"][0]
        assert event_data["event_name"] == "Purchase"
        assert event_data["event_id"] == "evt-client-dedup-42"
        assert event_data["action_source"] == "website"
        assert event_data["event_source_url"] == "http://localhost:3000/checkout"

        user_data = event_data["user_data"]
        assert user_data["ph"] == [hashlib.sha256(b"8801712345678").hexdigest()]
        assert user_data["ct"] == [hashlib.sha256(b"coxsbazar").hexdigest()]
        assert user_data["country"] == [hashlib.sha256(b"bd").hexdigest()]
        assert user_data["fbp"] == "fb.1.1735622000000.9988776655"
        assert user_data["fbc"] == "fb.1.1735622000000.IwAR0ClickId"
        assert user_data["client_ip_address"] == order.ip
        assert user_data["client_user_agent"] == "AetherTech-Browser/1.0"

        custom_data = event_data["custom_data"]
        assert custom_data["currency"] == "BDT"
        assert custom_data["value"] == float(order.total)
        assert custom_data["content_type"] == "product"
        assert custom_data["content_ids"] == ["SKU-META-01"]
        assert custom_data["num_items"] == 1
        assert custom_data["order_id"] == order.order_number

        # Idempotent replay must NOT fire a duplicate CAPI event
        replay_res = await client.post(
            "/api/v1/orders",
            headers={
                "Idempotency-Key": "meta-order-key-001",
                "User-Agent": "AetherTech-Browser/1.0",
            },
            json={
                "name": "Rahim Uddin",
                "phone": "01712345678",
                "district": "Cox's Bazar",
                "thana": "Sadar",
                "address": "House 5, Beach Road",
                "delivery_zone": "outside_dhaka",
                "items": [{"variant_id": variant.id, "quantity": 1}],
                "fbp": "fb.1.1735622000000.9988776655",
                "fbc": "fb.1.1735622000000.IwAR0ClickId",
                "meta_event_id": "evt-client-dedup-42",
            },
        )
        assert replay_res.status_code == 201
        assert len(fake_capi.sent_events) == 1


async def test_order_placement_fail_open_when_meta_capi_fails(
    db_session: AsyncSession,
    test_settings: Settings,
) -> None:
    """Checkout returns 201 and persists the order even when Meta CAPI raises an error."""
    variant = await _seed_variant(db_session, slug="meta-failopen", sku="SKU-META-02")
    failing_capi = FakeMetaCapiAdapter(should_fail=True)

    async with await _make_client_with_capi(db_session, test_settings, failing_capi) as client:
        csrf = await _login_super_admin(client, db_session, email="meta-fail@aethertech.local")
        await client.patch(
            "/api/v1/admin/settings",
            headers={CSRF_HEADER_NAME: csrf},
            json={
                "delivery_rate_dhaka": "60.00",
                "delivery_rate_outside_dhaka": "120.00",
                "meta_pixel_id": "111222333444555",
                "meta_capi_enabled": True,
            },
        )

        res = await client.post(
            "/api/v1/orders",
            headers={"Idempotency-Key": "meta-failopen-key"},
            json={
                "name": "Karim Mia",
                "phone": "01812345678",
                "district": "Dhaka",
                "thana": "Dhanmondi",
                "address": "Road 8, House 2",
                "delivery_zone": "dhaka",
                "items": [{"variant_id": variant.id, "quantity": 1}],
            },
        )
        assert res.status_code == 201
        body = res.json()
        assert body["meta_event_id"] == f"order-{body['order_number']}"

        saved = await db_session.scalar(
            select(Order).where(Order.order_number == body["order_number"])
        )
        assert saved is not None


async def test_meta_capi_skips_when_disabled_unconfigured_or_blacklisted(
    db_session: AsyncSession,
    test_settings: Settings,
) -> None:
    """Zero CAPI events are sent when disabled, missing pixel ID, or phone is blacklisted."""
    variant = await _seed_variant(db_session, slug="meta-skip", sku="SKU-META-03", stock=20)
    fake_capi = FakeMetaCapiAdapter()

    async with await _make_client_with_capi(db_session, test_settings, fake_capi) as client:
        csrf = await _login_super_admin(client, db_session, email="meta-skip@aethertech.local")
        await client.patch(
            "/api/v1/admin/settings",
            headers={CSRF_HEADER_NAME: csrf},
            json={
                "delivery_rate_dhaka": "60.00",
                "delivery_rate_outside_dhaka": "120.00",
            },
        )

        # 1) Disabled (default meta_capi_enabled=False)
        res1 = await client.post(
            "/api/v1/orders",
            headers={"Idempotency-Key": "meta-skip-1"},
            json={
                "name": "User One",
                "phone": "01711000001",
                "district": "Dhaka",
                "thana": "Mirpur",
                "address": "Block A",
                "delivery_zone": "dhaka",
                "items": [{"variant_id": variant.id, "quantity": 1}],
            },
        )
        assert res1.status_code == 201
        assert len(fake_capi.sent_events) == 0

        # 2) Enabled, but meta_pixel_id is blank
        await client.patch(
            "/api/v1/admin/settings",
            headers={CSRF_HEADER_NAME: csrf},
            json={"meta_capi_enabled": True, "meta_pixel_id": ""},
        )
        res2 = await client.post(
            "/api/v1/orders",
            headers={"Idempotency-Key": "meta-skip-2"},
            json={
                "name": "User Two",
                "phone": "01711000002",
                "district": "Dhaka",
                "thana": "Mirpur",
                "address": "Block B",
                "delivery_zone": "dhaka",
                "items": [{"variant_id": variant.id, "quantity": 1}],
            },
        )
        assert res2.status_code == 201
        assert len(fake_capi.sent_events) == 0

        # 3) Enabled with valid pixel_id, but phone is blacklisted -> skip Purchase CAPI
        await client.patch(
            "/api/v1/admin/settings",
            headers={CSRF_HEADER_NAME: csrf},
            json={"meta_capi_enabled": True, "meta_pixel_id": "555666777888999"},
        )
        db_session.add(
            BlacklistEntry(
                phone="01711000003",
                reason="Repeated fake orders",
                is_whitelisted=False,
            )
        )
        await db_session.commit()

        res3 = await client.post(
            "/api/v1/orders",
            headers={"Idempotency-Key": "meta-skip-3"},
            json={
                "name": "Blacklisted Buyer",
                "phone": "01711000003",
                "district": "Dhaka",
                "thana": "Uttara",
                "address": "Sector 7",
                "delivery_zone": "dhaka",
                "items": [{"variant_id": variant.id, "quantity": 1}],
            },
        )
        assert res3.status_code == 201
        assert len(fake_capi.sent_events) == 0


async def test_meta_settings_visibility_validation_audit_and_token_secrecy(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Public vs admin Meta settings exposure, validation, audit log, and zero token leakage."""
    secret_token = "EAAB-super-secret-meta-capi-token-never-expose"
    monkeypatch.setenv("META_CAPI_ACCESS_TOKEN", secret_token)
    get_settings.cache_clear()
    settings_with_token = get_settings()

    try:
        async with await _make_client_with_capi(db_session, settings_with_token, None) as client:
            # Non-super-admin roles cannot view or update admin Meta settings
            for role in (ROLE_ADMIN, ROLE_OPERATOR):
                email = f"meta-{role}@aethertech.local"
                await make_admin(
                    db_session,
                    name=f"Role {role}",
                    email=email,
                    password="RolePassword123!",
                    role=role,
                )
                login = await client.post(
                    "/api/v1/admin/auth/login",
                    json={"email": email, "password": "RolePassword123!"},
                )
                assert login.status_code == 200
                role_csrf = str(login.json()["csrf_token"])
                denied = await client.patch(
                    "/api/v1/admin/settings",
                    headers={CSRF_HEADER_NAME: role_csrf},
                    json={"meta_pixel_id": "1234567890"},
                )
                assert denied.status_code == 403

            # Super Admin updates Meta settings
            csrf = await _login_super_admin(client, db_session, email="meta-sec@aethertech.local")

            # Invalid pixel ID rejected
            bad_pixel = await client.patch(
                "/api/v1/admin/settings",
                headers={CSRF_HEADER_NAME: csrf},
                json={"meta_pixel_id": "not-digits-123"},
            )
            assert bad_pixel.status_code == 422

            ok = await client.patch(
                "/api/v1/admin/settings",
                headers={CSRF_HEADER_NAME: csrf},
                json={
                    "meta_pixel_id": "123456789012345",
                    "meta_capi_enabled": True,
                    "meta_test_event_code": "TEST54321",
                },
            )
            assert ok.status_code == 200
            admin_body = ok.json()
            assert admin_body["meta_pixel_id"] == "123456789012345"
            assert admin_body["meta_capi_enabled"] is True
            assert admin_body["meta_test_event_code"] == "TEST54321"
            assert admin_body["meta_capi_token_configured"] is True
            assert secret_token not in ok.text

            # Public settings expose ONLY meta_pixel_id (never capi flags, test code, or token)
            pub = await client.get("/api/v1/settings/public")
            assert pub.status_code == 200
            pub_body = pub.json()
            assert pub_body["meta_pixel_id"] == "123456789012345"
            assert "meta_capi_enabled" not in pub_body
            assert "meta_test_event_code" not in pub_body
            assert "meta_capi_token_configured" not in pub_body
            assert secret_token not in pub.text

            # Audit log recorded the settings change without token
            audits = list(
                (
                    await db_session.scalars(
                        select(AuditLog).where(
                            AuditLog.action == "settings.updated",
                            AuditLog.entity == "settings:shop",
                        )
                    )
                ).all()
            )
            assert len(audits) == 1
            assert audits[0].after is not None
            assert audits[0].after["meta_pixel_id"] == "123456789012345"
            assert audits[0].after["meta_capi_enabled"] is True
            assert audits[0].after["meta_test_event_code"] == "TEST54321"
    finally:
        monkeypatch.delenv("META_CAPI_ACCESS_TOKEN", raising=False)
        get_settings.cache_clear()
        settings_service.invalidate_settings_cache()

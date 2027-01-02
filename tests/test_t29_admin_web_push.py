"""T29: Admin Web Push for New Orders — API, service, expiry cleanup, and RBAC tests."""

from __future__ import annotations

from collections.abc import AsyncGenerator
from decimal import Decimal

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from core.config import Settings, get_settings
from core.constants import (
    ADMIN_AUTH_COOKIE,
    ADMIN_CSRF_COOKIE,
    CSRF_HEADER_NAME,
    CUSTOMER_AUTH_COOKIE,
    CUSTOMER_CSRF_COOKIE,
    ROLE_ADMIN,
    ROLE_OPERATOR,
    ROLE_SUPER_ADMIN,
)
from core.database import get_db
from core.security import rate_limiter
from integrations.fraud_provider import FakeFraudProvider, get_fraud_provider_dependency
from integrations.web_push import FakeWebPushAdapter, get_web_push_dependency
from main import create_app
from models.blacklist import BlacklistEntry
from models.category import Category
from models.product import Product
from models.product_variant import ProductVariant
from models.push_subscription import PushSubscription
from services import settings_service
from tests.conftest import make_admin, make_customer

pytestmark = pytest.mark.anyio

_TEST_VAPID_PUBLIC = (
    "BEl62iUYgUivxIkv69yViEuiBIa-Ib9-SkvMeAtA3LFgDzkrxZJjSgSnfckjBJuBkr3qBUYIHBQFLXYp5Nksh8U"
)
_TEST_VAPID_PRIVATE = "SUPER_SECRET_VAPID_PRIVATE_KEY_NEVER_EXPOSE_12345"
_VALID_ENDPOINT_A = "https://fcm.googleapis.com/fcm/send/admin-a-device-1"
_VALID_ENDPOINT_B = "https://fcm.googleapis.com/fcm/send/admin-b-device-1"
_VALID_ENDPOINT_INACTIVE = "https://fcm.googleapis.com/fcm/send/inactive-admin-device-1"
_VALID_ENDPOINT_EXPIRED = "https://fcm.googleapis.com/fcm/send/expired-device-410"
_VALID_KEYS = {
    "p256dh": (
        "BNcRdreALRFXTkOOUHK1EtK2wtaz5Ry4YfYCA_0QTpQtUbVlUls0VJXg7A8u-Ts1XbjhazAkj7I99e8QcYP7DkM"
    ),
    "auth": "tBHItJI5svbpez7KI4CCXg",
}


async def _login_admin(
    client: AsyncClient,
    *,
    email: str,
    password: str = "AdminPass123!",
) -> tuple[str, dict[str, str]]:
    response = await client.post(
        "/api/v1/admin/auth/login",
        json={"email": email, "password": password},
    )
    assert response.status_code == 200
    csrf_token = response.json()["csrf_token"]
    cookies = {
        ADMIN_AUTH_COOKIE: response.cookies[ADMIN_AUTH_COOKIE],
        ADMIN_CSRF_COOKIE: response.cookies[ADMIN_CSRF_COOKIE],
    }
    return csrf_token, cookies


async def _login_customer(
    client: AsyncClient,
    *,
    phone: str = "01711111111",
    password: str = "StrongPass123!",
) -> tuple[str, dict[str, str]]:
    response = await client.post(
        "/api/v1/auth/login",
        json={"identifier": phone, "password": password},
    )
    assert response.status_code == 200
    csrf_token = response.json()["csrf_token"]
    cookies = {
        CUSTOMER_AUTH_COOKIE: response.cookies[CUSTOMER_AUTH_COOKIE],
        CUSTOMER_CSRF_COOKIE: response.cookies[CUSTOMER_CSRF_COOKIE],
    }
    return csrf_token, cookies


async def _create_product_variant(
    db: AsyncSession,
    *,
    slug: str = "push-test-earbuds",
    price: str = "1500.00",
    stock: int = 20,
) -> ProductVariant:
    category = Category(name=f"{slug} Cat", slug=f"{slug}-cat", is_active=True)
    db.add(category)
    await db.flush()
    product = Product(
        name="Aether Buds Pro",
        slug=slug,
        category_id=category.id,
        product_type="single",
        price=Decimal(price),
        offer_price=None,
        specs={"color": "Black"},
        delivery_charge=Decimal("60.00"),
        always_charge_delivery=False,
        free_delivery=False,
        is_active=True,
    )
    db.add(product)
    await db.flush()
    variant = ProductVariant(
        product_id=product.id,
        sku=f"{slug.upper()}-BLK",
        options={"color": "Black"},
        price=Decimal(price),
        stock=stock,
        track_stock=True,
        is_active=True,
    )
    db.add(variant)
    await db.commit()
    await db.refresh(variant)
    return variant


async def _build_push_client(
    db_session: AsyncSession,
    test_settings: Settings,
    push_adapter: FakeWebPushAdapter | None,
    *,
    vapid_public_key: str = _TEST_VAPID_PUBLIC,
    vapid_private_key: str = _TEST_VAPID_PRIVATE,
) -> AsyncGenerator[AsyncClient]:
    rate_limiter.reset()
    settings_service.invalidate_settings_cache()
    custom_settings = test_settings.model_copy(
        update={
            "VAPID_PUBLIC_KEY": vapid_public_key,
            "VAPID_PRIVATE_KEY": vapid_private_key,
        }
    )
    app = create_app()

    async def _override_get_db() -> AsyncGenerator[AsyncSession]:
        yield db_session

    app.dependency_overrides[get_db] = _override_get_db
    app.dependency_overrides[get_settings] = lambda: custom_settings
    app.dependency_overrides[get_web_push_dependency] = lambda: push_adapter
    app.dependency_overrides[get_fraud_provider_dependency] = lambda: FakeFraudProvider()

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as async_client:
        yield async_client

    app.dependency_overrides.clear()
    rate_limiter.reset()
    settings_service.invalidate_settings_cache()


async def test_push_subscribe_upsert_config_and_unsubscribe(
    db_session: AsyncSession,
    test_settings: Settings,
) -> None:
    """Subscribe is idempotent, config exposes only public key, and unsubscribe removes it."""
    await make_admin(db_session, email="push-admin@aethertech.local", role=ROLE_ADMIN)
    fake_push = FakeWebPushAdapter()

    async for push_client in _build_push_client(db_session, test_settings, fake_push):
        csrf, cookies = await _login_admin(push_client, email="push-admin@aethertech.local")

        # Initial config: enabled, public key present, private key NEVER present.
        cfg_res = await push_client.get("/api/v1/admin/push/config", cookies=cookies)
        assert cfg_res.status_code == 200
        cfg = cfg_res.json()
        assert cfg == {
            "enabled": True,
            "vapid_public_key": _TEST_VAPID_PUBLIC,
            "subscription_count": 0,
        }
        assert _TEST_VAPID_PRIVATE not in cfg_res.text

        # Non-HTTPS endpoint rejected with 422.
        bad_res = await push_client.post(
            "/api/v1/admin/push/subscribe",
            json={"endpoint": "http://insecure.example.com/push/123", "keys": _VALID_KEYS},
            cookies=cookies,
            headers={CSRF_HEADER_NAME: csrf},
        )
        assert bad_res.status_code == 422

        # First subscribe creates 1 row.
        sub_res1 = await push_client.post(
            "/api/v1/admin/push/subscribe",
            json={"endpoint": _VALID_ENDPOINT_A, "keys": _VALID_KEYS},
            cookies=cookies,
            headers={CSRF_HEADER_NAME: csrf, "user-agent": "Chrome/130.0 Test"},
        )
        assert sub_res1.status_code == 200
        assert sub_res1.json() == {"subscribed": True, "subscription_count": 1}

        # Re-subscribing same endpoint updates keys idempotently (still 1 row).
        updated_keys = {
            "p256dh": "UPDATED_P256DH_KEY_VALUE_1234567890",
            "auth": "UPDATED_AUTH_KEY_123",
        }
        sub_res2 = await push_client.post(
            "/api/v1/admin/push/subscribe",
            json={"endpoint": _VALID_ENDPOINT_A, "keys": updated_keys},
            cookies=cookies,
            headers={CSRF_HEADER_NAME: csrf},
        )
        assert sub_res2.status_code == 200
        assert sub_res2.json() == {"subscribed": True, "subscription_count": 1}

        rows = (await db_session.scalars(select(PushSubscription))).all()
        assert len(rows) == 1
        assert rows[0].keys == updated_keys

        # Unsubscribe deletes endpoint.
        unsub_res = await push_client.request(
            "DELETE",
            "/api/v1/admin/push/subscribe",
            json={"endpoint": _VALID_ENDPOINT_A},
            cookies=cookies,
            headers={CSRF_HEADER_NAME: csrf},
        )
        assert unsub_res.status_code == 200
        assert unsub_res.json() == {"subscribed": False, "subscription_count": 0}

        remaining = (await db_session.scalars(select(PushSubscription))).all()
        assert remaining == []


async def test_new_order_sends_push_to_active_admins_skips_inactive_replays_and_blacklisted(
    db_session: AsyncSession,
    test_settings: Settings,
) -> None:
    """New COD order alerts active subscribed admins, skips inactive, replays, and blacklisted."""
    admin_a = await make_admin(db_session, email="active-a@aethertech.local", role=ROLE_ADMIN)
    admin_b = await make_admin(db_session, email="active-b@aethertech.local", role=ROLE_OPERATOR)
    inactive_admin = await make_admin(
        db_session,
        email="inactive@aethertech.local",
        role=ROLE_ADMIN,
        is_active=False,
    )
    variant = await _create_product_variant(db_session, slug="push-order-item", price="1200.00")

    db_session.add_all(
        [
            PushSubscription(
                admin_id=admin_a.id,
                endpoint=_VALID_ENDPOINT_A,
                keys=_VALID_KEYS,
                user_agent="Chrome A",
            ),
            PushSubscription(
                admin_id=admin_b.id,
                endpoint=_VALID_ENDPOINT_B,
                keys=_VALID_KEYS,
                user_agent="Chrome B",
            ),
            PushSubscription(
                admin_id=inactive_admin.id,
                endpoint=_VALID_ENDPOINT_INACTIVE,
                keys=_VALID_KEYS,
                user_agent="Chrome Inactive",
            ),
        ]
    )
    await db_session.commit()

    fake_push = FakeWebPushAdapter()
    async for push_client in _build_push_client(db_session, test_settings, fake_push):
        order_payload = {
            "name": "Rahim Uddin",
            "phone": "01712345678",
            "district": "Dhaka",
            "thana": "Dhanmondi",
            "address": "House 12, Road 4",
            "delivery_zone": "dhaka",
            "items": [{"variant_id": variant.id, "quantity": 1}],
        }
        res = await push_client.post(
            "/api/v1/orders",
            json=order_payload,
            headers={"Idempotency-Key": "t29-order-1"},
        )
        assert res.status_code == 201
        order_data = res.json()
        order_number = order_data["order_number"]

        # Exactly 2 alerts (active_a + active_b), inactive skipped.
        assert len(fake_push.sent) == 2
        endpoints_sent = {sub.endpoint for sub, _ in fake_push.sent}
        assert endpoints_sent == {_VALID_ENDPOINT_A, _VALID_ENDPOINT_B}

        first_payload = fake_push.sent[0][1]
        assert first_payload.title == f"New order {order_number}"
        assert "Rahim Uddin" in first_payload.body
        assert "1,260.00" in first_payload.body
        assert "COD" in first_payload.body
        assert first_payload.url.startswith("/admin/orders/")
        assert first_payload.tag == f"order-{order_number}"

        # Idempotent replay must NOT send duplicate push alerts.
        replay_res = await push_client.post(
            "/api/v1/orders",
            json=order_payload,
            headers={"Idempotency-Key": "t29-order-1"},
        )
        assert replay_res.status_code == 201
        assert len(fake_push.sent) == 2

        # Blacklisted phone must NOT trigger admin push alerts.
        db_session.add(
            BlacklistEntry(
                phone="01799999999",
                reason="Known spammer",
                is_whitelisted=False,
            )
        )
        await db_session.commit()

        spam_payload = {
            **order_payload,
            "name": "Spam Caller",
            "phone": "01799999999",
        }
        spam_res = await push_client.post(
            "/api/v1/orders",
            json=spam_payload,
            headers={"Idempotency-Key": "t29-order-spam"},
        )
        assert spam_res.status_code == 201
        assert len(fake_push.sent) == 2


async def test_new_order_fails_open_when_push_adapter_raises(
    db_session: AsyncSession,
    test_settings: Settings,
) -> None:
    """Checkout succeeds even if Web Push adapter raises an unexpected exception."""
    admin = await make_admin(db_session, email="failopen@aethertech.local", role=ROLE_ADMIN)
    variant = await _create_product_variant(db_session, slug="push-failopen-item", price="800.00")
    db_session.add(
        PushSubscription(
            admin_id=admin.id,
            endpoint=_VALID_ENDPOINT_A,
            keys=_VALID_KEYS,
        )
    )
    await db_session.commit()

    failing_push = FakeWebPushAdapter(should_fail=True)
    async for push_client in _build_push_client(db_session, test_settings, failing_push):
        res = await push_client.post(
            "/api/v1/orders",
            json={
                "name": "Karim Mia",
                "phone": "01812345678",
                "district": "Dhaka",
                "thana": "Mirpur",
                "address": "Section 10",
                "delivery_zone": "dhaka",
                "items": [{"variant_id": variant.id, "quantity": 1}],
            },
            headers={"Idempotency-Key": "t29-fail-open-1"},
        )
        assert res.status_code == 201
        assert res.json()["order_number"].startswith("AT-")


async def test_expired_subscription_deleted_on_order_and_test_push(
    db_session: AsyncSession,
    test_settings: Settings,
) -> None:
    """410/404 expired subscriptions are auto-deleted so later orders stop attempting them."""
    admin = await make_admin(db_session, email="expiry@aethertech.local", role=ROLE_ADMIN)
    variant = await _create_product_variant(db_session, slug="push-expiry-item", price="950.00")
    db_session.add_all(
        [
            PushSubscription(
                admin_id=admin.id,
                endpoint=_VALID_ENDPOINT_A,
                keys=_VALID_KEYS,
            ),
            PushSubscription(
                admin_id=admin.id,
                endpoint=_VALID_ENDPOINT_EXPIRED,
                keys=_VALID_KEYS,
            ),
        ]
    )
    await db_session.commit()

    fake_push = FakeWebPushAdapter(expired_endpoints={_VALID_ENDPOINT_EXPIRED})
    async for push_client in _build_push_client(db_session, test_settings, fake_push):
        # First order triggers delivery to A and removes expired endpoint.
        res1 = await push_client.post(
            "/api/v1/orders",
            json={
                "name": "Buyer One",
                "phone": "01710000001",
                "district": "Dhaka",
                "thana": "Uttara",
                "address": "Sector 7",
                "delivery_zone": "dhaka",
                "items": [{"variant_id": variant.id, "quantity": 1}],
            },
            headers={"Idempotency-Key": "t29-expiry-order-1"},
        )
        assert res1.status_code == 201
        assert len(fake_push.sent) == 1
        assert fake_push.sent[0][0].endpoint == _VALID_ENDPOINT_A

        remaining = (await db_session.scalars(select(PushSubscription))).all()
        assert [row.endpoint for row in remaining] == [_VALID_ENDPOINT_A]

        # Add another expired endpoint and verify POST /api/v1/admin/push/test cleans it up.
        db_session.add(
            PushSubscription(
                admin_id=admin.id,
                endpoint=_VALID_ENDPOINT_EXPIRED,
                keys=_VALID_KEYS,
            )
        )
        await db_session.commit()

        csrf, cookies = await _login_admin(push_client, email="expiry@aethertech.local")
        test_res = await push_client.post(
            "/api/v1/admin/push/test",
            cookies=cookies,
            headers={CSRF_HEADER_NAME: csrf},
        )
        assert test_res.status_code == 200
        assert test_res.json() == {
            "attempted": 2,
            "delivered": 1,
            "removed_expired": 1,
        }

        remaining_after_test = (await db_session.scalars(select(PushSubscription))).all()
        assert [row.endpoint for row in remaining_after_test] == [_VALID_ENDPOINT_A]


@pytest.mark.parametrize(
    ("actor_kind", "expected_status"),
    [
        (ROLE_SUPER_ADMIN, 200),
        (ROLE_ADMIN, 200),
        (ROLE_OPERATOR, 200),
        ("customer", 401),
        ("anonymous", 401),
    ],
)
async def test_push_endpoints_rbac_matrix(
    db_session: AsyncSession,
    test_settings: Settings,
    actor_kind: str,
    expected_status: int,
) -> None:
    """5-actor RBAC matrix for GET /config, POST /subscribe, DELETE /subscribe, POST /test."""
    fake_push = FakeWebPushAdapter()
    async for push_client in _build_push_client(db_session, test_settings, fake_push):
        cookies: dict[str, str] = {}
        headers: dict[str, str] = {}

        if actor_kind in (ROLE_SUPER_ADMIN, ROLE_ADMIN, ROLE_OPERATOR):
            email = f"rbac-{actor_kind}@aethertech.local"
            await make_admin(db_session, email=email, role=actor_kind)
            csrf, cookies = await _login_admin(push_client, email=email)
            headers = {CSRF_HEADER_NAME: csrf}
        elif actor_kind == "customer":
            await make_customer(db_session, phone="01722222222")
            csrf, cookies = await _login_customer(push_client, phone="01722222222")
            headers = {CSRF_HEADER_NAME: csrf}

        res_config = await push_client.get("/api/v1/admin/push/config", cookies=cookies)
        assert res_config.status_code == expected_status

        res_sub = await push_client.post(
            "/api/v1/admin/push/subscribe",
            json={"endpoint": _VALID_ENDPOINT_A, "keys": _VALID_KEYS},
            cookies=cookies,
            headers=headers,
        )
        assert res_sub.status_code == expected_status

        res_test = await push_client.post(
            "/api/v1/admin/push/test",
            cookies=cookies,
            headers=headers,
        )
        assert res_test.status_code == expected_status

        res_unsub = await push_client.request(
            "DELETE",
            "/api/v1/admin/push/subscribe",
            json={"endpoint": _VALID_ENDPOINT_A},
            cookies=cookies,
            headers=headers,
        )
        assert res_unsub.status_code == expected_status


async def test_push_mutating_endpoints_require_admin_csrf(
    db_session: AsyncSession,
    test_settings: Settings,
) -> None:
    """POST /subscribe, DELETE /subscribe, and POST /test return 403 without valid CSRF header."""
    await make_admin(db_session, email="csrf-push@aethertech.local", role=ROLE_ADMIN)
    fake_push = FakeWebPushAdapter()

    async for push_client in _build_push_client(db_session, test_settings, fake_push):
        _csrf, cookies = await _login_admin(push_client, email="csrf-push@aethertech.local")

        res_sub = await push_client.post(
            "/api/v1/admin/push/subscribe",
            json={"endpoint": _VALID_ENDPOINT_A, "keys": _VALID_KEYS},
            cookies=cookies,
        )
        assert res_sub.status_code == 403

        res_unsub = await push_client.request(
            "DELETE",
            "/api/v1/admin/push/subscribe",
            json={"endpoint": _VALID_ENDPOINT_A},
            cookies=cookies,
        )
        assert res_unsub.status_code == 403

        res_test = await push_client.post(
            "/api/v1/admin/push/test",
            cookies=cookies,
        )
        assert res_test.status_code == 403

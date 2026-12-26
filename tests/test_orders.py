"""Public guest checkout tests for idempotency, duplicates, pricing, and holds."""

from datetime import timedelta
from decimal import Decimal

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from core.security import rate_limiter
from models.category import Category
from models.customer import CustomerProfile
from models.order import Order
from models.order_history import OrderStatusHistory
from models.order_item import OrderItem
from models.product import Product
from models.product_variant import ProductVariant
from models.stock_reservation import StockReservation
from utils.phone import normalize_bd_phone

pytestmark = pytest.mark.anyio


async def _make_product(
    db: AsyncSession,
    *,
    slug: str,
    stock: int,
    offer_price: str | None = "900.00",
) -> Product:
    category = Category(name=f"{slug} Category", slug=f"{slug}-category", is_active=True)
    db.add(category)
    await db.flush()
    product = Product(
        name=f"{slug} Product",
        slug=slug,
        category_id=category.id,
        product_type="single",
        price=Decimal("1000.00"),
        offer_price=Decimal(offer_price) if offer_price is not None else None,
        specs={"color": "Black"},
        delivery_charge=Decimal("50.00"),
        always_charge_delivery=False,
        free_delivery=False,
        is_active=True,
        variants=[
            ProductVariant(
                sku=f"SKU-{slug}",
                options={"color": "Black"},
                price=Decimal("1000.00"),
                stock=stock,
                track_stock=True,
                low_stock_alert=3,
                is_active=True,
            )
        ],
    )
    db.add(product)
    await db.flush()
    return product


def _checkout_payload(
    variant_id: int,
    *,
    phone: str = "01711111111",
    override: bool = False,
) -> dict[str, object]:
    return {
        "name": "Checkout Customer",
        "phone": phone,
        "district": "Unlisted District Text",
        "thana": "Free-form Thana",
        "address": "12 Example Road, Block B",
        "delivery_zone": "dhaka",
        "items": [{"variant_id": variant_id, "quantity": 1}],
        "offers_opt_in": False,
        "duplicate_override": override,
    }


async def test_checkout_reprices_ignores_client_totals_and_replays_idempotently(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    product = await _make_product(db_session, slug="replay-phone", stock=1)
    await db_session.commit()
    payload = _checkout_payload(product.variants[0].id)
    payload.update(
        {
            "subtotal": "1.00",
            "discount": "999.00",
            "delivery_charge": "0.00",
            "total": "1.00",
        }
    )

    first = await client.post(
        "/api/v1/orders",
        headers={"Idempotency-Key": "checkout-replay-key"},
        json=payload,
    )
    second = await client.post(
        "/api/v1/orders",
        headers={"Idempotency-Key": "checkout-replay-key"},
        json=payload,
    )

    assert first.status_code == 201
    assert second.status_code == 201
    assert second.json() == first.json()
    body = first.json()
    assert body["subtotal"] == "1000.00"
    assert body["discount"] == "100.00"
    assert body["delivery_charge"] == "50.00"
    assert body["total"] == "950.00"
    assert body["items"][0]["unit_price"] == "900.00"
    assert await db_session.scalar(select(func.count(Order.id))) == 1
    assert await db_session.scalar(select(func.count(OrderItem.id))) == 1
    assert await db_session.scalar(select(func.count(OrderStatusHistory.id))) == 1
    assert await db_session.scalar(select(func.count(StockReservation.id))) == 1
    profile = await db_session.scalar(select(CustomerProfile))
    assert profile is not None
    assert profile.phone == normalize_bd_phone("01711111111")
    assert profile.opt_in is False


async def test_recent_non_active_duplicate_requires_override_and_records_link(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    product = await _make_product(db_session, slug="duplicate-phone", stock=10)
    await db_session.commit()
    product_id = product.id
    variant_id = product.variants[0].id
    payload = _checkout_payload(variant_id, phone="01811111111")
    first = await client.post(
        "/api/v1/orders",
        headers={"Idempotency-Key": "first-order-key"},
        json=payload,
    )
    assert first.status_code == 201

    original = await db_session.scalar(
        select(Order).where(Order.order_number == first.json()["order_number"])
    )
    assert original is not None
    original_id = original.id
    original.status = "Cancelled"
    await db_session.commit()

    warning = await client.post(
        "/api/v1/orders",
        headers={"Idempotency-Key": "duplicate-warning-key"},
        json=payload,
    )
    assert warning.status_code == 409
    assert warning.json()["code"] == "duplicate_warning"

    allowed_payload = _checkout_payload(
        variant_id,
        phone="01811111111",
        override=True,
    )
    allowed = await client.post(
        "/api/v1/orders",
        headers={"Idempotency-Key": "duplicate-override-key"},
        json=allowed_payload,
    )
    assert allowed.status_code == 201
    assert allowed.json()["duplicate_warnings"] == [
        {
            "product_id": product_id,
            "order_number": first.json()["order_number"],
            "status": "Cancelled",
        }
    ]

    duplicate = await db_session.scalar(
        select(Order).where(Order.order_number == allowed.json()["order_number"])
    )
    assert duplicate is not None
    assert duplicate.duplicate_of_id == original_id
    assert await db_session.scalar(select(func.count(CustomerProfile.id))) == 1
    profile = await db_session.scalar(select(CustomerProfile))
    assert profile is not None
    assert profile.name == "Checkout Customer"
    assert profile.opt_in is False


async def test_active_same_phone_product_cannot_be_overridden_across_variants(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    product = await _make_product(db_session, slug="active-product", stock=10)
    second_variant = ProductVariant(
        product_id=product.id,
        sku="SKU-ACTIVE-SECOND",
        options={"color": "Blue"},
        price=Decimal("1000.00"),
        stock=10,
        track_stock=True,
        is_active=True,
    )
    db_session.add(second_variant)
    await db_session.commit()
    first = await client.post(
        "/api/v1/orders",
        headers={"Idempotency-Key": "active-first-key"},
        json=_checkout_payload(product.variants[0].id, phone="01911111111"),
    )
    assert first.status_code == 201

    blocked = await client.post(
        "/api/v1/orders",
        headers={"Idempotency-Key": "active-second-key"},
        json=_checkout_payload(second_variant.id, phone="01911111111", override=True),
    )
    assert blocked.status_code == 409
    assert blocked.json()["code"] == "active_order_exists"
    assert await db_session.scalar(select(func.count(Order.id))) == 1


async def test_last_unit_hold_blocks_another_phone(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    product = await _make_product(db_session, slug="last-unit", stock=1, offer_price=None)
    await db_session.commit()

    first = await client.post(
        "/api/v1/orders",
        headers={"Idempotency-Key": "last-unit-first-key"},
        json=_checkout_payload(product.variants[0].id, phone="01722222222"),
    )
    second = await client.post(
        "/api/v1/orders",
        headers={"Idempotency-Key": "last-unit-second-key"},
        json=_checkout_payload(product.variants[0].id, phone="01733333333"),
    )

    assert first.status_code == 201
    assert second.status_code == 422
    assert await db_session.scalar(select(func.count(StockReservation.id))) == 1
    assert await db_session.scalar(select(func.count(Order.id))) == 1


async def test_checkout_rejects_coupon_and_uses_register_rate_limit(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    product = await _make_product(db_session, slug="rate-limited", stock=100, offer_price=None)
    variant_id = product.variants[0].id
    await db_session.commit()
    payload = _checkout_payload(variant_id)
    payload["coupon_code"] = "NOT-SUPPORTED"

    rejected = await client.post(
        "/api/v1/orders",
        headers={"Idempotency-Key": "coupon-rejected-key"},
        json=payload,
    )
    assert rejected.status_code == 422
    rate_limiter.reset()

    for index in range(5):
        response = await client.post(
            "/api/v1/orders",
            headers={"Idempotency-Key": f"rate-limit-key-{index}"},
            json=_checkout_payload(
                variant_id,
                phone=f"0174444444{index}",
            ),
        )
        assert response.status_code == 201

    limited = await client.post(
        "/api/v1/orders",
        headers={"Idempotency-Key": "rate-limit-key-over"},
        json=_checkout_payload(variant_id, phone="01755555555"),
    )
    assert limited.status_code == 429


async def test_duplicate_warning_only_applies_within_configured_window(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    product = await _make_product(db_session, slug="old-repeat", stock=10)
    await db_session.commit()
    first = await client.post(
        "/api/v1/orders",
        headers={"Idempotency-Key": "old-repeat-first-key"},
        json=_checkout_payload(product.variants[0].id, phone="01766666666"),
    )
    assert first.status_code == 201
    prior = await db_session.scalar(
        select(Order).where(Order.order_number == first.json()["order_number"])
    )
    assert prior is not None
    prior.status = "Cancelled"
    prior.created_at = prior.created_at - timedelta(hours=25)
    await db_session.commit()

    new_order = await client.post(
        "/api/v1/orders",
        headers={"Idempotency-Key": "old-repeat-second-key"},
        json=_checkout_payload(product.variants[0].id, phone="01766666666"),
    )
    assert new_order.status_code == 201
    assert new_order.json()["duplicate_warnings"] == []

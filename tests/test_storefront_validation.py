"""Tests for public product detail and server-recomputed cart validation."""

from datetime import timedelta
from decimal import Decimal

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from core.constants import (
    SETTING_DELIVERY_RATE_DHAKA,
    SETTING_FREE_DELIVERY_THRESHOLD,
)
from models.base import utc_now
from models.category import Category
from models.customer import CustomerProfile
from models.order import Order
from models.product import Product
from models.product_image import ProductImage
from models.product_variant import ProductVariant
from models.setting import Setting
from models.stock_reservation import StockReservation

pytestmark = pytest.mark.anyio


async def _make_product(
    db: AsyncSession,
    *,
    name: str,
    slug: str,
    price: str,
    variant_price: str | None = None,
    offer_price: str | None = None,
    stock: int = 10,
    delivery_charge: str | None = None,
    always_charge_delivery: bool = False,
    free_delivery: bool = False,
    is_active: bool = True,
) -> Product:
    category = Category(name=f"{name} category", slug=f"{slug}-category", is_active=True)
    db.add(category)
    await db.flush()
    product = Product(
        name=name,
        slug=slug,
        category_id=category.id,
        product_type="single",
        price=Decimal(price),
        offer_price=Decimal(offer_price) if offer_price is not None else None,
        specs={"color": "Black"},
        warranty_type="manufacturer",
        warranty_months=12,
        delivery_charge=(
            Decimal(delivery_charge) if delivery_charge is not None else None
        ),
        always_charge_delivery=always_charge_delivery,
        free_delivery=free_delivery,
        short_description="Short product description",
        description="Full product description",
        seo={"title": "Product title", "description": "SEO description"},
        is_active=is_active,
        variants=[
            ProductVariant(
                sku=f"SKU-{slug}",
                options={"color": "Black"},
                price=Decimal(variant_price or price),
                stock=stock,
                track_stock=True,
                low_stock_alert=3,
                unit_cost=Decimal("3.00"),
                is_active=True,
            )
        ],
    )
    db.add(product)
    await db.flush()
    return product


async def test_public_product_detail_is_safe_and_reservation_aware(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    product = await _make_product(
        db_session,
        name="Phone",
        slug="phone",
        price="1000.00",
        stock=5,
    )
    profile = CustomerProfile(phone="01711111111", name="Reservation Customer")
    db_session.add(profile)
    await db_session.flush()
    order = Order(
        order_number="AT-TEST0001",
        status="Pending",
        customer_profile_id=profile.id,
        name=profile.name,
        phone=profile.phone,
        district="Dhaka",
        thana="Dhanmondi",
        address="12 Example Road",
        offers_opt_in=False,
        subtotal=Decimal("0.00"),
        discount=Decimal("0.00"),
        delivery_charge=Decimal("0.00"),
        delivery_reason="free",
        total=Decimal("0.00"),
        payment_method="cod",
    )
    db_session.add(order)
    await db_session.flush()
    db_session.add(
        ProductImage(
            product_id=product.id,
            url="https://images.example.test/phone.webp",
            storage_key="products/phone.webp",
            position=0,
        )
    )
    db_session.add(
        StockReservation(
            order_id=order.id,
            product_id=product.id,
            variant_id=product.variants[0].id,
            phone="01711111111",
            qty=2,
            expires_at=utc_now() + timedelta(hours=1),
        )
    )
    await db_session.commit()

    response = await client.get("/api/v1/products/phone")

    assert response.status_code == 200
    body = response.json()
    assert body["category_name"] == "Phone category"
    assert body["images"][0]["url"].endswith("phone.webp")
    assert body["variants"][0]["available_stock"] == 3
    assert "unit_cost" not in body["variants"][0]
    assert "stock" not in body["variants"][0]
    assert "storage_key" not in body["images"][0]
    assert "always_reserve" not in body
    assert "best_selling_pin" not in body


async def test_public_product_detail_hides_inactive_products(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    await _make_product(
        db_session,
        name="Hidden Phone",
        slug="hidden-phone",
        price="1000.00",
        is_active=False,
    )
    await db_session.commit()

    response = await client.get("/api/v1/products/hidden-phone")

    assert response.status_code == 404


async def test_cart_validation_reprices_and_applies_delivery_rules(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    reserved_charge = await _make_product(
        db_session,
        name="Always Charge",
        slug="always-charge",
        price="1000.00",
        delivery_charge="250.00",
        always_charge_delivery=True,
    )
    qualifying = await _make_product(
        db_session,
        name="Regular Item",
        slug="regular-item",
        price="2100.00",
        variant_price="2100.00",
        offer_price="2000.00",
        delivery_charge="100.00",
    )
    db_session.add(
        Setting(key=SETTING_FREE_DELIVERY_THRESHOLD, value="2000.00")
    )
    await db_session.commit()

    response = await client.post(
        "/api/v1/cart/validate",
        json={
            "delivery_zone": "dhaka",
            "items": [
                {"variant_id": reserved_charge.variants[0].id, "quantity": 1},
                {"variant_id": qualifying.variants[0].id, "quantity": 1},
            ],
        },
    )

    assert response.status_code == 200
    body = response.json()
    assert body["subtotal"] == "3100.00"
    assert body["discount"] == "100.00"
    assert body["qualifying_subtotal"] == "2000.00"
    assert body["delivery_charge"] == "250.00"
    assert body["delivery_reason"] == "product_rate"
    assert body["total"] == "3250.00"
    assert body["amount_to_free_delivery"] == "0.00"


async def test_cart_validation_uses_zone_rate_and_rejects_untrusted_prices(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    product = await _make_product(
        db_session,
        name="Headphones",
        slug="headphones",
        price="1000.00",
    )
    db_session.add(Setting(key=SETTING_DELIVERY_RATE_DHAKA, value="80.00"))
    await db_session.commit()

    invalid = await client.post(
        "/api/v1/cart/validate",
        json={
            "delivery_zone": "dhaka",
            "items": [
                {
                    "variant_id": product.variants[0].id,
                    "quantity": 1,
                    "unit_price": "1.00",
                }
            ],
        },
    )
    assert invalid.status_code == 422

    unsupported_coupon = await client.post(
        "/api/v1/cart/validate",
        json={
            "delivery_zone": "dhaka",
            "items": [{"variant_id": product.variants[0].id, "quantity": 1}],
            "coupon_code": "WELCOME",
        },
    )
    assert unsupported_coupon.status_code == 422

    response = await client.post(
        "/api/v1/cart/validate",
        json={
            "delivery_zone": "dhaka",
            "items": [{"variant_id": product.variants[0].id, "quantity": 1}],
        },
    )

    assert response.status_code == 200
    assert response.json()["delivery_charge"] == "80.00"
    assert response.json()["delivery_reason"] == "zone_rate"


async def test_cart_validation_ignores_delivery_for_always_free_products(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    product = await _make_product(
        db_session,
        name="Free Delivery Item",
        slug="free-delivery-item",
        price="500.00",
        delivery_charge="400.00",
        free_delivery=True,
    )
    await db_session.commit()

    response = await client.post(
        "/api/v1/cart/validate",
        json={
            "delivery_zone": "outside_dhaka",
            "items": [{"variant_id": product.variants[0].id, "quantity": 1}],
        },
    )

    assert response.status_code == 200
    assert response.json()["delivery_charge"] == "0.00"
    assert response.json()["delivery_reason"] == "free"


async def test_cart_validation_fails_for_unavailable_stock_or_unconfigured_rate(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    product = await _make_product(
        db_session,
        name="Low Stock",
        slug="low-stock",
        price="1000.00",
        stock=1,
    )
    await db_session.commit()

    out_of_stock = await client.post(
        "/api/v1/cart/validate",
        json={
            "delivery_zone": "outside_dhaka",
            "items": [{"variant_id": product.variants[0].id, "quantity": 2}],
        },
    )
    assert out_of_stock.status_code == 422

    unconfigured = await client.post(
        "/api/v1/cart/validate",
        json={
            "delivery_zone": "outside_dhaka",
            "items": [{"variant_id": product.variants[0].id, "quantity": 1}],
        },
    )
    assert unconfigured.status_code == 503
    assert unconfigured.json()["code"] == "configuration_unavailable"


async def test_cart_validation_returns_primary_image_and_available_variants(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    category = Category(name="Audio", slug="audio-variants", is_active=True)
    db_session.add(category)
    await db_session.flush()

    black_variant = ProductVariant(
        sku="EAR-BLK",
        options={"color": "Black"},
        price=Decimal("2500.00"),
        stock=5,
        track_stock=True,
        low_stock_alert=2,
        is_active=True,
    )
    white_reserved_variant = ProductVariant(
        sku="EAR-WHT",
        options={"color": "White"},
        price=Decimal("2500.00"),
        stock=2,
        track_stock=True,
        low_stock_alert=2,
        is_active=True,
    )
    untracked_variant = ProductVariant(
        sku="EAR-PRO",
        options={"color": "Titanium"},
        price=Decimal("3000.00"),
        stock=0,
        track_stock=False,
        low_stock_alert=2,
        is_active=True,
    )
    inactive_variant = ProductVariant(
        sku="EAR-OLD",
        options={"color": "Red"},
        price=Decimal("2500.00"),
        stock=10,
        track_stock=True,
        low_stock_alert=2,
        is_active=False,
    )
    product = Product(
        name="Wireless Earbuds",
        slug="wireless-earbuds",
        category_id=category.id,
        product_type="variable",
        price=Decimal("2500.00"),
        specs={},
        free_delivery=True,
        is_active=True,
        variants=[
            black_variant,
            white_reserved_variant,
            untracked_variant,
            inactive_variant,
        ],
    )
    db_session.add(product)
    await db_session.flush()

    # Add images out of position order to confirm position ASC, id ASC selection.
    db_session.add_all(
        [
            ProductImage(
                product_id=product.id,
                url="https://images.example.test/earbuds-secondary.webp",
                storage_key="products/earbuds-secondary.webp",
                position=2,
            ),
            ProductImage(
                product_id=product.id,
                url="https://images.example.test/earbuds-primary.webp",
                storage_key="products/earbuds-primary.webp",
                position=0,
            ),
        ]
    )

    profile = CustomerProfile(phone="01722222222", name="Hold Customer")
    db_session.add(profile)
    await db_session.flush()
    order = Order(
        order_number="AT-TEST0002",
        status="Pending",
        customer_profile_id=profile.id,
        name=profile.name,
        phone=profile.phone,
        district="Dhaka",
        thana="Gulshan",
        address="5 Example Road",
        offers_opt_in=False,
        subtotal=Decimal("0.00"),
        discount=Decimal("0.00"),
        delivery_charge=Decimal("0.00"),
        delivery_reason="free",
        total=Decimal("0.00"),
        payment_method="cod",
    )
    db_session.add(order)
    await db_session.flush()
    db_session.add_all(
        [
            StockReservation(
                order_id=order.id,
                product_id=product.id,
                variant_id=black_variant.id,
                phone=profile.phone,
                qty=1,
                expires_at=utc_now() + timedelta(hours=1),
            ),
            StockReservation(
                order_id=order.id,
                product_id=product.id,
                variant_id=white_reserved_variant.id,
                phone=profile.phone,
                qty=2,
                expires_at=utc_now() + timedelta(hours=1),
            ),
        ]
    )
    await db_session.commit()

    response = await client.post(
        "/api/v1/cart/validate",
        json={
            "delivery_zone": "dhaka",
            "items": [{"variant_id": black_variant.id, "quantity": 1}],
        },
    )

    assert response.status_code == 200
    body = response.json()
    assert len(body["items"]) == 1
    item = body["items"][0]
    assert item["image_url"] == "https://images.example.test/earbuds-primary.webp"
    assert item["available_stock"] == 4
    assert item["available_variants"] == [
        {
            "variant_id": black_variant.id,
            "sku": "EAR-BLK",
            "options": {"color": "Black"},
            "in_stock": True,
            "available_stock": 4,
        },
        {
            "variant_id": white_reserved_variant.id,
            "sku": "EAR-WHT",
            "options": {"color": "White"},
            "in_stock": False,
            "available_stock": 0,
        },
        {
            "variant_id": untracked_variant.id,
            "sku": "EAR-PRO",
            "options": {"color": "Titanium"},
            "in_stock": True,
            "available_stock": None,
        },
    ]

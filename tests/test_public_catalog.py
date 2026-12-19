"""Public catalog filtering, stock, collection listing, and search tests."""

from datetime import timedelta
from decimal import Decimal

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from models.base import utc_now
from models.category import Category
from models.collection import Collection, CollectionProduct
from models.customer import CustomerProfile
from models.order import Order
from models.product import Product
from models.product_variant import ProductVariant
from models.stock_reservation import StockReservation

pytestmark = pytest.mark.anyio


async def _make_category(db: AsyncSession) -> Category:
    category = Category(name="Audio", slug="audio", is_active=True, sort_order=0)
    db.add(category)
    await db.flush()
    return category


async def _make_product(
    db: AsyncSession,
    category_id: int,
    *,
    name: str,
    slug: str,
    stock: int = 5,
    offer_price: Decimal | None = None,
    specs: dict[str, object] | None = None,
    is_active: bool = True,
) -> Product:
    product = Product(
        name=name,
        slug=slug,
        category_id=category_id,
        product_type="single",
        price=Decimal("1000.00"),
        offer_price=offer_price,
        specs=specs or {},
        is_active=is_active,
        variants=[
            ProductVariant(
                sku=f"SKU-{slug.upper()}",
                options={},
                price=Decimal("1000.00"),
                stock=stock,
                track_stock=True,
                low_stock_alert=3,
                unit_cost=Decimal("500.00"),
                is_active=True,
            )
        ],
    )
    db.add(product)
    await db.flush()
    return product


async def test_public_catalog_filters_reserved_stock_and_specs(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    category = await _make_category(db_session)
    held = await _make_product(
        db_session,
        category.id,
        name="Wireless Headset",
        slug="wireless-headset",
        specs={"ram": 16},
        offer_price=Decimal("900.00"),
    )
    available = await _make_product(
        db_session,
        category.id,
        name="Wired Headset",
        slug="wired-headset",
        stock=4,
        specs={"ram": 16},
    )
    await _make_product(
        db_session,
        category.id,
        name="Inactive Headset",
        slug="inactive-headset",
        is_active=False,
    )
    profile = CustomerProfile(
        phone="01711111111",
        name="Catalog Reservation Customer",
        opt_in=False,
    )
    db_session.add(profile)
    await db_session.flush()
    db_session.add(
        Order(
            id=1,
            order_number="AT-CAT-000001",
            status="Pending",
            customer_profile_id=profile.id,
            user_id=None,
            name=profile.name,
            phone="01711111111",
            district="Dhaka",
            thana="Dhanmondi",
            address="House 1, Road 1",
            note=None,
            offers_opt_in=False,
            subtotal=Decimal("1000.00"),
            discount=Decimal("0.00"),
            delivery_charge=Decimal("60.00"),
            delivery_reason="zone_rate",
            total=Decimal("1060.00"),
            payment_method="cod",
            duplicate_of_id=None,
        )
    )
    await db_session.flush()
    db_session.add(
        StockReservation(
            order_id=1,
            product_id=held.id,
            variant_id=held.variants[0].id,
            phone="01711111111",
            qty=5,
            expires_at=utc_now() + timedelta(hours=1),
        )
    )
    await db_session.commit()

    response = await client.get(
        "/api/v1/products",
        params={
            "in_stock": "true",
            "offer": "false",
            "spec": ["ram:16"],
            "price_min": "900",
            "sort": "price_asc",
        },
    )

    assert response.status_code == 200
    body = response.json()
    assert body["total"] == 1
    assert body["items"][0]["id"] == available.id
    assert body["items"][0]["available_stock"] == 4
    assert body["items"][0]["in_stock"] is True


async def test_public_catalog_accepts_keyed_text_and_numeric_specs(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    category = await _make_category(db_session)
    matching = await _make_product(
        db_session,
        category.id,
        name="Gaming Laptop",
        slug="gaming-laptop",
        specs={
            "ram_gb": 16,
            "cpu": "Intel Core Ultra 7",
            "search_word": "true",
            "touchscreen": True,
        },
    )
    await _make_product(
        db_session,
        category.id,
        name="Other Laptop",
        slug="other-laptop",
        specs={
            "ram_gb": 32,
            "cpu": "Intel Core Ultra 7",
            "search_word": "true",
            "touchscreen": False,
        },
    )
    await db_session.commit()

    response = await client.get(
        "/api/v1/products",
        params=[
            ("spec[ram_gb]", "16"),
            ("spec[search_word]", "true"),
            ("spec", "cpu:Intel Core Ultra 7"),
            ("spec", "touchscreen:true"),
        ],
    )

    assert response.status_code == 200
    body = response.json()
    assert body["total"] == 1
    assert body["items"][0]["id"] == matching.id


async def test_autocomplete_and_collection_listing_return_storefront_cards(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    category = await _make_category(db_session)
    product = await _make_product(
        db_session,
        category.id,
        name="Wireless Headset",
        slug="wireless-headset",
        offer_price=Decimal("800.00"),
    )
    collection = Collection(
        name="Audio Sale",
        slug="audio-sale",
        is_active=True,
        show_on_home=True,
        home_position=0,
    )
    db_session.add(collection)
    await db_session.flush()
    db_session.add(
        CollectionProduct(
            collection_id=collection.id,
            product_id=product.id,
            position=0,
        )
    )
    await db_session.commit()

    search_response = await client.get(
        "/api/v1/products/search",
        params={"q": "headset"},
    )
    collection_response = await client.get(
        "/api/v1/collections/audio-sale/products",
        params={"page_size": 1},
    )

    assert search_response.status_code == 200
    assert search_response.json()["items"][0]["slug"] == "wireless-headset"
    assert search_response.json()["items"][0]["badge"] == {
        "type": "discount",
        "label": "20% OFF",
        "discount_percent": 20,
    }
    assert collection_response.status_code == 200
    assert collection_response.json()["total"] == 1
    assert collection_response.json()["items"][0]["available_stock"] == 5

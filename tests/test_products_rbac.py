"""Async tests for T05-A Products, Variants, JSONB specs validation, unit_cost gating, and RBAC."""

from collections.abc import AsyncGenerator
from decimal import Decimal
from io import BytesIO
from pathlib import Path
from typing import Any

import pytest
from botocore.exceptions import BotoCoreError, ClientError
from httpx import ASGITransport, AsyncClient
from PIL import Image
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from core.config import Settings, get_settings
from core.constants import (
    CSRF_HEADER_NAME,
    ROLE_ADMIN,
    ROLE_OPERATOR,
    ROLE_SUPER_ADMIN,
)
from core.database import get_db
from core.exceptions import StorageError
from core.security import rate_limiter
from integrations.storage import (
    LocalDiskStorageAdapter,
    S3StorageAdapter,
    _get_cached_s3_adapter,
    get_storage_adapter,
    get_storage_dependency,
    process_product_image,
)
from main import create_app
from models.attribute import AttributeDef
from models.audit_log import AuditLog
from models.brand import Brand
from models.category import Category
from models.product import Product
from models.product_image import ProductImage
from models.product_variant import ProductVariant
from tests.conftest import make_admin, make_customer

pytestmark = pytest.mark.anyio


async def _login_actor(
    client: AsyncClient,
    db_session: AsyncSession,
    *,
    actor_kind: str,
    email_prefix: str,
) -> str:
    if actor_kind in {ROLE_SUPER_ADMIN, ROLE_ADMIN, ROLE_OPERATOR}:
        email = f"{email_prefix}-{actor_kind}@aethertech.local"
        await make_admin(
            db_session,
            email=email,
            password="RolePassword123!",
            role=actor_kind,
        )
        res = await client.post(
            "/api/v1/admin/auth/login",
            json={"email": email, "password": "RolePassword123!"},
        )
        assert res.status_code == 200
        return str(res.json()["csrf_token"])

    if actor_kind == "customer":
        phone_tail = f"{abs(hash(email_prefix)) % 100000000:08d}"
        phone = f"018{phone_tail}"
        await make_customer(
            db_session,
            phone=phone,
            email=f"{email_prefix}-cust@example.com",
            password="CustPassword123!",
        )
        res = await client.post(
            "/api/v1/auth/login",
            json={"identifier": phone, "password": "CustPassword123!"},
        )
        assert res.status_code == 200
        return str(res.json()["csrf_token"])

    csrf_res = await client.get("/api/v1/admin/auth/csrf")
    return str(csrf_res.json()["csrf_token"])


async def _make_category_with_schema(
    db: AsyncSession,
    *,
    name: str = "Laptops",
    slug: str = "laptops",
) -> Category:
    category = Category(name=name, slug=slug, is_active=True, sort_order=0)
    db.add(category)
    await db.flush()

    db.add_all(
        [
            AttributeDef(
                category_id=category.id,
                key="cpu",
                label="Processor",
                type="text",
                is_filterable=True,
                sort_order=1,
            ),
            AttributeDef(
                category_id=category.id,
                key="ram_gb",
                label="RAM",
                type="number",
                unit="GB",
                is_filterable=True,
                sort_order=2,
            ),
            AttributeDef(
                category_id=category.id,
                key="touchscreen",
                label="Touchscreen",
                type="boolean",
                is_filterable=False,
                sort_order=3,
            ),
            AttributeDef(
                category_id=category.id,
                key="panel_type",
                label="Panel Type",
                type="select",
                options=["IPS", "OLED", "Mini-LED"],
                is_filterable=True,
                sort_order=4,
            ),
        ]
    )
    await db.commit()
    await db.refresh(category)
    return category


async def _make_brand(
    db: AsyncSession,
    *,
    name: str = "ASUS",
    slug: str = "asus",
) -> Brand:
    brand = Brand(name=name, slug=slug, is_active=True, sort_order=0)
    db.add(brand)
    await db.commit()
    await db.refresh(brand)
    return brand


async def _make_product_with_variants(
    db: AsyncSession,
    *,
    category_id: int,
    brand_id: int | None = None,
    name: str = "ASUS Zenbook 14",
    slug: str = "asus-zenbook-14",
    product_type: str = "variable",
    variant_count: int = 2,
    unit_cost: Decimal | None = Decimal("95000.00"),
) -> Product:
    variants = [
        ProductVariant(
            sku=f"{slug.upper()}-V{idx + 1}",
            options={"storage": f"{512 * (idx + 1)}GB"},
            price=Decimal("120000.00") + Decimal(idx * 10000),
            stock=5 + idx,
            track_stock=True,
            low_stock_alert=3,
            unit_cost=unit_cost,
            is_active=True,
        )
        for idx in range(variant_count)
    ]
    product = Product(
        name=name,
        slug=slug,
        category_id=category_id,
        brand_id=brand_id,
        product_type=product_type,
        price=Decimal("120000.00"),
        offer_price=Decimal("115000.00"),
        specs={"cpu": "Intel Core Ultra 7", "ram_gb": 16, "touchscreen": False},
        warranty_type="Brand Warranty",
        warranty_months=24,
        is_active=True,
        variants=variants,
    )
    db.add(product)
    await db.commit()
    loaded = await db.scalar(
        select(Product)
        .options(selectinload(Product.variants))
        .where(Product.id == product.id)
    )
    assert loaded is not None
    return loaded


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
async def test_rbac_list_products(
    client: AsyncClient,
    db_session: AsyncSession,
    actor_kind: str,
    expected_status: int,
) -> None:
    await _login_actor(client, db_session, actor_kind=actor_kind, email_prefix="prod-list")
    res = await client.get("/api/v1/admin/products")
    assert res.status_code == expected_status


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
async def test_rbac_get_product(
    client: AsyncClient,
    db_session: AsyncSession,
    actor_kind: str,
    expected_status: int,
) -> None:
    cat = await _make_category_with_schema(db_session, slug=f"laptops-get-{actor_kind}")
    product = await _make_product_with_variants(
        db_session,
        category_id=cat.id,
        slug=f"zenbook-get-{actor_kind}",
    )
    await _login_actor(client, db_session, actor_kind=actor_kind, email_prefix="prod-get")
    res = await client.get(f"/api/v1/admin/products/{product.id}")
    assert res.status_code == expected_status


@pytest.mark.parametrize(
    ("actor_kind", "expected_status"),
    [
        (ROLE_SUPER_ADMIN, 201),
        (ROLE_ADMIN, 201),
        (ROLE_OPERATOR, 403),
        ("customer", 401),
        ("anonymous", 401),
    ],
)
async def test_rbac_create_product(
    client: AsyncClient,
    db_session: AsyncSession,
    actor_kind: str,
    expected_status: int,
) -> None:
    cat = await _make_category_with_schema(db_session, slug=f"laptops-crt-{actor_kind}")
    csrf = await _login_actor(client, db_session, actor_kind=actor_kind, email_prefix="prod-crt")
    res = await client.post(
        "/api/v1/admin/products",
        headers={CSRF_HEADER_NAME: csrf},
        json={
            "name": f"ThinkPad X1 {actor_kind}",
            "category_id": cat.id,
            "product_type": "single",
            "price": "150000.00",
            "variants": [
                {
                    "sku": f"X1-{actor_kind.upper()}",
                    "options": {"color": "Black"},
                    "price": "150000.00",
                    "stock": 4,
                    "unit_cost": "130000.00",
                }
            ],
        },
    )
    assert res.status_code == expected_status


@pytest.mark.parametrize(
    ("actor_kind", "expected_status"),
    [
        (ROLE_SUPER_ADMIN, 200),
        (ROLE_ADMIN, 200),
        (ROLE_OPERATOR, 403),
        ("customer", 401),
        ("anonymous", 401),
    ],
)
async def test_rbac_update_product(
    client: AsyncClient,
    db_session: AsyncSession,
    actor_kind: str,
    expected_status: int,
) -> None:
    cat = await _make_category_with_schema(db_session, slug=f"laptops-upd-{actor_kind}")
    product = await _make_product_with_variants(
        db_session,
        category_id=cat.id,
        slug=f"zenbook-upd-{actor_kind}",
    )
    csrf = await _login_actor(client, db_session, actor_kind=actor_kind, email_prefix="prod-upd")
    res = await client.patch(
        f"/api/v1/admin/products/{product.id}",
        headers={CSRF_HEADER_NAME: csrf},
        json={"name": "ASUS Zenbook 14 OLED"},
    )
    assert res.status_code == expected_status


@pytest.mark.parametrize(
    ("actor_kind", "expected_status"),
    [
        (ROLE_SUPER_ADMIN, 200),
        (ROLE_ADMIN, 200),
        (ROLE_OPERATOR, 403),
        ("customer", 401),
        ("anonymous", 401),
    ],
)
async def test_rbac_delete_product(
    client: AsyncClient,
    db_session: AsyncSession,
    actor_kind: str,
    expected_status: int,
) -> None:
    cat = await _make_category_with_schema(db_session, slug=f"laptops-del-{actor_kind}")
    product = await _make_product_with_variants(
        db_session,
        category_id=cat.id,
        slug=f"zenbook-del-{actor_kind}",
    )
    csrf = await _login_actor(client, db_session, actor_kind=actor_kind, email_prefix="prod-del")
    res = await client.delete(
        f"/api/v1/admin/products/{product.id}",
        headers={CSRF_HEADER_NAME: csrf},
    )
    assert res.status_code == expected_status


@pytest.mark.parametrize(
    ("actor_kind", "expected_status"),
    [
        (ROLE_SUPER_ADMIN, 201),
        (ROLE_ADMIN, 201),
        (ROLE_OPERATOR, 403),
        ("customer", 401),
        ("anonymous", 401),
    ],
)
async def test_rbac_create_variant(
    client: AsyncClient,
    db_session: AsyncSession,
    actor_kind: str,
    expected_status: int,
) -> None:
    cat = await _make_category_with_schema(db_session, slug=f"laptops-vcrt-{actor_kind}")
    product = await _make_product_with_variants(
        db_session,
        category_id=cat.id,
        slug=f"zenbook-vcrt-{actor_kind}",
        product_type="variable",
        variant_count=1,
    )
    csrf = await _login_actor(client, db_session, actor_kind=actor_kind, email_prefix="prod-vcrt")
    res = await client.post(
        f"/api/v1/admin/products/{product.id}/variants",
        headers={CSRF_HEADER_NAME: csrf},
        json={
            "sku": f"ADD-VAR-{actor_kind.upper()}",
            "options": {"storage": "1TB"},
            "price": "135000.00",
            "stock": 2,
        },
    )
    assert res.status_code == expected_status


@pytest.mark.parametrize(
    ("actor_kind", "expected_status"),
    [
        (ROLE_SUPER_ADMIN, 200),
        (ROLE_ADMIN, 200),
        (ROLE_OPERATOR, 403),
        ("customer", 401),
        ("anonymous", 401),
    ],
)
async def test_rbac_update_variant(
    client: AsyncClient,
    db_session: AsyncSession,
    actor_kind: str,
    expected_status: int,
) -> None:
    cat = await _make_category_with_schema(db_session, slug=f"laptops-vupd-{actor_kind}")
    product = await _make_product_with_variants(
        db_session,
        category_id=cat.id,
        slug=f"zenbook-vupd-{actor_kind}",
    )
    variant_id = product.variants[0].id
    csrf = await _login_actor(client, db_session, actor_kind=actor_kind, email_prefix="prod-vupd")
    res = await client.patch(
        f"/api/v1/admin/products/{product.id}/variants/{variant_id}",
        headers={CSRF_HEADER_NAME: csrf},
        json={"price": "145000.00"},
    )
    assert res.status_code == expected_status


@pytest.mark.parametrize(
    ("actor_kind", "expected_status"),
    [
        (ROLE_SUPER_ADMIN, 200),
        (ROLE_ADMIN, 200),
        (ROLE_OPERATOR, 403),
        ("customer", 401),
        ("anonymous", 401),
    ],
)
async def test_rbac_delete_variant(
    client: AsyncClient,
    db_session: AsyncSession,
    actor_kind: str,
    expected_status: int,
) -> None:
    cat = await _make_category_with_schema(db_session, slug=f"laptops-vdel-{actor_kind}")
    product = await _make_product_with_variants(
        db_session,
        category_id=cat.id,
        slug=f"zenbook-vdel-{actor_kind}",
        variant_count=2,
    )
    variant_id = product.variants[1].id
    csrf = await _login_actor(client, db_session, actor_kind=actor_kind, email_prefix="prod-vdel")
    res = await client.delete(
        f"/api/v1/admin/products/{product.id}/variants/{variant_id}",
        headers={CSRF_HEADER_NAME: csrf},
    )
    assert res.status_code == expected_status


async def test_operator_unit_cost_redacted_while_persisted_intact(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    cat = await _make_category_with_schema(db_session, slug="laptops-cost")
    product = await _make_product_with_variants(
        db_session,
        category_id=cat.id,
        slug="zenbook-cost",
        unit_cost=Decimal("88500.50"),
    )

    # Operator sees unit_cost=None on both list and detail responses.
    await _login_actor(client, db_session, actor_kind=ROLE_OPERATOR, email_prefix="cost-op")
    list_op = await client.get("/api/v1/admin/products")
    assert list_op.status_code == 200
    assert list_op.json()["total"] == 1
    for variant in list_op.json()["items"][0]["variants"]:
        assert variant["unit_cost"] is None

    detail_op = await client.get(f"/api/v1/admin/products/{product.id}")
    assert detail_op.status_code == 200
    for variant in detail_op.json()["variants"]:
        assert variant["unit_cost"] is None

    # Admin and Super Admin see the persisted unit_cost.
    await _login_actor(client, db_session, actor_kind=ROLE_ADMIN, email_prefix="cost-adm")
    detail_admin = await client.get(f"/api/v1/admin/products/{product.id}")
    assert detail_admin.status_code == 200
    assert [v["unit_cost"] for v in detail_admin.json()["variants"]] == ["88500.50", "88500.50"]

    await _login_actor(client, db_session, actor_kind=ROLE_SUPER_ADMIN, email_prefix="cost-sa")
    list_sa = await client.get("/api/v1/admin/products")
    assert list_sa.status_code == 200
    assert [v["unit_cost"] for v in list_sa.json()["items"][0]["variants"]] == [
        "88500.50",
        "88500.50",
    ]

    # DB rows were never mutated by Operator reads.
    persisted_costs = list(
        (
            await db_session.scalars(
                select(ProductVariant.unit_cost)
                .where(ProductVariant.product_id == product.id)
                .order_by(ProductVariant.id.asc())
            )
        ).all()
    )
    assert persisted_costs == [Decimal("88500.50"), Decimal("88500.50")]


async def test_product_specs_validation_and_category_change_revalidation(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    laptops = await _make_category_with_schema(db_session, name="Laptops", slug="laptops-specs")
    monitors = Category(name="Monitors", slug="monitors-specs", is_active=True, sort_order=1)
    db_session.add(monitors)
    await db_session.flush()
    db_session.add(
        AttributeDef(
            category_id=monitors.id,
            key="refresh_hz",
            label="Refresh Rate",
            type="number",
            unit="Hz",
            is_filterable=True,
            sort_order=1,
        )
    )
    await db_session.commit()

    csrf = await _login_actor(client, db_session, actor_kind=ROLE_ADMIN, email_prefix="specs-adm")

    base_payload = {
        "name": "ROG Zephyrus G16",
        "category_id": laptops.id,
        "product_type": "single",
        "price": "240000.00",
        "variants": [{"sku": "G16-BASE", "price": "240000.00", "stock": 3}],
    }

    # Unknown spec key -> 422.
    bad_unknown = await client.post(
        "/api/v1/admin/products",
        headers={CSRF_HEADER_NAME: csrf},
        json={**base_payload, "specs": {"unknown_key": "value"}},
    )
    assert bad_unknown.status_code == 422
    assert "specs.unknown_key" in bad_unknown.json()["field_errors"]

    # Boolean passed for number spec -> 422 (Python bool is subclass of int!).
    bad_bool_for_num = await client.post(
        "/api/v1/admin/products",
        headers={CSRF_HEADER_NAME: csrf},
        json={**base_payload, "specs": {"ram_gb": True}},
    )
    assert bad_bool_for_num.status_code == 422
    assert "specs.ram_gb" in bad_bool_for_num.json()["field_errors"]

    # String passed for boolean spec -> 422.
    bad_str_for_bool = await client.post(
        "/api/v1/admin/products",
        headers={CSRF_HEADER_NAME: csrf},
        json={**base_payload, "specs": {"touchscreen": "yes"}},
    )
    assert bad_str_for_bool.status_code == 422

    # Invalid select option -> 422.
    bad_select = await client.post(
        "/api/v1/admin/products",
        headers={CSRF_HEADER_NAME: csrf},
        json={**base_payload, "specs": {"panel_type": "TN"}},
    )
    assert bad_select.status_code == 422

    # Non-string passed for text spec -> 422.
    bad_text = await client.post(
        "/api/v1/admin/products",
        headers={CSRF_HEADER_NAME: csrf},
        json={**base_payload, "specs": {"cpu": 14900}},
    )
    assert bad_text.status_code == 422

    # Missing category -> 404.
    missing_cat = await client.post(
        "/api/v1/admin/products",
        headers={CSRF_HEADER_NAME: csrf},
        json={**base_payload, "category_id": 99999},
    )
    assert missing_cat.status_code == 404

    # Missing brand -> 404.
    missing_brand = await client.post(
        "/api/v1/admin/products",
        headers={CSRF_HEADER_NAME: csrf},
        json={**base_payload, "brand_id": 99999},
    )
    assert missing_brand.status_code == 404

    # Valid text, number, boolean, and select specs succeed -> 201.
    ok_res = await client.post(
        "/api/v1/admin/products",
        headers={CSRF_HEADER_NAME: csrf},
        json={
            **base_payload,
            "specs": {
                "cpu": "Intel Core Ultra 9 185H",
                "ram_gb": 32.0,
                "touchscreen": False,
                "panel_type": "OLED",
            },
        },
    )
    assert ok_res.status_code == 201
    product_id = ok_res.json()["id"]

    # Changing category_id without updating specs re-validates existing specs -> 422.
    bad_cat_change = await client.patch(
        f"/api/v1/admin/products/{product_id}",
        headers={CSRF_HEADER_NAME: csrf},
        json={"category_id": monitors.id},
    )
    assert bad_cat_change.status_code == 422

    # Changing category_id together with valid specs for new category succeeds -> 200.
    ok_cat_change = await client.patch(
        f"/api/v1/admin/products/{product_id}",
        headers={CSRF_HEADER_NAME: csrf},
        json={"category_id": monitors.id, "specs": {"refresh_hz": 240}},
    )
    assert ok_cat_change.status_code == 200
    assert ok_cat_change.json()["category_id"] == monitors.id
    assert ok_cat_change.json()["specs"] == {"refresh_hz": 240}


async def test_product_variant_crud_validation_conflicts_soft_delete_and_audit(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    cat = await _make_category_with_schema(db_session, name="Laptops", slug="laptops-crud")
    brand = await _make_brand(db_session, name="Lenovo", slug="lenovo")
    cat_id = cat.id
    brand_id = brand.id
    csrf = await _login_actor(client, db_session, actor_kind=ROLE_ADMIN, email_prefix="prod-crud")

    # Missing CSRF on POST returns 403.
    no_csrf = await client.post(
        "/api/v1/admin/products",
        json={
            "name": "No CSRF Product",
            "category_id": cat.id,
            "price": "1000.00",
            "variants": [{"sku": "NOCSRF-1", "price": "1000.00"}],
        },
    )
    assert no_csrf.status_code == 403

    # Invalid offer_price >= price and conflicting delivery flags -> 422.
    assert (
        await client.post(
            "/api/v1/admin/products",
            headers={CSRF_HEADER_NAME: csrf},
            json={
                "name": "Bad Offer",
                "category_id": cat.id,
                "price": "1000.00",
                "offer_price": "1000.00",
                "variants": [{"sku": "BAD-OFFER", "price": "1000.00"}],
            },
        )
    ).status_code == 422

    assert (
        await client.post(
            "/api/v1/admin/products",
            headers={CSRF_HEADER_NAME: csrf},
            json={
                "name": "Bad Delivery Flags",
                "category_id": cat.id,
                "price": "1000.00",
                "always_charge_delivery": True,
                "free_delivery": True,
                "variants": [{"sku": "BAD-DELIV", "price": "1000.00"}],
            },
        )
    ).status_code == 422

    # Single product with 2 variants -> 422.
    assert (
        await client.post(
            "/api/v1/admin/products",
            headers={CSRF_HEADER_NAME: csrf},
            json={
                "name": "Single Two Variants",
                "category_id": cat.id,
                "product_type": "single",
                "price": "1000.00",
                "variants": [
                    {"sku": "S2V-1", "price": "1000.00"},
                    {"sku": "S2V-2", "price": "1000.00"},
                ],
            },
        )
    ).status_code == 422

    # Create variable product with 2 variants.
    create_res = await client.post(
        "/api/v1/admin/products",
        headers={CSRF_HEADER_NAME: csrf},
        json={
            "name": "Lenovo Legion Pro 5",
            "category_id": cat.id,
            "brand_id": brand.id,
            "product_type": "variable",
            "price": "185000.00",
            "offer_price": "179000.00",
            "specs": {
                "cpu": "Ryzen 7 7745HX",
                "ram_gb": 16,
                "touchscreen": False,
                "panel_type": "IPS",
            },
            "warranty_type": "Brand Warranty",
            "warranty_months": 24,
            "delivery_charge": "150.00",
            "always_charge_delivery": True,
            "always_reserve": True,
            "best_selling_pin": True,
            "short_description": "Gaming laptop",
            "description": "<p>Full gaming specs</p>",
            "seo": {
                "title": "Lenovo Legion Pro 5 Price in BD",
                "description": "Buy Legion Pro 5",
            },
            "variants": [
                {
                    "sku": "LEGION-16-512",
                    "options": {"ram": "16GB", "storage": "512GB"},
                    "price": "185000.00",
                    "stock": 5,
                    "unit_cost": "160000.00",
                },
                {
                    "sku": "LEGION-32-1TB",
                    "options": {"ram": "32GB", "storage": "1TB"},
                    "price": "205000.00",
                    "stock": 0,
                    "unit_cost": "178000.00",
                },
            ],
        },
    )
    assert create_res.status_code == 201
    prod_data = create_res.json()
    assert prod_data["slug"] == "lenovo-legion-pro-5"
    assert len(prod_data["variants"]) == 2
    product_id = prod_data["id"]
    variant1_id = prod_data["variants"][0]["id"]
    variant2_id = prod_data["variants"][1]["id"]

    # Duplicate SKU on product create -> 409.
    dup_sku_prod = await client.post(
        "/api/v1/admin/products",
        headers={CSRF_HEADER_NAME: csrf},
        json={
            "name": "Duplicate SKU Laptop",
            "category_id": cat.id,
            "product_type": "single",
            "price": "100000.00",
            "variants": [{"sku": "LEGION-16-512", "price": "100000.00"}],
        },
    )
    assert dup_sku_prod.status_code == 409

    # Duplicate slug -> 409.
    dup_slug = await client.post(
        "/api/v1/admin/products",
        headers={CSRF_HEADER_NAME: csrf},
        json={
            "name": "Another Legion",
            "slug": "lenovo-legion-pro-5",
            "category_id": cat.id,
            "product_type": "single",
            "price": "100000.00",
            "variants": [{"sku": "LEGION-OTHER", "price": "100000.00"}],
        },
    )
    assert dup_slug.status_code == 409

    # Cannot switch variable product with 2 variants to single -> 422.
    assert (
        await client.patch(
            f"/api/v1/admin/products/{product_id}",
            headers={CSRF_HEADER_NAME: csrf},
            json={"product_type": "single"},
        )
    ).status_code == 422

    # Missing CSRF on PATCH and DELETE returns 403.
    assert (
        await client.patch(
            f"/api/v1/admin/products/{product_id}",
            json={"name": "No CSRF Patch"},
        )
    ).status_code == 403
    assert (
        await client.delete(
            f"/api/v1/admin/products/{product_id}",
        )
    ).status_code == 403

    # PATCH product fields + cross-field validation against existing price and offer_price.
    assert (
        await client.patch(
            f"/api/v1/admin/products/{product_id}",
            headers={CSRF_HEADER_NAME: csrf},
            json={"offer_price": "190000.00"},
        )
    ).status_code == 422
    assert (
        await client.patch(
            f"/api/v1/admin/products/{product_id}",
            headers={CSRF_HEADER_NAME: csrf},
            json={"price": "175000.00"},
        )
    ).status_code == 422

    upd_prod = await client.patch(
        f"/api/v1/admin/products/{product_id}",
        headers={CSRF_HEADER_NAME: csrf},
        json={"offer_price": None, "specs": {"cpu": "Ryzen 9 7945HX", "ram_gb": 32}},
    )
    assert upd_prod.status_code == 200
    assert upd_prod.json()["offer_price"] is None
    assert upd_prod.json()["specs"]["cpu"] == "Ryzen 9 7945HX"

    # Search by variant SKU & filter by brand/type.
    search_sku = await client.get(
        f"/api/v1/admin/products?search=LEGION-32-1TB&brand_id={brand.id}&product_type=variable"
    )
    assert search_sku.status_code == 200
    assert search_sku.json()["total"] == 1
    assert search_sku.json()["items"][0]["id"] == product_id

    # Add a 3rd variant -> 201, duplicate SKU -> 409.
    assert (
        await client.post(
            f"/api/v1/admin/products/{product_id}/variants",
            headers={CSRF_HEADER_NAME: csrf},
            json={"sku": "LEGION-16-512", "price": "190000.00"},
        )
    ).status_code == 409

    add_var = await client.post(
        f"/api/v1/admin/products/{product_id}/variants",
        headers={CSRF_HEADER_NAME: csrf},
        json={
            "sku": "LEGION-64-2TB",
            "options": {"ram": "64GB", "storage": "2TB"},
            "price": "245000.00",
            "stock": 0,
            "unit_cost": "210000.00",
        },
    )
    assert add_var.status_code == 201
    variant3_id = add_var.json()["id"]

    # Direct stock mutation via product variant PATCH is forbidden (422).
    blocked_stock_patch = await client.patch(
        f"/api/v1/admin/products/{product_id}/variants/{variant3_id}",
        headers={CSRF_HEADER_NAME: csrf},
        json={"stock": 99},
    )
    assert blocked_stock_patch.status_code == 422

    # Update variant (non-stock fields).
    upd_var = await client.patch(
        f"/api/v1/admin/products/{product_id}/variants/{variant3_id}",
        headers={CSRF_HEADER_NAME: csrf},
        json={"price": "240000.00"},
    )
    assert upd_var.status_code == 200
    assert upd_var.json()["price"] == "240000.00"
    assert upd_var.json()["stock"] == 0

    # Delete variants until 1 remains, then deleting last variant fails (409).
    assert (
        await client.delete(
            f"/api/v1/admin/products/{product_id}/variants/{variant3_id}",
            headers={CSRF_HEADER_NAME: csrf},
        )
    ).status_code == 200
    assert (
        await client.delete(
            f"/api/v1/admin/products/{product_id}/variants/{variant2_id}",
            headers={CSRF_HEADER_NAME: csrf},
        )
    ).status_code == 200
    last_var_del = await client.delete(
        f"/api/v1/admin/products/{product_id}/variants/{variant1_id}",
        headers={CSRF_HEADER_NAME: csrf},
    )
    assert last_var_del.status_code == 409

    # Switching to single now succeeds since 1 variant remains;
    # adding a 2nd variant while single fails (422).
    assert (
        await client.patch(
            f"/api/v1/admin/products/{product_id}",
            headers={CSRF_HEADER_NAME: csrf},
            json={"product_type": "single"},
        )
    ).status_code == 200
    assert (
        await client.post(
            f"/api/v1/admin/products/{product_id}/variants",
            headers={CSRF_HEADER_NAME: csrf},
            json={"sku": "LEGION-EXTRA", "price": "190000.00"},
        )
    ).status_code == 422

    # Category and Brand referenced by product cannot be deleted (RESTRICT -> 409).
    assert (
        await client.delete(
            f"/api/v1/admin/categories/{cat_id}",
            headers={CSRF_HEADER_NAME: csrf},
        )
    ).status_code == 409
    assert (
        await client.delete(
            f"/api/v1/admin/brands/{brand_id}",
            headers={CSRF_HEADER_NAME: csrf},
        )
    ).status_code == 409

    # Soft delete product: hidden from list/detail/variant endpoints, DB retains deleted_at.
    del_prod = await client.delete(
        f"/api/v1/admin/products/{product_id}",
        headers={CSRF_HEADER_NAME: csrf},
    )
    assert del_prod.status_code == 200
    assert (await client.get(f"/api/v1/admin/products/{product_id}")).status_code == 404
    assert (await client.get("/api/v1/admin/products")).json()["total"] == 0
    assert (
        await client.post(
            f"/api/v1/admin/products/{product_id}/variants",
            headers={CSRF_HEADER_NAME: csrf},
            json={"sku": "AFTER-DEL", "price": "1000.00"},
        )
    ).status_code == 404

    db_product = await db_session.scalar(select(Product).where(Product.id == product_id))
    assert db_product is not None
    assert db_product.deleted_at is not None
    assert db_product.is_active is False

    # Audit logs recorded for both product and variant actions.
    product_audit = list(
        (
            await db_session.scalars(
                select(AuditLog.action)
                .where(AuditLog.entity == f"product:{product_id}")
                .order_by(AuditLog.id.asc())
            )
        ).all()
    )
    assert product_audit == [
        "product.created",
        "product.updated",
        "product.updated",
        "product.deleted",
    ]

    variant_audit = list(
        (
            await db_session.scalars(
                select(AuditLog.action)
                .where(AuditLog.entity == f"product_variant:{variant3_id}")
                .order_by(AuditLog.id.asc())
            )
        ).all()
    )
    assert variant_audit == [
        "product_variant.created",
        "product_variant.updated",
        "product_variant.deleted",
    ]


class FakeStorage:
    """In-memory StorageInterface double for image upload/delete tests."""

    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}
        self.upload_calls: list[dict[str, object]] = []
        self.deleted_keys: list[str] = []

    async def upload_bytes(
        self,
        *,
        key: str,
        data: bytes,
        content_type: str,
        cache_control: str,
    ) -> str:
        self.objects[key] = data
        self.upload_calls.append(
            {
                "key": key,
                "size": len(data),
                "content_type": content_type,
                "cache_control": cache_control,
            }
        )
        return f"https://cdn.example.test/{key}"

    async def delete_object(self, *, key: str) -> None:
        self.deleted_keys.append(key)
        self.objects.pop(key, None)


def _make_image_bytes(
    *,
    fmt: str = "PNG",
    size: tuple[int, int] = (1600, 900),
    color: tuple[int, int, int] | tuple[int, int, int, int] = (20, 120, 220),
) -> bytes:
    mode = "RGBA" if len(color) == 4 else "RGB"
    buf = BytesIO()
    Image.new(mode, size, color).save(buf, format=fmt)
    return buf.getvalue()


@pytest.fixture()
def fake_storage() -> FakeStorage:
    return FakeStorage()


@pytest.fixture()
async def image_client(
    db_session: AsyncSession,
    test_settings: Settings,
    fake_storage: FakeStorage,
) -> AsyncGenerator[AsyncClient]:
    """Create an async httpx client overriding storage with FakeStorage."""
    rate_limiter.reset()
    app = create_app()

    async def _override_get_db() -> AsyncGenerator[AsyncSession]:
        yield db_session

    app.dependency_overrides[get_db] = _override_get_db
    app.dependency_overrides[get_settings] = lambda: test_settings
    app.dependency_overrides[get_storage_dependency] = lambda: fake_storage
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as async_client:
        yield async_client
    app.dependency_overrides.clear()
    rate_limiter.reset()


@pytest.mark.parametrize(
    ("actor_kind", "expected_status"),
    [
        (ROLE_SUPER_ADMIN, 201),
        (ROLE_ADMIN, 201),
        (ROLE_OPERATOR, 403),
        ("customer", 401),
        ("anonymous", 401),
    ],
)
async def test_rbac_upload_product_image(
    image_client: AsyncClient,
    db_session: AsyncSession,
    actor_kind: str,
    expected_status: int,
) -> None:
    cat = await _make_category_with_schema(db_session, slug=f"laptops-img-up-{actor_kind}")
    product = await _make_product_with_variants(
        db_session,
        category_id=cat.id,
        slug=f"zenbook-img-up-{actor_kind}",
    )
    csrf = await _login_actor(
        image_client,
        db_session,
        actor_kind=actor_kind,
        email_prefix="img-up",
    )
    png_bytes = _make_image_bytes(fmt="PNG", size=(800, 500))
    res = await image_client.post(
        f"/api/v1/admin/products/{product.id}/images",
        headers={CSRF_HEADER_NAME: csrf},
        files={"file": ("photo.png", png_bytes, "image/png")},
    )
    assert res.status_code == expected_status


@pytest.mark.parametrize(
    ("actor_kind", "expected_status"),
    [
        (ROLE_SUPER_ADMIN, 200),
        (ROLE_ADMIN, 200),
        (ROLE_OPERATOR, 403),
        ("customer", 401),
        ("anonymous", 401),
    ],
)
async def test_rbac_reorder_product_images(
    image_client: AsyncClient,
    db_session: AsyncSession,
    actor_kind: str,
    expected_status: int,
) -> None:
    cat = await _make_category_with_schema(db_session, slug=f"laptops-img-ord-{actor_kind}")
    product = await _make_product_with_variants(
        db_session,
        category_id=cat.id,
        slug=f"zenbook-img-ord-{actor_kind}",
    )
    img1 = ProductImage(
        product_id=product.id,
        url="https://cdn.example.test/p/1.webp",
        storage_key=f"products/{product.id}/one-{actor_kind}.webp",
        position=0,
    )
    img2 = ProductImage(
        product_id=product.id,
        url="https://cdn.example.test/p/2.webp",
        storage_key=f"products/{product.id}/two-{actor_kind}.webp",
        position=1,
    )
    db_session.add_all([img1, img2])
    await db_session.commit()
    await db_session.refresh(img1)
    await db_session.refresh(img2)

    csrf = await _login_actor(
        image_client,
        db_session,
        actor_kind=actor_kind,
        email_prefix="img-ord",
    )
    res = await image_client.patch(
        f"/api/v1/admin/products/{product.id}/images/reorder",
        headers={CSRF_HEADER_NAME: csrf},
        json={"image_ids": [img2.id, img1.id]},
    )
    assert res.status_code == expected_status


@pytest.mark.parametrize(
    ("actor_kind", "expected_status"),
    [
        (ROLE_SUPER_ADMIN, 200),
        (ROLE_ADMIN, 200),
        (ROLE_OPERATOR, 403),
        ("customer", 401),
        ("anonymous", 401),
    ],
)
async def test_rbac_delete_product_image(
    image_client: AsyncClient,
    db_session: AsyncSession,
    actor_kind: str,
    expected_status: int,
) -> None:
    cat = await _make_category_with_schema(db_session, slug=f"laptops-img-del-{actor_kind}")
    product = await _make_product_with_variants(
        db_session,
        category_id=cat.id,
        slug=f"zenbook-img-del-{actor_kind}",
    )
    img = ProductImage(
        product_id=product.id,
        url="https://cdn.example.test/p/del.webp",
        storage_key=f"products/{product.id}/del-{actor_kind}.webp",
        position=0,
    )
    db_session.add(img)
    await db_session.commit()
    await db_session.refresh(img)

    csrf = await _login_actor(
        image_client,
        db_session,
        actor_kind=actor_kind,
        email_prefix="img-del",
    )
    res = await image_client.delete(
        f"/api/v1/admin/products/{product.id}/images/{img.id}",
        headers={CSRF_HEADER_NAME: csrf},
    )
    assert res.status_code == expected_status


async def test_product_image_upload_webp_crop_reorder_delete_and_audit(
    image_client: AsyncClient,
    db_session: AsyncSession,
    fake_storage: FakeStorage,
) -> None:
    cat = await _make_category_with_schema(db_session, slug="laptops-img-flow")
    product = await _make_product_with_variants(
        db_session,
        category_id=cat.id,
        slug="zenbook-img-flow",
    )
    foreign_product = await _make_product_with_variants(
        db_session,
        category_id=cat.id,
        slug="zenbook-img-foreign",
        variant_count=1,
    )
    foreign_img = ProductImage(
        product_id=foreign_product.id,
        url="https://cdn.example.test/foreign.webp",
        storage_key=f"products/{foreign_product.id}/foreign.webp",
        position=0,
    )
    db_session.add(foreign_img)
    await db_session.commit()
    await db_session.refresh(foreign_img)

    csrf = await _login_actor(
        image_client,
        db_session,
        actor_kind=ROLE_ADMIN,
        email_prefix="img-flow",
    )

    # Missing CSRF on all 3 image endpoints -> 403.
    png_rect = _make_image_bytes(fmt="PNG", size=(1600, 900), color=(10, 200, 100, 255))
    assert (
        await image_client.post(
            f"/api/v1/admin/products/{product.id}/images",
            files={"file": ("rect.png", png_rect, "image/png")},
        )
    ).status_code == 403
    assert (
        await image_client.patch(
            f"/api/v1/admin/products/{product.id}/images/reorder",
            json={"image_ids": [1]},
        )
    ).status_code == 403
    assert (
        await image_client.delete(
            f"/api/v1/admin/products/{product.id}/images/1",
        )
    ).status_code == 403

    # Upload 1st image (rectangular PNG -> 1000x1000 WebP).
    up1 = await image_client.post(
        f"/api/v1/admin/products/{product.id}/images",
        headers={CSRF_HEADER_NAME: csrf},
        files={"file": ("rect.png", png_rect, "image/png")},
    )
    assert up1.status_code == 201
    img1 = up1.json()
    assert img1["product_id"] == product.id
    assert img1["position"] == 0
    assert img1["storage_key"].startswith(f"products/{product.id}/")
    assert img1["storage_key"].endswith(".webp")
    assert img1["url"] == f"https://cdn.example.test/{img1['storage_key']}"

    stored_1 = fake_storage.objects[img1["storage_key"]]
    with Image.open(BytesIO(stored_1)) as decoded_1:
        assert decoded_1.format == "WEBP"
        assert decoded_1.size == (1000, 1000)

    # Upload 2nd image (rectangular JPEG -> 1000x1000 WebP at position 1).
    jpeg_rect = _make_image_bytes(fmt="JPEG", size=(700, 1200), color=(220, 50, 40))
    up2 = await image_client.post(
        f"/api/v1/admin/products/{product.id}/images",
        headers={CSRF_HEADER_NAME: csrf},
        files={"file": ("tall.jpg", jpeg_rect, "image/jpeg")},
    )
    assert up2.status_code == 201
    img2 = up2.json()
    assert img2["position"] == 1
    with Image.open(BytesIO(fake_storage.objects[img2["storage_key"]])) as decoded_2:
        assert decoded_2.format == "WEBP"
        assert decoded_2.size == (1000, 1000)

    # GET /products/{id} returns images in position order.
    detail = await image_client.get(f"/api/v1/admin/products/{product.id}")
    assert detail.status_code == 200
    assert [img["id"] for img in detail.json()["images"]] == [img1["id"], img2["id"]]

    # Reorder validation errors: duplicate, missing, or foreign image IDs -> 422.
    assert (
        await image_client.patch(
            f"/api/v1/admin/products/{product.id}/images/reorder",
            headers={CSRF_HEADER_NAME: csrf},
            json={"image_ids": [img1["id"], img1["id"]]},
        )
    ).status_code == 422
    assert (
        await image_client.patch(
            f"/api/v1/admin/products/{product.id}/images/reorder",
            headers={CSRF_HEADER_NAME: csrf},
            json={"image_ids": [img1["id"]]},
        )
    ).status_code == 422
    assert (
        await image_client.patch(
            f"/api/v1/admin/products/{product.id}/images/reorder",
            headers={CSRF_HEADER_NAME: csrf},
            json={"image_ids": [img1["id"], foreign_img.id]},
        )
    ).status_code == 422

    # Valid reorder swaps positions to 0..1.
    reorder_res = await image_client.patch(
        f"/api/v1/admin/products/{product.id}/images/reorder",
        headers={CSRF_HEADER_NAME: csrf},
        json={"image_ids": [img2["id"], img1["id"]]},
    )
    assert reorder_res.status_code == 200
    assert [(item["id"], item["position"]) for item in reorder_res.json()] == [
        (img2["id"], 0),
        (img1["id"], 1),
    ]

    detail_after_reorder = await image_client.get(f"/api/v1/admin/products/{product.id}")
    assert detail_after_reorder.status_code == 200
    assert [img["id"] for img in detail_after_reorder.json()["images"]] == [
        img2["id"],
        img1["id"],
    ]

    # Deleting foreign image scoped under product -> 404.
    assert (
        await image_client.delete(
            f"/api/v1/admin/products/{product.id}/images/{foreign_img.id}",
            headers={CSRF_HEADER_NAME: csrf},
        )
    ).status_code == 404

    # Delete image 1 -> 200, delete_object called, second delete -> 404.
    del_res = await image_client.delete(
        f"/api/v1/admin/products/{product.id}/images/{img1['id']}",
        headers={CSRF_HEADER_NAME: csrf},
    )
    assert del_res.status_code == 200
    assert img1["storage_key"] in fake_storage.deleted_keys
    assert img1["storage_key"] not in fake_storage.objects

    del_again = await image_client.delete(
        f"/api/v1/admin/products/{product.id}/images/{img1['id']}",
        headers={CSRF_HEADER_NAME: csrf},
    )
    assert del_again.status_code == 404

    # Audit log entries recorded for create, reorder, delete.
    img1_audit = list(
        (
            await db_session.scalars(
                select(AuditLog.action)
                .where(AuditLog.entity == f"product_image:{img1['id']}")
                .order_by(AuditLog.id.asc())
            )
        ).all()
    )
    assert img1_audit == ["product_image.created", "product_image.deleted"]

    reorder_audit = list(
        (
            await db_session.scalars(
                select(AuditLog.action)
                .where(
                    AuditLog.entity == f"product:{product.id}",
                    AuditLog.action == "product_image.reordered",
                )
            )
        ).all()
    )
    assert reorder_audit == ["product_image.reordered"]


async def test_product_image_upload_validation_rejects_without_calling_storage(
    image_client: AsyncClient,
    db_session: AsyncSession,
    fake_storage: FakeStorage,
    test_settings: Settings,
) -> None:
    cat = await _make_category_with_schema(db_session, slug="laptops-img-val")
    product = await _make_product_with_variants(
        db_session,
        category_id=cat.id,
        slug="zenbook-img-val",
    )
    csrf = await _login_actor(
        image_client,
        db_session,
        actor_kind=ROLE_ADMIN,
        email_prefix="img-val",
    )

    valid_png = _make_image_bytes(fmt="PNG", size=(200, 200))

    # Invalid MIME type -> 422.
    bad_mime = await image_client.post(
        f"/api/v1/admin/products/{product.id}/images",
        headers={CSRF_HEADER_NAME: csrf},
        files={"file": ("image.svg", b"<svg></svg>", "image/svg+xml")},
    )
    assert bad_mime.status_code == 422

    # Corrupt bytes with valid image MIME -> 422.
    corrupt = await image_client.post(
        f"/api/v1/admin/products/{product.id}/images",
        headers={CSRF_HEADER_NAME: csrf},
        files={"file": ("corrupt.png", b"not-a-real-png-payload", "image/png")},
    )
    assert corrupt.status_code == 422

    # Empty file -> 422.
    empty = await image_client.post(
        f"/api/v1/admin/products/{product.id}/images",
        headers={CSRF_HEADER_NAME: csrf},
        files={"file": ("empty.png", b"", "image/png")},
    )
    assert empty.status_code == 422

    # Oversize payload (> IMAGE_MAX_BYTES) -> 422.
    oversized = b"0" * (test_settings.IMAGE_MAX_BYTES + 1)
    too_big = await image_client.post(
        f"/api/v1/admin/products/{product.id}/images",
        headers={CSRF_HEADER_NAME: csrf},
        files={"file": ("huge.png", oversized, "image/png")},
    )
    assert too_big.status_code == 422

    # Valid MIME with mismatched/corrupt payload bytes (not PNG/JPEG/WEBP) -> 422.
    spoofed = await image_client.post(
        f"/api/v1/admin/products/{product.id}/images",
        headers={CSRF_HEADER_NAME: csrf},
        files={"file": ("spoof.webp", valid_png[:12], "image/webp")},
    )
    assert spoofed.status_code == 422

    assert fake_storage.upload_calls == []


async def test_local_disk_storage_adapter_and_factory(tmp_path: Path) -> None:
    adapter = LocalDiskStorageAdapter(
        media_root=tmp_path,
        api_origin="http://api.aethertech.local:8000",
    )
    url = await adapter.upload_bytes(
        key="products/42/sample.webp",
        data=b"webp-bytes",
        content_type="image/webp",
        cache_control="public, max-age=31536000, immutable",
    )
    assert url == "http://api.aethertech.local:8000/media/products/42/sample.webp"
    written = tmp_path / "products" / "42" / "sample.webp"
    assert written.read_bytes() == b"webp-bytes"

    await adapter.delete_object(key="products/42/sample.webp")
    assert not written.exists()

    # Path traversal and unsafe keys must be rejected.
    for bad_key in [
        "../escape.webp",
        "products/../../escape.webp",
        "/etc/passwd",
        "a\\b.webp",
        "products/42/bad\x00.webp",
    ]:
        with pytest.raises(StorageError) as exc_info:
            await adapter.upload_bytes(
                key=bad_key,
                data=b"x",
                content_type="image/webp",
                cache_control="no-cache",
            )
        assert exc_info.value.status_code == 400

    # Factory behavior: local fallback vs non-local 503 vs S3 configured.
    db_url = "sqlite+aiosqlite:///:memory:"
    cust_secret = "test-customer-secret-key-min-32-chars"
    admin_secret = "test-admin-secret-key-min-32-chars-ok"
    csrf_secret = "test-csrf-secret-key-min-32-chars-only"

    local_settings = Settings(
        APP_ENV="local",
        DATABASE_URL=db_url,
        JWT_CUSTOMER_SECRET=cust_secret,
        JWT_ADMIN_SECRET=admin_secret,
        CSRF_SECRET=csrf_secret,
        STORAGE_BUCKET="",
        STORAGE_ACCESS_KEY_ID="",
        STORAGE_SECRET_ACCESS_KEY="",
    )
    assert isinstance(get_storage_adapter(local_settings), LocalDiskStorageAdapter)

    prod_unconfigured = Settings(
        APP_ENV="production",
        DATABASE_URL=db_url,
        JWT_CUSTOMER_SECRET=cust_secret,
        JWT_ADMIN_SECRET=admin_secret,
        CSRF_SECRET=csrf_secret,
        STORAGE_BUCKET="",
        STORAGE_ACCESS_KEY_ID="",
        STORAGE_SECRET_ACCESS_KEY="",
    )
    with pytest.raises(StorageError) as prod_exc:
        get_storage_adapter(prod_unconfigured)
    assert prod_exc.value.status_code == 503

    s3_configured = Settings(
        APP_ENV="production",
        DATABASE_URL=db_url,
        JWT_CUSTOMER_SECRET=cust_secret,
        JWT_ADMIN_SECRET=admin_secret,
        CSRF_SECRET=csrf_secret,
        STORAGE_ENDPOINT_URL="https://example.r2.cloudflarestorage.com",
        STORAGE_BUCKET="aethertech-media",
        STORAGE_ACCESS_KEY_ID="test-access-key",
        STORAGE_SECRET_ACCESS_KEY="test-secret-key",
        STORAGE_PUBLIC_BASE_URL="https://cdn.aethertech.com",
    )
    assert isinstance(get_storage_adapter(s3_configured), S3StorageAdapter)
    assert get_storage_adapter(s3_configured) is get_storage_adapter(s3_configured)


async def test_s3_storage_adapter_mocked_put_delete_and_error_mapping(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    created_clients: list[dict[str, Any]] = []

    class FakeS3Client:
        def __init__(self) -> None:
            self.put_calls: list[dict[str, Any]] = []
            self.delete_calls: list[dict[str, Any]] = []
            self.put_error: Exception | None = None
            self.delete_error: Exception | None = None

        def put_object(self, **kwargs: Any) -> dict[str, Any]:
            if self.put_error is not None:
                raise self.put_error
            self.put_calls.append(kwargs)
            return {"ETag": '"abc"'}

        def delete_object(self, **kwargs: Any) -> dict[str, Any]:
            if self.delete_error is not None:
                raise self.delete_error
            self.delete_calls.append(kwargs)
            return {}

    fake_client = FakeS3Client()

    def _fake_boto3_client(service_name: str, **kwargs: Any) -> FakeS3Client:
        created_clients.append({"service_name": service_name, **kwargs})
        return fake_client

    monkeypatch.setattr("integrations.storage.boto3.client", _fake_boto3_client)
    _get_cached_s3_adapter.cache_clear()

    adapter_with_cdn = S3StorageAdapter(
        endpoint_url="https://acct.r2.cloudflarestorage.com/",
        region="auto",
        bucket="aethertech-media",
        access_key_id="ak-secret-id",
        secret_access_key="sk-super-secret",
        public_base_url="https://cdn.aethertech.com/",
    )
    assert created_clients[0]["service_name"] == "s3"
    assert created_clients[0]["endpoint_url"] == "https://acct.r2.cloudflarestorage.com"
    assert created_clients[0]["region_name"] == "auto"

    url_cdn = await adapter_with_cdn.upload_bytes(
        key="/products/7/abc.webp",
        data=b"webp-payload",
        content_type="image/webp",
        cache_control="public, max-age=31536000, immutable",
    )
    assert url_cdn == "https://cdn.aethertech.com/products/7/abc.webp"
    assert fake_client.put_calls[-1] == {
        "Bucket": "aethertech-media",
        "Key": "products/7/abc.webp",
        "Body": b"webp-payload",
        "ContentType": "image/webp",
        "CacheControl": "public, max-age=31536000, immutable",
    }

    await adapter_with_cdn.delete_object(key="products/7/abc.webp")
    assert fake_client.delete_calls[-1] == {
        "Bucket": "aethertech-media",
        "Key": "products/7/abc.webp",
    }

    # Fallback URL without STORAGE_PUBLIC_BASE_URL uses endpoint_url/bucket/key.
    adapter_no_cdn = S3StorageAdapter(
        endpoint_url="https://acct.r2.cloudflarestorage.com",
        region="auto",
        bucket="aethertech-media",
        access_key_id="ak-secret-id",
        secret_access_key="sk-super-secret",
        public_base_url="",
    )
    url_endpoint = await adapter_no_cdn.upload_bytes(
        key="products/7/def.webp",
        data=b"webp-2",
        content_type="image/webp",
        cache_control="public, max-age=31536000, immutable",
    )
    assert url_endpoint == "https://acct.r2.cloudflarestorage.com/aethertech-media/products/7/def.webp"

    # ClientError / BotoCoreError map to StorageError(502) without leaking credentials.
    fake_client.put_error = ClientError(
        {"Error": {"Code": "InternalError", "Message": "S3 failed"}},
        "PutObject",
    )
    with pytest.raises(StorageError) as put_exc:
        await adapter_with_cdn.upload_bytes(
            key="products/7/fail.webp",
            data=b"x",
            content_type="image/webp",
            cache_control="no-cache",
        )
    assert put_exc.value.status_code == 502
    assert "sk-super-secret" not in put_exc.value.detail
    assert "ak-secret-id" not in put_exc.value.detail

    fake_client.put_error = None
    fake_client.delete_error = BotoCoreError()
    with pytest.raises(StorageError) as del_exc:
        await adapter_with_cdn.delete_object(key="products/7/fail.webp")
    assert del_exc.value.status_code == 502
    _get_cached_s3_adapter.cache_clear()


def test_process_product_image_applies_exif_orientation_and_strips_exif() -> None:
    # Asymmetric 400x200 image: top half bright red, bottom half bright blue.
    # EXIF Orientation=6 rotates 90 degrees clockwise (top -> right, bottom -> left).
    src = Image.new("RGB", (400, 200), (240, 20, 20))
    src.paste(Image.new("RGB", (400, 100), (20, 20, 240)), (0, 100))
    exif = Image.Exif()
    exif[0x0112] = 6  # Orientation = Rotate 90 CW
    exif[0x010E] = "Camera EXIF comment"

    buf = BytesIO()
    src.save(buf, format="JPEG", quality=95, exif=exif.tobytes())

    processed = process_product_image(
        buf.getvalue(),
        content_type="image/jpeg",
        max_bytes=5_242_880,
        target_size=1000,
        webp_quality=82,
    )

    with Image.open(BytesIO(processed)) as decoded:
        assert decoded.format == "WEBP"
        assert decoded.size == (1000, 1000)
        assert len(decoded.getexif()) == 0
        rgb = decoded.convert("RGB")
        left_px = rgb.getpixel((200, 500))
        right_px = rgb.getpixel((800, 500))
        assert isinstance(left_px, tuple)
        assert isinstance(right_px, tuple)
        # Left half came from bottom (blue), right half came from top (red).
        assert left_px[2] > left_px[0] + 100
        assert right_px[0] > right_px[2] + 100


async def test_product_image_upload_orphan_cleanup_on_db_failure(
    image_client: AsyncClient,
    db_session: AsyncSession,
    fake_storage: FakeStorage,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cat = await _make_category_with_schema(db_session, slug="laptops-img-orphan")
    product = await _make_product_with_variants(
        db_session,
        category_id=cat.id,
        slug="zenbook-img-orphan",
    )
    product_id = product.id
    csrf = await _login_actor(
        image_client,
        db_session,
        actor_kind=ROLE_ADMIN,
        email_prefix="img-orphan",
    )

    async def _fail_audit(*_args: Any, **_kwargs: Any) -> None:
        raise RuntimeError("Simulated audit write failure")

    monkeypatch.setattr("services.product_service.audit_repository.create_audit_log", _fail_audit)

    png_bytes = _make_image_bytes(fmt="PNG", size=(600, 400))
    with pytest.raises(RuntimeError, match="Simulated audit write failure"):
        await image_client.post(
            f"/api/v1/admin/products/{product_id}/images",
            headers={CSRF_HEADER_NAME: csrf},
            files={"file": ("orphan.png", png_bytes, "image/png")},
        )

    assert len(fake_storage.upload_calls) == 1
    uploaded_key = str(fake_storage.upload_calls[0]["key"])
    assert uploaded_key in fake_storage.deleted_keys
    assert fake_storage.objects == {}

    persisted_images = list(
        (
            await db_session.scalars(
                select(ProductImage).where(ProductImage.product_id == product_id)
            )
        ).all()
    )
    assert persisted_images == []


async def test_product_image_http_edge_cases_and_unconfigured_prod_503(
    image_client: AsyncClient,
    db_session: AsyncSession,
    fake_storage: FakeStorage,
) -> None:
    cat = await _make_category_with_schema(db_session, slug="laptops-img-edge")
    product = await _make_product_with_variants(
        db_session,
        category_id=cat.id,
        slug="zenbook-img-edge",
    )
    csrf = await _login_actor(
        image_client,
        db_session,
        actor_kind=ROLE_ADMIN,
        email_prefix="img-edge",
    )

    # Non-existent product -> 404 on upload and reorder.
    webp_bytes = _make_image_bytes(fmt="WEBP", size=(900, 600))
    assert (
        await image_client.post(
            "/api/v1/admin/products/999999/images",
            headers={CSRF_HEADER_NAME: csrf},
            files={"file": ("missing.webp", webp_bytes, "image/webp")},
        )
    ).status_code == 404
    assert (
        await image_client.patch(
            "/api/v1/admin/products/999999/images/reorder",
            headers={CSRF_HEADER_NAME: csrf},
            json={"image_ids": [1]},
        )
    ).status_code == 404

    # Valid image/webp upload -> 201 and 1000x1000 WEBP stored.
    webp_up = await image_client.post(
        f"/api/v1/admin/products/{product.id}/images",
        headers={CSRF_HEADER_NAME: csrf},
        files={"file": ("valid.webp", webp_bytes, "image/webp")},
    )
    assert webp_up.status_code == 201
    uploaded_img_id = webp_up.json()["id"]
    with Image.open(BytesIO(fake_storage.objects[webp_up.json()["storage_key"]])) as dec:
        assert dec.format == "WEBP"
        assert dec.size == (1000, 1000)

    # Soft-delete product -> 404 on upload and reorder.
    assert (
        await image_client.delete(
            f"/api/v1/admin/products/{product.id}",
            headers={CSRF_HEADER_NAME: csrf},
        )
    ).status_code == 200
    assert (
        await image_client.post(
            f"/api/v1/admin/products/{product.id}/images",
            headers={CSRF_HEADER_NAME: csrf},
            files={"file": ("deleted.webp", webp_bytes, "image/webp")},
        )
    ).status_code == 404
    assert (
        await image_client.patch(
            f"/api/v1/admin/products/{product.id}/images/reorder",
            headers={CSRF_HEADER_NAME: csrf},
            json={"image_ids": [uploaded_img_id]},
        )
    ).status_code == 404

    # APP_ENV="production" without S3 config returns 503 cleanly (no FakeStorage override).
    prod_settings = Settings(
        APP_ENV="production",
        DATABASE_URL="sqlite+aiosqlite:///:memory:",
        JWT_CUSTOMER_SECRET="test-customer-secret-key-min-32-chars",
        JWT_ADMIN_SECRET="test-admin-secret-key-min-32-chars-ok",
        CSRF_SECRET="test-csrf-secret-key-min-32-chars-only",
        STORAGE_BUCKET="",
        STORAGE_ACCESS_KEY_ID="",
        STORAGE_SECRET_ACCESS_KEY="",
    )
    rate_limiter.reset()
    prod_app = create_app()

    async def _override_db() -> AsyncGenerator[AsyncSession]:
        yield db_session

    prod_app.dependency_overrides[get_db] = _override_db
    prod_app.dependency_overrides[get_settings] = lambda: prod_settings
    async with AsyncClient(
        transport=ASGITransport(app=prod_app),
        base_url="http://testserver",
    ) as prod_client:
        prod_csrf = await _login_actor(
            prod_client,
            db_session,
            actor_kind=ROLE_ADMIN,
            email_prefix="img-prod-503",
        )
        res_503 = await prod_client.post(
            f"/api/v1/admin/products/{product.id}/images",
            headers={CSRF_HEADER_NAME: prod_csrf},
            files={"file": ("prod.webp", webp_bytes, "image/webp")},
        )
        assert res_503.status_code == 503
        assert res_503.json()["code"] == "storage_error"
    prod_app.dependency_overrides.clear()
    rate_limiter.reset()

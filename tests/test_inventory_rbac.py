"""RBAC, ledger, soft lock, SKU sync, CSV export, and concurrency tests for Inventory (T07)."""

from __future__ import annotations

import asyncio
import csv
import io
import os
from datetime import timedelta
from decimal import Decimal

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from core.constants import CSRF_HEADER_NAME, ROLE_ADMIN, ROLE_OPERATOR, ROLE_SUPER_ADMIN
from core.exceptions import ConflictError, PermissionDeniedError, ValidationDomainError
from core.permissions import INVENTORY_CONFIGURE, INVENTORY_COST, INVENTORY_SKU_UPDATE
from models.audit_log import AuditLog
from models.base import utc_now
from models.brand import Brand
from models.category import Category
from models.customer import CustomerProfile
from models.order import Order
from models.permission import Permission
from models.product import Product
from models.product_variant import ProductVariant
from models.role_permission import RolePermission
from models.roles import Role
from models.stock_ledger import StockLedger
from services import inventory_service, product_service
from services.inventory_service import OrderStockItem
from tests.conftest import make_admin, make_customer
from utils.phone import normalize_bd_phone

pytestmark = pytest.mark.anyio


async def _login_actor(
    client: AsyncClient,
    db_session: AsyncSession,
    *,
    actor_kind: str,
    email_prefix: str,
) -> str:
    if actor_kind in (ROLE_SUPER_ADMIN, ROLE_ADMIN, ROLE_OPERATOR):
        email = f"{email_prefix}-{actor_kind}@aethertech.local"
        await make_admin(
            db_session,
            name=f"Test {actor_kind}",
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


async def _seed_catalog_variant(
    db: AsyncSession,
    *,
    slug: str = "rog-laptop",
    sku: str = "ROG-16-512",
    stock: int = 10,
    low_stock_alert: int = 3,
    track_stock: bool = True,
    always_reserve: bool = False,
    is_active: bool = True,
    variant_active: bool = True,
    unit_cost: Decimal | None = Decimal("120000.00"),
    price: Decimal = Decimal("145000.00"),
) -> tuple[Category, Brand, Product, ProductVariant]:
    cat = Category(name=f"Cat-{slug}", slug=f"cat-{slug}", is_active=True, sort_order=0)
    brand = Brand(name=f"Brand-{slug}", slug=f"brand-{slug}", is_active=True, sort_order=0)
    db.add_all([cat, brand])
    await db.flush()

    product = Product(
        name=f"Product {slug}",
        slug=slug,
        category_id=cat.id,
        brand_id=brand.id,
        product_type="single",
        price=price,
        specs={},
        always_reserve=always_reserve,
        is_active=is_active,
    )
    db.add(product)
    await db.flush()

    variant = ProductVariant(
        product_id=product.id,
        sku=sku,
        options={"ram": "16GB"},
        price=price,
        stock=stock,
        track_stock=track_stock,
        low_stock_alert=low_stock_alert,
        unit_cost=unit_cost,
        is_active=variant_active,
    )
    db.add(variant)
    await db.commit()
    await db.refresh(cat)
    await db.refresh(brand)
    await db.refresh(product)
    await db.refresh(variant)
    return cat, brand, product, variant


async def _seed_order(
    db: AsyncSession,
    *,
    order_id: int,
    phone: str = "01700000000",
) -> Order:
    normalized_phone = normalize_bd_phone(phone)
    profile = await db.scalar(
        select(CustomerProfile).where(CustomerProfile.phone == normalized_phone)
    )
    if profile is None:
        profile = CustomerProfile(
            phone=normalized_phone,
            name=f"Order Customer {normalized_phone}",
            opt_in=False,
        )
        db.add(profile)
        await db.flush()

    order = Order(
        id=order_id,
        order_number=f"AT-INV-{order_id:06d}",
        status="Pending",
        customer_profile_id=profile.id,
        user_id=None,
        name=profile.name,
        phone=normalized_phone,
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
    db.add(order)
    await db.commit()
    await db.refresh(order)
    return order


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
async def test_rbac_inventory_reads(
    client: AsyncClient,
    db_session: AsyncSession,
    actor_kind: str,
    expected_status: int,
) -> None:
    await _seed_catalog_variant(db_session, slug=f"read-{actor_kind}", sku=f"READ-{actor_kind}")
    await _login_actor(client, db_session, actor_kind=actor_kind, email_prefix="inv-read")

    for path in (
        "/api/v1/admin/inventory",
        "/api/v1/admin/inventory/alerts",
        "/api/v1/admin/inventory/ledger",
        "/api/v1/admin/inventory/settings",
    ):
        res = await client.get(path)
        assert res.status_code == expected_status, f"{path} returned {res.status_code}"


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
async def test_rbac_stock_in_single_and_bulk(
    client: AsyncClient,
    db_session: AsyncSession,
    actor_kind: str,
    expected_status: int,
) -> None:
    _, _, _, v1 = await _seed_catalog_variant(
        db_session,
        slug=f"sin-{actor_kind}",
        sku=f"SIN-{actor_kind}",
        stock=5,
    )
    _, _, _, v2 = await _seed_catalog_variant(
        db_session,
        slug=f"bin-{actor_kind}",
        sku=f"BIN-{actor_kind}",
        stock=5,
    )
    csrf = await _login_actor(client, db_session, actor_kind=actor_kind, email_prefix="inv-sin")

    res_single = await client.post(
        "/api/v1/admin/inventory/stock-in",
        headers={CSRF_HEADER_NAME: csrf},
        json={"variant_id": v1.id, "quantity": 3, "note": "Restock"},
    )
    assert res_single.status_code == expected_status

    res_bulk = await client.post(
        "/api/v1/admin/inventory/stock-in/bulk",
        headers={CSRF_HEADER_NAME: csrf},
        json={
            "items": [
                {"variant_id": v2.id, "quantity": 4},
                {"variant_id": v1.id, "quantity": 2},
            ],
            "note": "Batch delivery",
        },
    )
    assert res_bulk.status_code == expected_status


@pytest.mark.parametrize(
    ("actor_kind", "expected_status"),
    [
        (ROLE_SUPER_ADMIN, 200),
        (ROLE_ADMIN, 403),
        (ROLE_OPERATOR, 403),
        ("customer", 401),
        ("anonymous", 401),
    ],
)
async def test_rbac_adjust_stock_super_admin_only(
    client: AsyncClient,
    db_session: AsyncSession,
    actor_kind: str,
    expected_status: int,
) -> None:
    _, _, _, variant = await _seed_catalog_variant(
        db_session,
        slug=f"adj-{actor_kind}",
        sku=f"ADJ-{actor_kind}",
        stock=10,
    )
    csrf = await _login_actor(client, db_session, actor_kind=actor_kind, email_prefix="inv-adj")
    res = await client.post(
        "/api/v1/admin/inventory/adjust",
        headers={CSRF_HEADER_NAME: csrf},
        json={
            "variant_id": variant.id,
            "reason": "adjustment",
            "delta": -2,
            "note": "Cycle count correction",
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
async def test_rbac_variant_sku_config_cost(
    client: AsyncClient,
    db_session: AsyncSession,
    actor_kind: str,
    expected_status: int,
) -> None:
    _, _, _, variant = await _seed_catalog_variant(
        db_session,
        slug=f"vmod-{actor_kind}",
        sku=f"VMOD-{actor_kind}",
    )
    csrf = await _login_actor(client, db_session, actor_kind=actor_kind, email_prefix="inv-vmod")

    res_sku = await client.patch(
        f"/api/v1/admin/inventory/variants/{variant.id}/sku",
        headers={CSRF_HEADER_NAME: csrf},
        json={"sku": f"VMOD-NEW-{actor_kind}"},
    )
    assert res_sku.status_code == expected_status

    res_cfg = await client.patch(
        f"/api/v1/admin/inventory/variants/{variant.id}/config",
        headers={CSRF_HEADER_NAME: csrf},
        json={"track_stock": False, "low_stock_alert": 5},
    )
    assert res_cfg.status_code == expected_status

    res_cost = await client.patch(
        f"/api/v1/admin/inventory/variants/{variant.id}/cost",
        headers={CSRF_HEADER_NAME: csrf},
        json={"unit_cost": "99500.00"},
    )
    assert res_cost.status_code == expected_status


@pytest.mark.parametrize(
    ("actor_kind", "expected_status"),
    [
        (ROLE_SUPER_ADMIN, 200),
        (ROLE_ADMIN, 403),
        (ROLE_OPERATOR, 403),
        ("customer", 401),
        ("anonymous", 401),
    ],
)
async def test_rbac_inventory_settings_update_super_admin_only(
    client: AsyncClient,
    db_session: AsyncSession,
    actor_kind: str,
    expected_status: int,
) -> None:
    csrf = await _login_actor(client, db_session, actor_kind=actor_kind, email_prefix="inv-set")
    res = await client.patch(
        "/api/v1/admin/inventory/settings",
        headers={CSRF_HEADER_NAME: csrf},
        json={"soft_lock_reserve_window_minutes": 60, "soft_lock_low_stock_threshold": 4},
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
async def test_rbac_sync_skus_and_export(
    client: AsyncClient,
    db_session: AsyncSession,
    actor_kind: str,
    expected_status: int,
) -> None:
    await _seed_catalog_variant(db_session, slug=f"exp-{actor_kind}", sku=f"EXP-{actor_kind}")
    csrf = await _login_actor(client, db_session, actor_kind=actor_kind, email_prefix="inv-exp")

    res_sync = await client.post(
        "/api/v1/admin/inventory/sync-skus",
        headers={CSRF_HEADER_NAME: csrf},
    )
    assert res_sync.status_code == expected_status

    res_export = await client.get("/api/v1/admin/inventory/export")
    assert res_export.status_code == expected_status


async def test_csrf_required_on_inventory_mutations(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    _, _, _, variant = await _seed_catalog_variant(db_session, slug="csrf-inv", sku="CSRF-INV-1")
    await _login_actor(client, db_session, actor_kind=ROLE_SUPER_ADMIN, email_prefix="inv-csrf")

    res = await client.post(
        "/api/v1/admin/inventory/stock-in",
        json={"variant_id": variant.id, "quantity": 2},
    )
    assert res.status_code == 403
    assert res.json()["code"] == "csrf_invalid"


async def test_operator_unit_cost_redacted_in_inventory_overview_and_alerts(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    _, _, _, variant = await _seed_catalog_variant(
        db_session,
        slug="op-cost",
        sku="OP-COST-1",
        stock=2,
        low_stock_alert=3,
        unit_cost=Decimal("55000.00"),
    )

    await _login_actor(client, db_session, actor_kind=ROLE_OPERATOR, email_prefix="inv-opcost")
    ov_op = await client.get("/api/v1/admin/inventory")
    assert ov_op.status_code == 200
    body_op = ov_op.json()
    assert body_op["kpis"]["total_stock_value"] is None
    assert body_op["items"][0]["unit_cost"] is None

    alerts_op = await client.get("/api/v1/admin/inventory/alerts")
    assert alerts_op.status_code == 200
    assert alerts_op.json()["items"][0]["unit_cost"] is None

    await _login_actor(client, db_session, actor_kind=ROLE_ADMIN, email_prefix="inv-admcost")
    ov_adm = await client.get("/api/v1/admin/inventory")
    assert ov_adm.status_code == 200
    body_adm = ov_adm.json()
    assert body_adm["kpis"]["total_stock_value"] == "110000.00"
    assert body_adm["items"][0]["unit_cost"] == "55000.00"

    persisted_cost = await db_session.scalar(
        select(ProductVariant.unit_cost).where(ProductVariant.id == variant.id)
    )
    assert persisted_cost == Decimal("55000.00")


async def test_t05_alignment_initial_stock_ledger_and_blocked_direct_stock_patch(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    cat = Category(name="Phones", slug="phones-t07", is_active=True, sort_order=0)
    db_session.add(cat)
    await db_session.commit()

    csrf = await _login_actor(client, db_session, actor_kind=ROLE_ADMIN, email_prefix="t05-align")

    # Create variable product: v1 has stock=5 (ledger row), v2 has stock=0 (no ledger row).
    create_res = await client.post(
        "/api/v1/admin/products",
        headers={CSRF_HEADER_NAME: csrf},
        json={
            "name": "Galaxy S25",
            "category_id": cat.id,
            "product_type": "variable",
            "price": "120000.00",
            "variants": [
                {"sku": "S25-256", "price": "120000.00", "stock": 5},
                {"sku": "S25-512", "price": "135000.00", "stock": 0},
            ],
        },
    )
    assert create_res.status_code == 201
    prod_json = create_res.json()
    prod_id = prod_json["id"]
    v1_id = prod_json["variants"][0]["id"]
    v2_id = prod_json["variants"][1]["id"]

    # Add a 3rd variant with stock=4 -> creates initial_stock ledger row.
    add_var_res = await client.post(
        f"/api/v1/admin/products/{prod_id}/variants",
        headers={CSRF_HEADER_NAME: csrf},
        json={"sku": "S25-1TB", "price": "155000.00", "stock": 4},
    )
    assert add_var_res.status_code == 201
    v3_id = add_var_res.json()["id"]

    ledger_rows = list(
        (
            await db_session.scalars(
                select(StockLedger).order_by(StockLedger.variant_id.asc())
            )
        ).all()
    )
    assert [(r.variant_id, r.delta, r.reason, r.stock_after) for r in ledger_rows] == [
        (v1_id, 5, "initial_stock", 5),
        (v3_id, 4, "initial_stock", 4),
    ]
    assert v2_id not in {r.variant_id for r in ledger_rows}

    # Direct stock PATCH via /admin/products/{id}/variants/{vid} is rejected with 422.
    direct_patch = await client.patch(
        f"/api/v1/admin/products/{prod_id}/variants/{v1_id}",
        headers={CSRF_HEADER_NAME: csrf},
        json={"stock": 50},
    )
    assert direct_patch.status_code == 422


async def test_t05_alignment_update_variant_enforces_sku_and_configure_permissions(
    db_session: AsyncSession,
) -> None:
    _, _, product, variant = await _seed_catalog_variant(
        db_session,
        slug="perm-check",
        sku="PERM-CHECK-1",
    )
    admin_user = await make_admin(
        db_session,
        email="restricted-admin@aethertech.local",
        role=ROLE_ADMIN,
    )

    # Temporarily revoke inventory:sku_update from admin role to prove service enforces it.
    role_row = await db_session.scalar(select(Role).where(Role.name == ROLE_ADMIN))
    sku_perm = await db_session.scalar(
        select(Permission).where(Permission.key == INVENTORY_SKU_UPDATE)
    )
    cfg_perm = await db_session.scalar(
        select(Permission).where(Permission.key == INVENTORY_CONFIGURE)
    )
    assert role_row is not None and sku_perm is not None and cfg_perm is not None

    rp_sku = await db_session.scalar(
        select(RolePermission).where(
            RolePermission.role_id == role_row.id,
            RolePermission.permission_id == sku_perm.id,
        )
    )
    assert rp_sku is not None
    await db_session.delete(rp_sku)
    await db_session.commit()

    with pytest.raises(PermissionDeniedError):
        await product_service.update_variant(
            db_session,
            actor=admin_user,
            product_id=product.id,
            variant_id=variant.id,
            fields_set={"sku"},
            sku="PERM-CHECK-CHANGED",
            options=None,
            price=None,
            track_stock=None,
            low_stock_alert=None,
            unit_cost=None,
            is_active=None,
            ip="127.0.0.1",
        )

    # Revoke inventory:configure -> changing track_stock or low_stock_alert fails with 403.
    rp_cfg = await db_session.scalar(
        select(RolePermission).where(
            RolePermission.role_id == role_row.id,
            RolePermission.permission_id == cfg_perm.id,
        )
    )
    assert rp_cfg is not None
    await db_session.delete(rp_cfg)
    await db_session.commit()

    with pytest.raises(PermissionDeniedError):
        await product_service.update_variant(
            db_session,
            actor=admin_user,
            product_id=product.id,
            variant_id=variant.id,
            fields_set={"track_stock"},
            sku=None,
            options=None,
            price=None,
            track_stock=False,
            low_stock_alert=None,
            unit_cost=None,
            is_active=None,
            ip="127.0.0.1",
        )


async def test_stock_in_bulk_adjust_and_track_stock_false_manual_changes(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    cat, _, p_tracked, v_tracked = await _seed_catalog_variant(
        db_session,
        slug="manual-tracked",
        sku="MAN-TRK-1",
        stock=2,
        low_stock_alert=3,
        track_stock=True,
        unit_cost=Decimal("1000.00"),
    )
    _, _, _, v_untracked = await _seed_catalog_variant(
        db_session,
        slug="manual-untracked",
        sku="MAN-UNTRK-1",
        stock=0,
        low_stock_alert=3,
        track_stock=False,
        unit_cost=None,
    )
    cat_id = cat.id
    v_tracked_id = v_tracked.id
    v_untracked_id = v_untracked.id

    csrf = await _login_actor(
        client,
        db_session,
        actor_kind=ROLE_SUPER_ADMIN,
        email_prefix="inv-man",
    )

    # Stock in on untracked variant is allowed and writes ledger + audit.
    sin_untrk = await client.post(
        "/api/v1/admin/inventory/stock-in",
        headers={CSRF_HEADER_NAME: csrf},
        json={
            "variant_id": v_untracked_id,
            "quantity": 6,
            "unit_cost": "450.00",
            "note": "Pre-stocking untracked SKU",
        },
    )
    assert sin_untrk.status_code == 200
    assert sin_untrk.json()["stock"] == 6
    assert sin_untrk.json()["track_stock"] is False
    assert sin_untrk.json()["unit_cost"] == "450.00"

    # Bulk stock in across both variants.
    bulk_res = await client.post(
        "/api/v1/admin/inventory/stock-in/bulk",
        headers={CSRF_HEADER_NAME: csrf},
        json={
            "items": [
                {"variant_id": v_tracked_id, "quantity": 5},
                {"variant_id": v_untracked_id, "quantity": 4},
            ],
            "note": "Bulk restock #1",
        },
    )
    assert bulk_res.status_code == 200
    assert bulk_res.json()["processed_count"] == 2

    # Adjust untracked variant (damage -> negative delta, mandatory note).
    adj_untrk = await client.post(
        "/api/v1/admin/inventory/adjust",
        headers={CSRF_HEADER_NAME: csrf},
        json={
            "variant_id": v_untracked_id,
            "reason": "damage",
            "delta": -3,
            "note": "Water damage in warehouse",
        },
    )
    assert adj_untrk.status_code == 200
    assert adj_untrk.json()["stock"] == 7

    # Blank note or positive damage delta or delta=0 rejected (422).
    for bad_payload in (
        {"variant_id": v_tracked_id, "reason": "adjustment", "delta": -1, "note": "   "},
        {"variant_id": v_tracked_id, "reason": "damage", "delta": 2, "note": "Bad"},
        {"variant_id": v_tracked_id, "reason": "adjustment", "delta": 0, "note": "Zero"},
        {"variant_id": v_tracked_id, "reason": "adjustment", "delta": -100, "note": "Negative"},
    ):
        bad_res = await client.post(
            "/api/v1/admin/inventory/adjust",
            headers={CSRF_HEADER_NAME: csrf},
            json=bad_payload,
        )
        assert bad_res.status_code == 422

    # Adjust below active reservation holds -> 409 ConflictError.
    await _seed_order(db_session, order_id=9001, phone="01711111111")
    await inventory_service.reserve_stock_for_order(
        db_session,
        order_id=9001,
        phone="01711111111",
        items=[OrderStockItem(variant_id=v_tracked_id, qty=5)],
        is_blacklisted=False,
    )
    await db_session.commit()

    # v_tracked has stock=7, active_reserved=5. Delta -3 -> stock=4 < 5 -> 409!
    below_hold = await client.post(
        "/api/v1/admin/inventory/adjust",
        headers={CSRF_HEADER_NAME: csrf},
        json={
            "variant_id": v_tracked_id,
            "reason": "adjustment",
            "delta": -3,
            "note": "Too low",
        },
    )
    assert below_hold.status_code == 409
    assert below_hold.json()["code"] == "below_active_reservations"

    # Delta -2 -> stock=5 == active_reserved=5 -> allowed!
    exact_hold = await client.post(
        "/api/v1/admin/inventory/adjust",
        headers={CSRF_HEADER_NAME: csrf},
        json={
            "variant_id": v_tracked_id,
            "reason": "adjustment",
            "delta": -2,
            "note": "Exact down to holds",
        },
    )
    assert exact_hold.status_code == 200
    assert exact_hold.json()["stock"] == 5
    assert exact_hold.json()["reserved_qty"] == 5
    assert exact_hold.json()["available_stock"] == 0

    # Overview, alerts, and ledger filters reflect everything accurately.
    ov = await client.get(f"/api/v1/admin/inventory?category_id={cat_id}&low_stock=true")
    assert ov.status_code == 200
    assert ov.json()["total"] == 1
    assert ov.json()["items"][0]["variant_id"] == v_tracked_id

    # Deactivate parent product -> excluded from /alerts.
    p_tracked.is_active = False
    await db_session.commit()
    alerts = await client.get("/api/v1/admin/inventory/alerts")
    assert alerts.status_code == 200
    assert alerts.json()["total"] == 0

    ledger = await client.get(f"/api/v1/admin/inventory/ledger?variant_id={v_untracked_id}")
    assert ledger.status_code == 200
    assert ledger.json()["total"] == 3
    reasons = [row["reason"] for row in ledger.json()["items"]]
    assert reasons == ["damage", "bulk_stock_in", "stock_in"]

    audits = list((await db_session.scalars(select(AuditLog))).all())
    assert {a.action for a in audits} >= {
        "inventory.stock_in",
        "inventory.bulk_stock_in",
        "inventory.adjusted",
    }


async def test_soft_stock_lock_threshold_expiry_blacklist_and_phone_product_rules(
    db_session: AsyncSession,
) -> None:
    # Product A: two variants, normal always_reserve=False.
    cat = Category(name="Audio", slug="audio-lock", is_active=True, sort_order=0)
    db_session.add(cat)
    await db_session.flush()

    prod_a = Product(
        name="Sony XM5",
        slug="sony-xm5",
        category_id=cat.id,
        product_type="variable",
        price=Decimal("35000.00"),
        specs={},
        always_reserve=False,
        is_active=True,
    )
    prod_b = Product(
        name="MacBook Pro",
        slug="macbook-pro",
        category_id=cat.id,
        product_type="single",
        price=Decimal("200000.00"),
        specs={},
        always_reserve=True,
        is_active=True,
    )
    db_session.add_all([prod_a, prod_b])
    await db_session.flush()

    va1 = ProductVariant(
        product_id=prod_a.id,
        sku="XM5-BLK",
        price=Decimal("35000.00"),
        stock=10,
        track_stock=True,
        low_stock_alert=3,
    )
    va2 = ProductVariant(
        product_id=prod_a.id,
        sku="XM5-SLV",
        price=Decimal("35000.00"),
        stock=4,
        track_stock=True,
        low_stock_alert=3,
    )
    vb1 = ProductVariant(
        product_id=prod_b.id,
        sku="MBP-M4",
        price=Decimal("200000.00"),
        stock=20,
        track_stock=True,
        low_stock_alert=3,
    )
    db_session.add_all([va1, va2, vb1])
    await db_session.commit()
    va1_id, va2_id, vb1_id = va1.id, va2.id, vb1.id
    for oid, phone in (
        (101, "01712345678"),
        (102, "+880 1712-345678"),
        (103, "01712345678"),
        (104, "01999999999"),
        (105, "01811111111"),
        (106, "01811111111"),
    ):
        await _seed_order(db_session, order_id=oid, phone=phone)

    # 1. Plentiful stock (10 - 2 = 8 > threshold 3) & always_reserve=False -> NO hold created.
    holds_plenty = await inventory_service.reserve_stock_for_order(
        db_session,
        order_id=101,
        phone="01712345678",
        items=[OrderStockItem(variant_id=va1_id, qty=2)],
        is_blacklisted=False,
    )
    await db_session.commit()
    assert holds_plenty == []

    # 2. Multi-variant in same order (va1 qty=7 -> 3 <= 3; va2 qty=1 -> 3 <= 3) -> BOTH held!
    holds_multi = await inventory_service.reserve_stock_for_order(
        db_session,
        order_id=102,
        phone="+880 1712-345678",
        items=[
            OrderStockItem(variant_id=va1_id, qty=7),
            OrderStockItem(variant_id=va2_id, qty=1),
        ],
        is_blacklisted=False,
    )
    await db_session.commit()
    assert len(holds_multi) == 2
    assert {h.variant_id for h in holds_multi} == {va1_id, va2_id}
    assert all(h.phone == "01712345678" for h in holds_multi)

    avail = await inventory_service.get_available_stock_map(
        db_session,
        [va1_id, va2_id, vb1_id],
    )
    assert avail == {va1_id: 3, va2_id: 3, vb1_id: 20}

    # 3. Same phone + same product (even different variant!) on another order -> blocked!
    with pytest.raises(ConflictError) as exc_info:
        await inventory_service.reserve_stock_for_order(
            db_session,
            order_id=103,
            phone="01712345678",
            items=[OrderStockItem(variant_id=va2_id, qty=1)],
            is_blacklisted=False,
        )
    assert exc_info.value.code == "active_reservation_exists"
    await db_session.rollback()

    # 4. Blacklisted phone never creates a hold even on always_reserve=True product.
    holds_bl = await inventory_service.reserve_stock_for_order(
        db_session,
        order_id=104,
        phone="01999999999",
        items=[OrderStockItem(variant_id=vb1_id, qty=1)],
        is_blacklisted=True,
    )
    await db_session.commit()
    assert holds_bl == []

    # 5. always_reserve=True product creates a hold even when stock=20 > threshold 3.
    holds_always = await inventory_service.reserve_stock_for_order(
        db_session,
        order_id=105,
        phone="01811111111",
        items=[OrderStockItem(variant_id=vb1_id, qty=2)],
        is_blacklisted=False,
    )
    await db_session.commit()
    assert len(holds_always) == 1
    assert (await inventory_service.get_available_stock_map(db_session, [vb1_id]))[vb1_id] == 18

    # 6. Expiry without background job: past expires_at stops counting immediately.
    holds_always[0].expires_at = utc_now() - timedelta(minutes=1)
    await db_session.commit()
    assert (await inventory_service.get_available_stock_map(db_session, [vb1_id]))[vb1_id] == 20

    # Same phone can now reserve prod_b again once previous hold expired.
    holds_after_exp = await inventory_service.reserve_stock_for_order(
        db_session,
        order_id=106,
        phone="01811111111",
        items=[OrderStockItem(variant_id=vb1_id, qty=1)],
        is_blacklisted=False,
    )
    await db_session.commit()
    assert len(holds_after_exp) == 1


async def test_confirm_usable_stock_protection_idempotency_and_restoration(
    db_session: AsyncSession,
) -> None:
    _, _, _, v_tracked = await _seed_catalog_variant(
        db_session,
        slug="confirm-flow",
        sku="CONF-1",
        stock=3,
        low_stock_alert=3,
        track_stock=True,
    )
    _, _, _, v_untracked = await _seed_catalog_variant(
        db_session,
        slug="confirm-untracked",
        sku="CONF-UNTRK",
        stock=2,
        track_stock=False,
    )

    v_tracked_id = v_tracked.id
    v_untracked_id = v_untracked.id
    for oid, phone in (
        (201, "01722222222"),
        (202, "01733333333"),
        (203, "01744444444"),
    ):
        await _seed_order(db_session, order_id=oid, phone=phone)

    # Order 201 holds 2 units.
    await inventory_service.reserve_stock_for_order(
        db_session,
        order_id=201,
        phone="01722222222",
        items=[OrderStockItem(variant_id=v_tracked_id, qty=2)],
        is_blacklisted=False,
    )
    await db_session.commit()

    # Order 202 wants 2 units when available is only 1 (3 - 2 = 1) -> cannot reserve!
    with pytest.raises(ConflictError):
        await inventory_service.reserve_stock_for_order(
            db_session,
            order_id=202,
            phone="01733333333",
            items=[OrderStockItem(variant_id=v_tracked_id, qty=2)],
            is_blacklisted=False,
        )
    await db_session.rollback()

    # Suppose Order 202 existed from earlier (when stock was plentiful) and tries to Confirm 2 units
    # while Order 201 holds 2 of the 3 physical units -> usable_stock = 3 - 2 = 1 < 2!
    blocked_confirm = await inventory_service.confirm_deduct_stock_for_order(
        db_session,
        order_id=202,
        items=[OrderStockItem(variant_id=v_tracked_id, qty=2)],
        admin_id=None,
    )
    await db_session.commit()
    assert blocked_confirm.success is False
    assert len(blocked_confirm.short_items) == 1
    assert blocked_confirm.short_items[0].usable_stock == 1
    # Nothing deducted, Order 201's hold is still intact!
    await db_session.refresh(v_tracked)
    assert v_tracked.stock == 3
    assert (await inventory_service.get_available_stock_map(db_session, [v_tracked_id]))[
        v_tracked_id
    ] == 1

    # Order 201 confirms its 2 units (own hold excluded: usable_stock = 3 >= 2).
    ok_confirm = await inventory_service.confirm_deduct_stock_for_order(
        db_session,
        order_id=201,
        items=[
            OrderStockItem(variant_id=v_tracked_id, qty=2),
            OrderStockItem(variant_id=v_untracked_id, qty=5),
        ],
        admin_id=None,
    )
    await db_session.commit()
    assert ok_confirm.success is True
    assert ok_confirm.already_confirmed is False
    assert ok_confirm.deducted_variant_ids == (v_tracked_id,)

    await db_session.refresh(v_tracked)
    await db_session.refresh(v_untracked)
    assert v_tracked.stock == 1
    assert v_untracked.stock == 2  # Untracked untouched!

    # Second confirm on same order_id is idempotent -> no double deduction!
    repeat_confirm = await inventory_service.confirm_deduct_stock_for_order(
        db_session,
        order_id=201,
        items=[OrderStockItem(variant_id=v_tracked_id, qty=2)],
        admin_id=None,
    )
    await db_session.commit()
    assert repeat_confirm.success is True
    assert repeat_confirm.already_confirmed is True
    await db_session.refresh(v_tracked)
    assert v_tracked.stock == 1

    # Never-confirmed order (203) with a hold: restore_stock_for_order only releases hold.
    await inventory_service.reserve_stock_for_order(
        db_session,
        order_id=203,
        phone="01744444444",
        items=[OrderStockItem(variant_id=v_tracked_id, qty=1)],
        is_blacklisted=False,
    )
    await db_session.commit()
    assert (await inventory_service.get_available_stock_map(db_session, [v_tracked_id]))[
        v_tracked_id
    ] == 0

    unconfirmed_restore = await inventory_service.restore_stock_for_order(
        db_session,
        order_id=203,
        reason="order_cancel_restore",
        admin_id=None,
    )
    await db_session.commit()
    assert unconfirmed_restore == []
    await db_session.refresh(v_tracked)
    assert v_tracked.stock == 1
    assert (await inventory_service.get_available_stock_map(db_session, [v_tracked_id]))[
        v_tracked_id
    ] == 1

    # Confirmed order (201): cancel restores 2 units once; subsequent fake restore is a no-op!
    cancel_restore = await inventory_service.restore_stock_for_order(
        db_session,
        order_id=201,
        reason="order_cancel_restore",
        admin_id=None,
    )
    await db_session.commit()
    assert len(cancel_restore) == 1
    assert cancel_restore[0].delta == 2
    assert cancel_restore[0].stock_after == 3

    fake_restore_again = await inventory_service.restore_stock_for_order(
        db_session,
        order_id=201,
        reason="order_fake_restore",
        admin_id=None,
    )
    await db_session.commit()
    assert fake_restore_again == []
    await db_session.refresh(v_tracked)
    assert v_tracked.stock == 3


async def test_return_restock_approval_idempotency_and_partial_unique_indexes(
    db_session: AsyncSession,
) -> None:
    _, _, _, variant = await _seed_catalog_variant(
        db_session,
        slug="ret-restock",
        sku="RET-1",
        stock=5,
        track_stock=True,
    )
    admin = await make_admin(db_session, email="ret-adm@aethertech.local", role=ROLE_ADMIN)
    variant_id = variant.id
    admin_id = admin.id
    await _seed_order(db_session, order_id=301, phone="01700000301")

    res_confirm = await inventory_service.confirm_deduct_stock_for_order(
        db_session,
        order_id=301,
        items=[OrderStockItem(variant_id=variant_id, qty=3)],
        admin_id=admin_id,
    )
    await db_session.commit()
    assert res_confirm.success is True

    # Partial return approval #10 restores 2 of 3 units.
    restock_1 = await inventory_service.approve_return_restock_for_order(
        db_session,
        order_id=301,
        approval_id=10,
        items=[OrderStockItem(variant_id=variant_id, qty=2)],
        admin_id=admin_id,
        note="Sealed box returned",
    )
    await db_session.commit()
    assert len(restock_1) == 1
    assert restock_1[0].stock_after == 4

    # Repeating approval #10 is idempotent -> 0 new rows.
    restock_repeat = await inventory_service.approve_return_restock_for_order(
        db_session,
        order_id=301,
        approval_id=10,
        items=[OrderStockItem(variant_id=variant_id, qty=2)],
        admin_id=admin_id,
    )
    await db_session.commit()
    assert restock_repeat == []

    # Over-restocking via approval #11 (2 + 2 > 3 confirmed) -> ValidationDomainError.
    with pytest.raises(ValidationDomainError):
        await inventory_service.approve_return_restock_for_order(
            db_session,
            order_id=301,
            approval_id=11,
            items=[OrderStockItem(variant_id=variant_id, qty=2)],
            admin_id=admin_id,
        )
    await db_session.rollback()

    # Database partial unique index rejects duplicate order_confirm at SQL level too.
    db_session.add(
        StockLedger(
            variant_id=variant_id,
            delta=-3,
            reason="order_confirm",
            order_id=301,
            admin_id=admin_id,
            stock_after=1,
        )
    )
    with pytest.raises(IntegrityError):
        await db_session.commit()
    await db_session.rollback()


async def test_sync_skus_read_only_and_csv_export_formula_safety(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    cat = Category(name="Peripherals", slug="periph-sync", is_active=True, sort_order=0)
    db_session.add(cat)
    await db_session.flush()

    p_formula = Product(
        name="=HYPERLINK(\"http://evil\")",
        slug="formula-prod",
        category_id=cat.id,
        product_type="single",
        price=Decimal("1500.00"),
        specs={},
        is_active=True,
    )
    p_no_var = Product(
        name="Empty Product",
        slug="empty-prod",
        category_id=cat.id,
        product_type="single",
        price=Decimal("1000.00"),
        specs={},
        is_active=True,
    )
    p_bad_sku = Product(
        name="Bad SKU Prod",
        slug="bad-sku-prod",
        category_id=cat.id,
        product_type="variable",
        price=Decimal("2000.00"),
        specs={},
        is_active=True,
    )
    db_session.add_all([p_formula, p_no_var, p_bad_sku])
    await db_session.flush()

    v_ok = ProductVariant(
        product_id=p_formula.id,
        sku="+CMD|calc",
        options={"color": "@black"},
        price=Decimal("1500.00"),
        stock=4,
        unit_cost=Decimal("900.00"),
    )
    v_blank = ProductVariant(
        product_id=p_bad_sku.id,
        sku="   ",
        price=Decimal("2000.00"),
        stock=1,
    )
    v_space = ProductVariant(
        product_id=p_bad_sku.id,
        sku="BAD SKU 1",
        price=Decimal("2000.00"),
        stock=1,
    )
    v_dup1 = ProductVariant(
        product_id=p_bad_sku.id,
        sku="DUP-SKU-1",
        price=Decimal("2000.00"),
        stock=1,
    )
    v_dup2 = ProductVariant(
        product_id=p_bad_sku.id,
        sku="dup-sku-1",
        price=Decimal("2000.00"),
        stock=1,
    )
    db_session.add_all([v_ok, v_blank, v_space, v_dup1, v_dup2])
    await db_session.commit()

    csrf = await _login_actor(client, db_session, actor_kind=ROLE_ADMIN, email_prefix="inv-sync")
    sync_res = await client.post(
        "/api/v1/admin/inventory/sync-skus",
        headers={CSRF_HEADER_NAME: csrf},
    )
    assert sync_res.status_code == 200
    report = sync_res.json()
    assert report["checked_products"] == 3
    assert report["checked_variants"] == 5
    assert report["is_clean"] is False
    assert report["products_without_variants_count"] == 1
    assert report["missing_sku_count"] == 1
    # "+CMD|calc" and "BAD SKU 1" are malformed; "dup-sku-1" duplicates "DUP-SKU-1".
    assert report["malformed_sku_count"] == 2
    assert report["duplicate_sku_count"] == 1
    dup_issues = [i for i in report["issues"] if i["issue_type"] == "duplicate_sku"]
    assert len(dup_issues) == 1
    assert dup_issues[0]["sku"] == "dup-sku-1"

    # Read-only guarantee: DB SKUs remain untouched and no StockLedger rows were created.
    assert await db_session.scalar(select(StockLedger.id).limit(1)) is None
    await db_session.refresh(v_dup2)
    assert v_dup2.sku == "dup-sku-1"

    # Export CSV: verify headers, formula injection escaping, and unit_cost presence for Admin.
    export_res = await client.get("/api/v1/admin/inventory/export")
    assert export_res.status_code == 200
    assert export_res.headers["content-type"].startswith("text/csv")
    rows = list(csv.reader(io.StringIO(export_res.text)))
    headers = rows[0]
    assert "unit_cost" in headers
    name_idx = headers.index("product_name")
    sku_idx = headers.index("sku")
    cost_idx = headers.index("unit_cost")

    formula_row = next(r for r in rows[1:] if "HYPERLINK" in r[name_idx])
    assert formula_row[name_idx].startswith("'=")
    assert formula_row[sku_idx].startswith("'+")
    assert formula_row[cost_idx] == "900.00"

    # If inventory:cost is absent, stock-in with unit_cost is denied and CSV omits unit_cost.
    role_row = await db_session.scalar(select(Role).where(Role.name == ROLE_ADMIN))
    cost_perm = await db_session.scalar(select(Permission).where(Permission.key == INVENTORY_COST))
    assert role_row is not None and cost_perm is not None
    rp_cost = await db_session.scalar(
        select(RolePermission).where(
            RolePermission.role_id == role_row.id,
            RolePermission.permission_id == cost_perm.id,
        )
    )
    assert rp_cost is not None
    await db_session.delete(rp_cost)
    await db_session.commit()

    denied_cost_sin = await client.post(
        "/api/v1/admin/inventory/stock-in",
        headers={CSRF_HEADER_NAME: csrf},
        json={"variant_id": v_ok.id, "quantity": 1, "unit_cost": "950.00"},
    )
    assert denied_cost_sin.status_code == 403

    export_no_cost = await client.get("/api/v1/admin/inventory/export")
    assert export_no_cost.status_code == 200
    no_cost_headers = next(csv.reader(io.StringIO(export_no_cost.text)))
    assert "unit_cost" not in no_cost_headers


async def test_last_unit_race_sequential_and_real_postgres_concurrency(
    db_session: AsyncSession,
) -> None:
    _, _, _, variant = await _seed_catalog_variant(
        db_session,
        slug="last-unit",
        sku="LAST-1",
        stock=1,
        low_stock_alert=3,
    )

    # First order takes the last unit.
    await _seed_order(db_session, order_id=501, phone="01755555551")
    await _seed_order(db_session, order_id=502, phone="01755555552")
    holds1 = await inventory_service.reserve_stock_for_order(
        db_session,
        order_id=501,
        phone="01755555551",
        items=[OrderStockItem(variant_id=variant.id, qty=1)],
        is_blacklisted=False,
    )
    await db_session.commit()
    assert len(holds1) == 1

    # Second order for the last unit fails.
    with pytest.raises(ConflictError) as exc_info:
        await inventory_service.reserve_stock_for_order(
            db_session,
            order_id=502,
            phone="01755555552",
            items=[OrderStockItem(variant_id=variant.id, qty=1)],
            is_blacklisted=False,
        )
    assert exc_info.value.code == "out_of_stock"
    await db_session.rollback()

    # True parallel asyncio.gather concurrency check across independent sessions on PostgreSQL.
    test_db_url = os.environ.get("TEST_DATABASE_URL", "").strip()
    if not test_db_url.startswith("postgresql"):
        return

    if test_db_url.startswith("postgresql+psycopg2://"):
        test_db_url = test_db_url.replace("postgresql+psycopg2://", "postgresql+asyncpg://", 1)
    elif test_db_url.startswith("postgresql://"):
        test_db_url = test_db_url.replace("postgresql://", "postgresql+asyncpg://", 1)

    _, _, _, pg_var = await _seed_catalog_variant(
        db_session,
        slug="pg-race",
        sku="PG-RACE-1",
        stock=1,
        low_stock_alert=3,
    )

    pg_var_id = pg_var.id
    await _seed_order(db_session, order_id=601, phone="01766666661")
    await _seed_order(db_session, order_id=602, phone="01766666662")

    engine = create_async_engine(test_db_url, pool_pre_ping=True)
    session_factory = async_sessionmaker(
        bind=engine,
        autocommit=False,
        autoflush=False,
        expire_on_commit=False,
        class_=AsyncSession,
    )

    async def _try_reserve(order_id: int, phone: str) -> bool:
        async with session_factory() as sess:
            try:
                await inventory_service.reserve_stock_for_order(
                    sess,
                    order_id=order_id,
                    phone=phone,
                    items=[OrderStockItem(variant_id=pg_var_id, qty=1)],
                    is_blacklisted=False,
                )
                await sess.commit()
                return True
            except ConflictError:
                await sess.rollback()
                return False

    results = await asyncio.gather(
        _try_reserve(601, "01766666661"),
        _try_reserve(602, "01766666662"),
    )
    await engine.dispose()
    assert sorted(results) == [False, True]


async def test_inventory_settings_drive_soft_lock_window_and_threshold(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    _, _, _, variant = await _seed_catalog_variant(
        db_session,
        slug="set-lock",
        sku="SET-LOCK-1",
        stock=10,
        low_stock_alert=3,
    )
    variant_id = variant.id
    csrf = await _login_actor(
        client,
        db_session,
        actor_kind=ROLE_SUPER_ADMIN,
        email_prefix="inv-set-drv",
    )

    get_res = await client.get("/api/v1/admin/inventory/settings")
    assert get_res.status_code == 200
    assert get_res.json() == {
        "soft_lock_reserve_window_minutes": 120,
        "soft_lock_low_stock_threshold": 3,
    }

    patch_res = await client.patch(
        "/api/v1/admin/inventory/settings",
        headers={CSRF_HEADER_NAME: csrf},
        json={"soft_lock_reserve_window_minutes": 30, "soft_lock_low_stock_threshold": 8},
    )
    assert patch_res.status_code == 200
    assert patch_res.json() == {
        "soft_lock_reserve_window_minutes": 30,
        "soft_lock_low_stock_threshold": 8,
    }

    # With threshold=8, ordering 2 from 10 leaves 8 <= 8 -> creates a ~30 min hold!
    await _seed_order(db_session, order_id=701, phone="01777777777")
    before_reserve = utc_now()
    holds = await inventory_service.reserve_stock_for_order(
        db_session,
        order_id=701,
        phone="01777777777",
        items=[OrderStockItem(variant_id=variant_id, qty=2)],
        is_blacklisted=False,
    )
    await db_session.commit()
    assert len(holds) == 1
    delta_secs = (holds[0].expires_at - before_reserve).total_seconds()
    assert 25 * 60 <= delta_secs <= 35 * 60


async def test_variant_sku_config_cost_and_settings_audit_logs(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    _, _, _, variant = await _seed_catalog_variant(
        db_session,
        slug="audit-inv",
        sku="AUD-OLD-1",
        stock=5,
        low_stock_alert=3,
        track_stock=True,
        unit_cost=Decimal("1000.00"),
    )
    variant_id = variant.id
    csrf = await _login_actor(
        client,
        db_session,
        actor_kind=ROLE_SUPER_ADMIN,
        email_prefix="inv-aud",
    )

    res_sku = await client.patch(
        f"/api/v1/admin/inventory/variants/{variant_id}/sku",
        headers={CSRF_HEADER_NAME: csrf},
        json={"sku": "AUD-NEW-1"},
    )
    assert res_sku.status_code == 200

    res_cfg = await client.patch(
        f"/api/v1/admin/inventory/variants/{variant_id}/config",
        headers={CSRF_HEADER_NAME: csrf},
        json={"track_stock": False, "low_stock_alert": 7},
    )
    assert res_cfg.status_code == 200

    res_cost = await client.patch(
        f"/api/v1/admin/inventory/variants/{variant_id}/cost",
        headers={CSRF_HEADER_NAME: csrf},
        json={"unit_cost": "1250.50"},
    )
    assert res_cost.status_code == 200

    res_set = await client.patch(
        "/api/v1/admin/inventory/settings",
        headers={CSRF_HEADER_NAME: csrf},
        json={"soft_lock_reserve_window_minutes": 45, "soft_lock_low_stock_threshold": 5},
    )
    assert res_set.status_code == 200

    audits = list((await db_session.scalars(select(AuditLog).order_by(AuditLog.id.asc()))).all())
    by_action = {entry.action: entry for entry in audits}

    assert "inventory.sku_updated" in by_action
    sku_audit = by_action["inventory.sku_updated"]
    assert sku_audit.entity == f"product_variant:{variant_id}"
    sku_before = sku_audit.before
    sku_after = sku_audit.after
    assert sku_before is not None
    assert sku_after is not None
    assert sku_before["sku"] == "AUD-OLD-1"
    assert sku_after["sku"] == "AUD-NEW-1"

    assert "inventory.config_updated" in by_action
    cfg_audit = by_action["inventory.config_updated"]
    cfg_before = cfg_audit.before
    cfg_after = cfg_audit.after
    assert cfg_before is not None
    assert cfg_after is not None
    assert cfg_before["track_stock"] is True
    assert cfg_after["track_stock"] is False
    assert cfg_after["low_stock_alert"] == 7

    assert "inventory.cost_updated" in by_action
    cost_audit = by_action["inventory.cost_updated"]
    cost_before = cost_audit.before
    cost_after = cost_audit.after
    assert cost_before is not None
    assert cost_after is not None
    assert cost_before["unit_cost"] == "1000.00"
    assert cost_after["unit_cost"] == "1250.50"

    assert "inventory_settings.updated" in by_action
    assert by_action["inventory_settings.updated"].entity == "settings:soft_lock"
    assert by_action["inventory_settings.updated"].before == {
        "soft_lock_reserve_window_minutes": 120,
        "soft_lock_low_stock_threshold": 3,
    }
    assert by_action["inventory_settings.updated"].after == {
        "soft_lock_reserve_window_minutes": 45,
        "soft_lock_low_stock_threshold": 5,
    }


async def test_concurrent_confirm_restore_and_return_restock_idempotency(
    db_session: AsyncSession,
) -> None:
    _, _, _, seq_var = await _seed_catalog_variant(
        db_session,
        slug="seq-idemp",
        sku="SEQ-IDEMP-1",
        stock=6,
        low_stock_alert=3,
    )
    seq_var_id = seq_var.id
    admin = await make_admin(db_session, email="conc-admin@aethertech.local", role=ROLE_ADMIN)
    admin_id = admin.id
    await _seed_order(db_session, order_id=801, phone="01700000801")

    # Sequential double-confirm & cross-reason double-restore verification.
    c1 = await inventory_service.confirm_deduct_stock_for_order(
        db_session,
        order_id=801,
        items=[OrderStockItem(variant_id=seq_var_id, qty=2)],
        admin_id=admin_id,
    )
    c2 = await inventory_service.confirm_deduct_stock_for_order(
        db_session,
        order_id=801,
        items=[OrderStockItem(variant_id=seq_var_id, qty=2)],
        admin_id=admin_id,
    )
    await db_session.commit()
    assert c1.success is True and c1.already_confirmed is False
    assert c2.success is True and c2.already_confirmed is True

    r1 = await inventory_service.restore_stock_for_order(
        db_session,
        order_id=801,
        reason="order_cancel_restore",
        admin_id=admin_id,
    )
    r2 = await inventory_service.restore_stock_for_order(
        db_session,
        order_id=801,
        reason="order_fake_restore",
        admin_id=admin_id,
    )
    await db_session.commit()
    assert len(r1) == 1 and r2 == []

    # Real PostgreSQL parallel asyncio.gather tests across independent sessions.
    test_db_url = os.environ.get("TEST_DATABASE_URL", "").strip()
    if not test_db_url.startswith("postgresql"):
        return

    if test_db_url.startswith("postgresql+psycopg2://"):
        test_db_url = test_db_url.replace("postgresql+psycopg2://", "postgresql+asyncpg://", 1)
    elif test_db_url.startswith("postgresql://"):
        test_db_url = test_db_url.replace("postgresql://", "postgresql+asyncpg://", 1)

    _, _, _, pg_var = await _seed_catalog_variant(
        db_session,
        slug="pg-idemp",
        sku="PG-IDEMP-1",
        stock=10,
        low_stock_alert=3,
    )
    pg_var_id = pg_var.id
    for oid, phone in (
        (901, "01700000901"),
        (902, "01700000902"),
        (903, "01700000903"),
    ):
        await _seed_order(db_session, order_id=oid, phone=phone)

    engine = create_async_engine(test_db_url, pool_pre_ping=True)
    session_factory = async_sessionmaker(
        bind=engine,
        autocommit=False,
        autoflush=False,
        expire_on_commit=False,
        class_=AsyncSession,
    )

    async def _pg_stock() -> int:
        async with session_factory() as sess:
            val = await sess.scalar(
                select(ProductVariant.stock).where(ProductVariant.id == pg_var_id)
            )
            assert val is not None
            return int(val)

    # 1. Parallel double-confirm on the same order (order_id=901, qty=4).
    async def _do_confirm(order_id: int) -> tuple[bool, bool]:
        async with session_factory() as sess:
            res = await inventory_service.confirm_deduct_stock_for_order(
                sess,
                order_id=order_id,
                items=[OrderStockItem(variant_id=pg_var_id, qty=4)],
                admin_id=admin_id,
            )
            await sess.commit()
            return (res.success, res.already_confirmed)

    confirm_results = await asyncio.gather(_do_confirm(901), _do_confirm(901))
    assert sorted(confirm_results) == [(True, False), (True, True)]
    assert await _pg_stock() == 6

    # 2. Parallel Cancel + Fake restore on the same confirmed order (order_id=901).
    async def _do_restore(order_id: int, reason: str) -> int:
        async with session_factory() as sess:
            entries = await inventory_service.restore_stock_for_order(
                sess,
                order_id=order_id,
                reason=reason,
                admin_id=admin_id,
            )
            await sess.commit()
            return len(entries)

    cancel_fake_results = await asyncio.gather(
        _do_restore(901, "order_cancel_restore"),
        _do_restore(901, "order_fake_restore"),
    )
    assert sorted(cancel_fake_results) == [0, 1]
    assert await _pg_stock() == 10

    # 3. Parallel Cancel + Cancel restore on another confirmed order (order_id=902, qty=3).
    await _do_confirm(902)
    assert await _pg_stock() == 6
    cancel_cancel_results = await asyncio.gather(
        _do_restore(902, "order_cancel_restore"),
        _do_restore(902, "order_cancel_restore"),
    )
    assert sorted(cancel_cancel_results) == [0, 1]
    assert await _pg_stock() == 10

    # 4. Parallel return_restock with identical approval_id on confirmed order (order_id=903).
    await _do_confirm(903)
    assert await _pg_stock() == 6

    async def _do_return_restock() -> int:
        async with session_factory() as sess:
            entries = await inventory_service.approve_return_restock_for_order(
                sess,
                order_id=903,
                approval_id=77,
                items=[OrderStockItem(variant_id=pg_var_id, qty=2)],
                admin_id=admin_id,
                note="Parallel approval check",
            )
            await sess.commit()
            return len(entries)

    restock_results = await asyncio.gather(_do_return_restock(), _do_return_restock())
    assert sorted(restock_results) == [0, 1]
    assert await _pg_stock() == 8

    await engine.dispose()

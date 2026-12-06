"""Async tests for T04 AttributeDef CRUD, validation, category schema reads, and RBAC."""

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from core.constants import (
    CSRF_HEADER_NAME,
    ROLE_ADMIN,
    ROLE_OPERATOR,
    ROLE_SUPER_ADMIN,
)
from models.attribute import AttributeDef
from models.audit_log import AuditLog
from models.category import Category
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


async def _make_category(
    db: AsyncSession,
    *,
    name: str = "Laptops",
    slug: str = "laptops",
    is_active: bool = True,
) -> Category:
    category = Category(name=name, slug=slug, is_active=is_active, sort_order=0)
    db.add(category)
    await db.commit()
    await db.refresh(category)
    return category


async def _make_attribute(
    db: AsyncSession,
    *,
    category_id: int,
    key: str = "ram_size",
    label: str = "RAM Size",
    attr_type: str = "select",
    unit: str | None = "GB",
    options: list[str] | None = None,
    is_filterable: bool = True,
    sort_order: int = 0,
) -> AttributeDef:
    resolved_options = (
        options if options is not None else (["8", "16"] if attr_type == "select" else None)
    )
    attr = AttributeDef(
        category_id=category_id,
        key=key,
        label=label,
        type=attr_type,
        unit=unit,
        options=resolved_options,
        is_filterable=is_filterable,
        sort_order=sort_order,
    )
    db.add(attr)
    await db.commit()
    await db.refresh(attr)
    return attr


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
async def test_rbac_list_attributes(
    client: AsyncClient,
    db_session: AsyncSession,
    actor_kind: str,
    expected_status: int,
) -> None:
    await _login_actor(client, db_session, actor_kind=actor_kind, email_prefix="attr-list")
    res = await client.get("/api/v1/admin/attributes")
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
async def test_rbac_get_attribute(
    client: AsyncClient,
    db_session: AsyncSession,
    actor_kind: str,
    expected_status: int,
) -> None:
    cat = await _make_category(db_session, slug=f"laptops-get-{actor_kind}")
    attr = await _make_attribute(db_session, category_id=cat.id, key="ram_size")
    await _login_actor(client, db_session, actor_kind=actor_kind, email_prefix="attr-get")
    res = await client.get(f"/api/v1/admin/attributes/{attr.id}")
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
async def test_rbac_create_attribute(
    client: AsyncClient,
    db_session: AsyncSession,
    actor_kind: str,
    expected_status: int,
) -> None:
    cat = await _make_category(db_session, slug=f"laptops-create-{actor_kind}")
    csrf = await _login_actor(client, db_session, actor_kind=actor_kind, email_prefix="attr-create")
    res = await client.post(
        "/api/v1/admin/attributes",
        headers={CSRF_HEADER_NAME: csrf},
        json={
            "category_id": cat.id,
            "key": "cpu_model",
            "label": "CPU Model",
            "type": "text",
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
async def test_rbac_update_attribute(
    client: AsyncClient,
    db_session: AsyncSession,
    actor_kind: str,
    expected_status: int,
) -> None:
    cat = await _make_category(db_session, slug=f"laptops-upd-{actor_kind}")
    attr = await _make_attribute(
        db_session,
        category_id=cat.id,
        key="screen_size",
        attr_type="number",
    )
    csrf = await _login_actor(client, db_session, actor_kind=actor_kind, email_prefix="attr-upd")
    res = await client.patch(
        f"/api/v1/admin/attributes/{attr.id}",
        headers={CSRF_HEADER_NAME: csrf},
        json={"label": "Display Size"},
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
async def test_rbac_delete_attribute(
    client: AsyncClient,
    db_session: AsyncSession,
    actor_kind: str,
    expected_status: int,
) -> None:
    cat = await _make_category(db_session, slug=f"laptops-del-{actor_kind}")
    attr = await _make_attribute(db_session, category_id=cat.id, key="backlit", attr_type="boolean")
    csrf = await _login_actor(client, db_session, actor_kind=actor_kind, email_prefix="attr-del")
    res = await client.delete(
        f"/api/v1/admin/attributes/{attr.id}",
        headers={CSRF_HEADER_NAME: csrf},
    )
    assert res.status_code == expected_status


async def test_attribute_crud_validation_category_schema_and_audit(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    laptops = await _make_category(db_session, name="Laptops", slug="laptops", is_active=True)
    monitors = await _make_category(db_session, name="Monitors", slug="monitors", is_active=True)
    hidden = await _make_category(db_session, name="Hidden", slug="hidden", is_active=False)

    csrf = await _login_actor(client, db_session, actor_kind=ROLE_ADMIN, email_prefix="attr-crud")

    # Missing CSRF on POST returns 403.
    no_csrf = await client.post(
        "/api/v1/admin/attributes",
        json={"category_id": laptops.id, "label": "Weight", "type": "number"},
    )
    assert no_csrf.status_code == 403

    # Missing category returns 404.
    missing_cat = await client.post(
        "/api/v1/admin/attributes",
        headers={CSRF_HEADER_NAME: csrf},
        json={"category_id": 99999, "label": "Weight", "type": "number"},
    )
    assert missing_cat.status_code == 404

    # Validation errors on type/options (422).
    assert (
        await client.post(
            "/api/v1/admin/attributes",
            headers={CSRF_HEADER_NAME: csrf},
            json={"category_id": laptops.id, "label": "Bad Type", "type": "enum"},
        )
    ).status_code == 422

    assert (
        await client.post(
            "/api/v1/admin/attributes",
            headers={CSRF_HEADER_NAME: csrf},
            json={"category_id": laptops.id, "label": "GPU", "type": "select"},
        )
    ).status_code == 422

    assert (
        await client.post(
            "/api/v1/admin/attributes",
            headers={CSRF_HEADER_NAME: csrf},
            json={"category_id": laptops.id, "label": "GPU", "type": "select", "options": []},
        )
    ).status_code == 422

    assert (
        await client.post(
            "/api/v1/admin/attributes",
            headers={CSRF_HEADER_NAME: csrf},
            json={
                "category_id": laptops.id,
                "label": "GPU",
                "type": "select",
                "options": ["RTX 4060", "RTX 4060"],
            },
        )
    ).status_code == 422

    assert (
        await client.post(
            "/api/v1/admin/attributes",
            headers={CSRF_HEADER_NAME: csrf},
            json={
                "category_id": laptops.id,
                "label": "Weight",
                "type": "number",
                "options": ["1kg", "2kg"],
            },
        )
    ).status_code == 422

    # Create select attribute with auto-normalized snake_case key.
    ram_res = await client.post(
        "/api/v1/admin/attributes",
        headers={CSRF_HEADER_NAME: csrf},
        json={
            "category_id": laptops.id,
            "label": "RAM Size (GB)",
            "type": "select",
            "unit": "GB",
            "options": ["8", "16", "32"],
            "is_filterable": True,
            "sort_order": 1,
        },
    )
    assert ram_res.status_code == 201
    ram_data = ram_res.json()
    assert ram_data["key"] == "ram_size_gb"
    assert ram_data["options"] == ["8", "16", "32"]
    ram_id = ram_data["id"]

    # Duplicate (category_id, key) returns 409.
    dup_key = await client.post(
        "/api/v1/admin/attributes",
        headers={CSRF_HEADER_NAME: csrf},
        json={
            "category_id": laptops.id,
            "key": "RAM-Size GB",
            "label": "Memory",
            "type": "number",
        },
    )
    assert dup_key.status_code == 409

    # Same key in a different category is allowed.
    other_cat_same_key = await client.post(
        "/api/v1/admin/attributes",
        headers={CSRF_HEADER_NAME: csrf},
        json={
            "category_id": monitors.id,
            "key": "ram_size_gb",
            "label": "Internal Buffer",
            "type": "number",
            "is_filterable": False,
        },
    )
    assert other_cat_same_key.status_code == 201

    # Non-filterable boolean attribute in laptops + attribute in inactive category.
    touch_res = await client.post(
        "/api/v1/admin/attributes",
        headers={CSRF_HEADER_NAME: csrf},
        json={
            "category_id": laptops.id,
            "key": "Touch-Screen",
            "label": "Touchscreen",
            "type": "boolean",
            "is_filterable": False,
            "sort_order": 2,
        },
    )
    assert touch_res.status_code == 201
    assert touch_res.json()["key"] == "touch_screen"
    touch_id = touch_res.json()["id"]

    hidden_attr_res = await client.post(
        "/api/v1/admin/attributes",
        headers={CSRF_HEADER_NAME: csrf},
        json={
            "category_id": hidden.id,
            "key": "secret_spec",
            "label": "Secret Spec",
            "type": "text",
            "is_filterable": True,
        },
    )
    assert hidden_attr_res.status_code == 201

    # Admin list filtering by category_id, is_filterable, and search.
    admin_list = await client.get(
        f"/api/v1/admin/attributes?category_id={laptops.id}&is_filterable=true&search=ram"
    )
    assert admin_list.status_code == 200
    assert admin_list.json()["total"] == 1
    assert admin_list.json()["items"][0]["id"] == ram_id

    # Public /api/v1/attributes filters by category_slug and hides inactive categories.
    pub_all = await client.get("/api/v1/attributes")
    assert pub_all.status_code == 200
    assert pub_all.json()["total"] == 3  # 2 in laptops, 1 in monitors; hidden excluded.

    pub_laptops_filterable = await client.get(
        "/api/v1/attributes?category_slug=laptops&is_filterable=true"
    )
    assert pub_laptops_filterable.status_code == 200
    assert pub_laptops_filterable.json()["total"] == 1
    assert pub_laptops_filterable.json()["items"][0]["key"] == "ram_size_gb"

    pub_hidden = await client.get(f"/api/v1/attributes?category_id={hidden.id}")
    assert pub_hidden.status_code == 200
    assert pub_hidden.json()["total"] == 0

    # Public /api/v1/categories/{slug}/attributes reads schema cleanly by category.
    schema_res = await client.get("/api/v1/categories/laptops/attributes")
    assert schema_res.status_code == 200
    schema_items = schema_res.json()
    assert [item["key"] for item in schema_items] == ["ram_size_gb", "touch_screen"]

    schema_filterable = await client.get("/api/v1/categories/laptops/attributes?is_filterable=true")
    assert schema_filterable.status_code == 200
    assert [item["key"] for item in schema_filterable.json()] == ["ram_size_gb"]

    # Inactive or nonexistent category returns 404 on /categories/{slug}/attributes.
    assert (await client.get("/api/v1/categories/hidden/attributes")).status_code == 404
    assert (await client.get("/api/v1/categories/unknown/attributes")).status_code == 404

    # PATCH: switching text/boolean -> select without options fails (422).
    assert (
        await client.patch(
            f"/api/v1/admin/attributes/{touch_id}",
            headers={CSRF_HEADER_NAME: csrf},
            json={"type": "select"},
        )
    ).status_code == 422

    # PATCH: switching select -> text clears options to None.
    switch_to_text = await client.patch(
        f"/api/v1/admin/attributes/{ram_id}",
        headers={CSRF_HEADER_NAME: csrf},
        json={"type": "text", "unit": None},
    )
    assert switch_to_text.status_code == 200
    assert switch_to_text.json()["type"] == "text"
    assert switch_to_text.json()["options"] is None
    assert switch_to_text.json()["unit"] is None

    # PATCH: switching back to select with options succeeds.
    switch_to_select = await client.patch(
        f"/api/v1/admin/attributes/{ram_id}",
        headers={CSRF_HEADER_NAME: csrf},
        json={"type": "select", "options": ["16", "32", "64"], "unit": "GB"},
    )
    assert switch_to_select.status_code == 200
    assert switch_to_select.json()["options"] == ["16", "32", "64"]

    # Delete attribute and verify audit log sequence.
    del_res = await client.delete(
        f"/api/v1/admin/attributes/{ram_id}",
        headers={CSRF_HEADER_NAME: csrf},
    )
    assert del_res.status_code == 200
    assert (await client.get(f"/api/v1/admin/attributes/{ram_id}")).status_code == 404

    audit_actions = list(
        (
            await db_session.scalars(
                select(AuditLog.action)
                .where(AuditLog.entity == f"attribute_def:{ram_id}")
                .order_by(AuditLog.id.asc())
            )
        ).all()
    )
    assert audit_actions == [
        "attribute_def.created",
        "attribute_def.updated",
        "attribute_def.updated",
        "attribute_def.deleted",
    ]

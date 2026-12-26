"""M1 Hardening & Acceptance test suite: dynamic RBAC, security pass, and E2E smoke."""

from __future__ import annotations

import re
from collections.abc import Iterator, Sequence
from decimal import Decimal

import pytest
from fastapi.dependencies.models import Dependant
from fastapi.routing import APIRoute
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from core.constants import (
    ADMIN_AUTH_COOKIE,
    ADMIN_CSRF_COOKIE,
    CONTACT_RATE_LIMIT_MAX_ATTEMPTS,
    CUSTOMER_AUTH_COOKIE,
    CUSTOMER_CSRF_COOKIE,
    LOGIN_RATE_LIMIT_MAX_ATTEMPTS,
    REGISTER_RATE_LIMIT_MAX_ATTEMPTS,
    ROLE_ADMIN,
    ROLE_SUPER_ADMIN,
)
from main import SECURITY_HEADERS, create_app
from models.category import Category
from models.product import Product
from models.product_variant import ProductVariant
from tests.conftest import make_admin, make_customer

pytestmark = pytest.mark.anyio

# Admin routes intentionally exempt from require_permission(...):
# - csrf & login are public auth bootstrap endpoints
# - logout, logout-all, and me require an authenticated admin session only
AUTH_ONLY_ADMIN_ROUTES: dict[tuple[str, str], str] = {
    ("GET", "/api/v1/admin/auth/csrf"): "public CSRF bootstrap",
    ("POST", "/api/v1/admin/auth/login"): "public admin login",
    ("POST", "/api/v1/admin/auth/logout"): "authenticated admin self-logout",
    ("POST", "/api/v1/admin/auth/logout-all"): "authenticated admin self-logout-all",
    ("GET", "/api/v1/admin/auth/me"): "authenticated admin self-profile",
}

PUBLIC_ADMIN_ROUTES: frozenset[tuple[str, str]] = frozenset(
    {
        ("GET", "/api/v1/admin/auth/csrf"),
        ("POST", "/api/v1/admin/auth/login"),
    }
)

MUTATING_METHODS: frozenset[str] = frozenset({"POST", "PUT", "PATCH", "DELETE"})


def _iter_api_routes(
    routes: Sequence[object],
    prefix: str = "",
) -> Iterator[tuple[str, APIRoute]]:
    """Recursively yield (full_path, APIRoute), supporting FastAPI _IncludedRouter wrappers."""
    for route in routes:
        if isinstance(route, APIRoute):
            yield prefix + route.path, route
        elif hasattr(route, "original_router") and hasattr(route, "include_context"):
            sub_prefix = prefix + (route.include_context.prefix or "")
            yield from _iter_api_routes(route.original_router.routes, sub_prefix)


def _collect_dependency_names(dependant: Dependant) -> list[str]:
    names: list[str] = []
    if dependant.call is not None:
        names.append(getattr(dependant.call, "__qualname__", str(dependant.call)))
    for sub in dependant.dependencies:
        names.extend(_collect_dependency_names(sub))
    return names


def _materialize_path(path_template: str) -> str:
    """Replace path parameters like {order_id} or {slug} with safe dummy values."""

    def _replace(match: re.Match[str]) -> str:
        param = match.group(1)
        if "slug" in param:
            return "sample-slug"
        return "1"

    return re.sub(r"\{([^}]+)\}", _replace, path_template)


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


async def _login_admin(
    client: AsyncClient,
    *,
    email: str = "superadmin@aethertech.local",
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


async def _make_product(
    db: AsyncSession,
    *,
    slug: str,
    stock: int,
    price: str = "1000.00",
    offer_price: str | None = "900.00",
) -> Product:
    category = Category(name=f"{slug} Category", slug=f"{slug}-cat", is_active=True)
    db.add(category)
    await db.flush()
    product = Product(
        name=f"{slug} Product",
        slug=slug,
        category_id=category.id,
        product_type="single",
        price=Decimal(price),
        offer_price=Decimal(offer_price) if offer_price is not None else None,
        specs={"color": "Black"},
        delivery_charge=Decimal("60.00"),
        always_charge_delivery=False,
        free_delivery=False,
        is_active=True,
        variants=[
            ProductVariant(
                sku=f"SKU-{slug.upper()}",
                options={"color": "Black"},
                price=Decimal(price),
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


# ---------------------------------------------------------------------------
# 1. Dynamic Route-Discovery RBAC & Token Separation
# ---------------------------------------------------------------------------


async def test_all_admin_routes_declare_permission_and_csrf_dependencies() -> None:
    """Every non-auth /api/v1/admin/* route must enforce require_permission and CSRF."""
    app = create_app()
    admin_routes = [
        (path, route)
        for path, route in _iter_api_routes(app.routes)
        if path.startswith("/api/v1/admin")
    ]
    assert len(admin_routes) >= 80, f"Expected >=80 admin routes, discovered {len(admin_routes)}"

    missing_auth: list[str] = []
    missing_permission: list[str] = []
    missing_csrf: list[str] = []

    for path, route in admin_routes:
        deps = _collect_dependency_names(route.dependant)
        has_admin = any("get_current_admin" in name for name in deps)
        has_perm = any(
            "require_permission" in name or "require_any_permission" in name for name in deps
        )
        has_csrf = any("require_admin_csrf" in name for name in deps)

        for method in sorted(route.methods or ()):
            if method in {"HEAD", "OPTIONS"}:
                continue
            key = (method, path)
            if key in PUBLIC_ADMIN_ROUTES:
                continue
            if not has_admin:
                missing_auth.append(f"{method} {path}")
            if key not in AUTH_ONLY_ADMIN_ROUTES and not has_perm:
                missing_permission.append(f"{method} {path}")
            if method in MUTATING_METHODS and not has_csrf:
                missing_csrf.append(f"{method} {path}")

    assert not missing_auth, f"Admin routes missing get_current_admin: {missing_auth}"
    assert not missing_permission, f"Admin routes missing require_permission: {missing_permission}"
    assert not missing_csrf, f"Mutating admin routes missing require_admin_csrf: {missing_csrf}"


async def test_all_protected_admin_routes_reject_anonymous_and_customer_tokens(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    """Protected /api/v1/admin/* routes reject anonymous (401) and customer tokens (401/403)."""
    await make_customer(db_session, phone="01711111111", password="StrongPass123!")
    customer_csrf, customer_cookies = await _login_customer(client)
    client.cookies.clear()

    app = create_app()
    admin_routes = [
        (path, route)
        for path, route in _iter_api_routes(app.routes)
        if path.startswith("/api/v1/admin")
    ]
    assert len(admin_routes) >= 80

    # Obtain a public admin CSRF token (still unauthenticated — no admin auth cookie)
    # so mutating routes bypass CSRF and prove get_current_admin itself returns 401.
    csrf_resp = await client.get("/api/v1/admin/auth/csrf")
    assert csrf_resp.status_code == 200
    anon_admin_csrf = csrf_resp.json()["csrf_token"]
    anon_admin_csrf_cookie = {ADMIN_CSRF_COOKIE: csrf_resp.cookies[ADMIN_CSRF_COOKIE]}
    client.cookies.clear()

    for path, route in admin_routes:
        url = _materialize_path(path)
        for method in sorted(route.methods or ()):
            if method in {"HEAD", "OPTIONS"} or (method, path) in PUBLIC_ADMIN_ROUTES:
                continue

            client.cookies.clear()
            if method in MUTATING_METHODS:
                client.cookies.update(anon_admin_csrf_cookie)
                anon_resp = await client.request(
                    method,
                    url,
                    headers={"X-CSRF-Token": anon_admin_csrf},
                )
            else:
                anon_resp = await client.request(method, url)
            assert anon_resp.status_code == 401, (
                f"Anonymous {method} {url} returned {anon_resp.status_code}, expected 401"
            )

            client.cookies.clear()
            client.cookies.update(customer_cookies)
            cust_resp = await client.request(
                method,
                url,
                headers={"X-CSRF-Token": customer_csrf},
            )
            assert cust_resp.status_code in {401, 403}, (
                f"Customer token on {method} {url} returned {cust_resp.status_code}, "
                "expected 401 or 403"
            )
    client.cookies.clear()


async def test_customer_endpoints_reject_admin_token(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    """Reverse token separation: valid admin token must be rejected on customer-only routes."""
    await make_admin(
        db_session,
        email="superadmin@aethertech.local",
        password="AdminPass123!",
        role=ROLE_SUPER_ADMIN,
    )
    admin_csrf, admin_cookies = await _login_admin(client)
    client.cookies.clear()
    client.cookies.update(admin_cookies)

    for method, url in (
        ("GET", "/api/v1/auth/me"),
        ("GET", "/api/v1/me/addresses"),
        ("GET", "/api/v1/me/orders"),
    ):
        resp = await client.request(
            method,
            url,
            headers={"X-CSRF-Token": admin_csrf},
        )
        assert resp.status_code in {401, 403}, (
            f"Admin token on {method} {url} returned {resp.status_code}, expected 401 or 403"
        )
    client.cookies.clear()


# ---------------------------------------------------------------------------
# 2. Security Pass Tests
# ---------------------------------------------------------------------------


async def test_security_headers_present_on_health_and_api_responses(
    client: AsyncClient,
) -> None:
    """Security response headers must be set on /health and /api/v1/* responses."""
    for url in ("/health", "/api/v1/categories", "/api/v1/settings/public"):
        response = await client.get(url)
        assert response.status_code == 200
        for header_name, expected_value in SECURITY_HEADERS:
            assert response.headers.get(header_name) == expected_value, (
                f"Missing or mismatched {header_name} on {url}"
            )


async def test_login_cookie_flags_for_customer_and_admin(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    """Auth cookies must be HttpOnly and SameSite=lax for both customer and admin login."""
    await make_customer(db_session, phone="01712223333", password="StrongPass123!")
    await make_admin(
        db_session,
        email="admin@aethertech.local",
        password="AdminPass123!",
        role=ROLE_ADMIN,
    )

    cust_resp = await client.post(
        "/api/v1/auth/login",
        json={"identifier": "01712223333", "password": "StrongPass123!"},
    )
    assert cust_resp.status_code == 200
    cust_set_cookies = cust_resp.headers.get_list("set-cookie")
    cust_auth_header = next(c for c in cust_set_cookies if c.startswith(f"{CUSTOMER_AUTH_COOKIE}="))
    assert "httponly" in cust_auth_header.lower()
    assert "samesite=lax" in cust_auth_header.lower()

    admin_resp = await client.post(
        "/api/v1/admin/auth/login",
        json={"email": "admin@aethertech.local", "password": "AdminPass123!"},
    )
    assert admin_resp.status_code == 200
    admin_set_cookies = admin_resp.headers.get_list("set-cookie")
    admin_auth_header = next(c for c in admin_set_cookies if c.startswith(f"{ADMIN_AUTH_COOKIE}="))
    assert "httponly" in admin_auth_header.lower()
    assert "samesite=lax" in admin_auth_header.lower()


async def test_csrf_enforced_on_authenticated_mutations(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    """Authenticated POST/PATCH/DELETE without or with mismatched X-CSRF-Token returns 403."""
    await make_customer(db_session, phone="01713334444", password="StrongPass123!")
    await make_admin(
        db_session,
        email="superadmin@aethertech.local",
        password="AdminPass123!",
        role=ROLE_SUPER_ADMIN,
    )

    # Customer mutation without CSRF and with mismatched CSRF
    _cust_csrf, cust_cookies = await _login_customer(client, phone="01713334444")
    client.cookies.clear()
    client.cookies.update(cust_cookies)
    missing_cust = await client.patch(
        "/api/v1/auth/me",
        json={"name": "Updated"},
    )
    assert missing_cust.status_code == 403
    mismatch_cust = await client.patch(
        "/api/v1/auth/me",
        headers={"X-CSRF-Token": "wrong.token"},
        json={"name": "Updated"},
    )
    assert mismatch_cust.status_code == 403

    # Admin POST, PATCH, DELETE without CSRF and with mismatched CSRF
    client.cookies.clear()
    _admin_csrf, admin_cookies = await _login_admin(client)
    client.cookies.clear()
    client.cookies.update(admin_cookies)
    for method, url, payload in (
        ("POST", "/api/v1/admin/categories", {"name": "No CSRF", "slug": "no-csrf"}),
        ("PATCH", "/api/v1/admin/categories/1", {"name": "No CSRF"}),
        ("DELETE", "/api/v1/admin/categories/1", None),
    ):
        resp_missing = await client.request(method, url, json=payload)
        assert resp_missing.status_code == 403
        resp_mismatch = await client.request(
            method,
            url,
            headers={"X-CSRF-Token": "tampered.signature"},
            json=payload,
        )
        assert resp_mismatch.status_code == 403
    client.cookies.clear()


async def test_cors_allows_configured_origin_and_blocks_unknown_origin(
    client: AsyncClient,
) -> None:
    """Configured origin gets ACAO + credentials; disallowed origin gets no ACAO header."""
    allowed = await client.get(
        "/health",
        headers={"Origin": "http://localhost:3000"},
    )
    assert allowed.status_code == 200
    assert allowed.headers.get("access-control-allow-origin") == "http://localhost:3000"
    assert allowed.headers.get("access-control-allow-credentials") == "true"

    disallowed = await client.get(
        "/health",
        headers={"Origin": "https://evil.example.com"},
    )
    assert disallowed.status_code == 200
    assert "access-control-allow-origin" not in disallowed.headers


async def test_rate_limiting_on_login_checkout_and_contact(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    """Rate limiter enforces 429 on customer login, checkout, and contact form."""
    # 1. Customer login rate limit
    for _ in range(LOGIN_RATE_LIMIT_MAX_ATTEMPTS):
        resp = await client.post(
            "/api/v1/auth/login",
            json={"identifier": "01719998888", "password": "WrongPassword!"},
        )
        assert resp.status_code == 401
    blocked_login = await client.post(
        "/api/v1/auth/login",
        json={"identifier": "01719998888", "password": "WrongPassword!"},
    )
    assert blocked_login.status_code == 429

    # 2. Contact form rate limit
    for idx in range(CONTACT_RATE_LIMIT_MAX_ATTEMPTS):
        resp = await client.post(
            "/api/v1/contact-messages",
            json={
                "name": f"Visitor {idx}",
                "phone": "01715556666",
                "message": "Hello, I have a question about a product.",
            },
        )
        assert resp.status_code == 201
    blocked_contact = await client.post(
        "/api/v1/contact-messages",
        json={
            "name": "Visitor Over Limit",
            "phone": "01715556666",
            "message": "This should be rate limited.",
        },
    )
    assert blocked_contact.status_code == 429

    # 3. Checkout rate limit
    product = await _make_product(db_session, slug="rl-checkout", stock=20)
    await db_session.commit()
    variant_id = product.variants[0].id
    for idx in range(REGISTER_RATE_LIMIT_MAX_ATTEMPTS):
        resp = await client.post(
            "/api/v1/orders",
            headers={"Idempotency-Key": f"rl-checkout-key-{idx}"},
            json={
                "name": f"Guest {idx}",
                "phone": f"0171000000{idx}",
                "district": "Dhaka",
                "thana": "Dhanmondi",
                "address": "House 10, Road 5",
                "delivery_zone": "dhaka",
                "items": [{"variant_id": variant_id, "quantity": 1}],
                "offers_opt_in": False,
                "duplicate_override": False,
            },
        )
        assert resp.status_code == 201
    blocked_checkout = await client.post(
        "/api/v1/orders",
        headers={"Idempotency-Key": "rl-checkout-key-over"},
        json={
            "name": "Guest Over",
            "phone": "01710000099",
            "district": "Dhaka",
            "thana": "Dhanmondi",
            "address": "House 10, Road 5",
            "delivery_zone": "dhaka",
            "items": [{"variant_id": variant_id, "quantity": 1}],
            "offers_opt_in": False,
            "duplicate_override": False,
        },
    )
    assert blocked_checkout.status_code == 429


# ---------------------------------------------------------------------------
# 3. M1 Done-When End-to-End API Smoke Test
# ---------------------------------------------------------------------------


async def test_m1_end_to_end_guest_checkout_locks_duplicates_and_admin_lifecycle(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    """Full M1 smoke: single/multi checkout, idempotency, duplicate guard, soft lock, lifecycle."""
    await make_admin(
        db_session,
        email="superadmin@aethertech.local",
        password="AdminPass123!",
        role=ROLE_SUPER_ADMIN,
    )
    # Product A has stock=1 to exercise soft-lock on last unit.
    prod_a = await _make_product(db_session, slug="e2e-last-unit", stock=1, price="1000.00")
    # Product B has stock=3 for multi-item cart checkout.
    prod_b = await _make_product(
        db_session,
        slug="e2e-multi-item",
        stock=3,
        price="500.00",
        offer_price="450.00",
    )
    await db_session.commit()

    var_a_id = prod_a.variants[0].id
    var_b_id = prod_b.variants[0].id

    # 1. Guest places single-item COD order from product page (holds last unit of Product A)
    single_payload = {
        "name": "Guest One",
        "phone": "01718881111",
        "district": "Dhaka",
        "thana": "Mirpur",
        "address": "House 1, Road 2",
        "delivery_zone": "dhaka",
        "items": [{"variant_id": var_a_id, "quantity": 1}],
        "offers_opt_in": False,
        "duplicate_override": False,
    }
    single_resp = await client.post(
        "/api/v1/orders",
        headers={"Idempotency-Key": "e2e-single-1"},
        json=single_payload,
    )
    assert single_resp.status_code == 201
    order_1 = single_resp.json()
    assert order_1["status"] == "Pending"

    # 2. Idempotency replay returns exact original order without duplicating
    replay_resp = await client.post(
        "/api/v1/orders",
        headers={"Idempotency-Key": "e2e-single-1"},
        json=single_payload,
    )
    assert replay_resp.status_code == 201
    assert replay_resp.json()["order_number"] == order_1["order_number"]

    # 3. Soft stock lock blocks a second guest from ordering the last unit of Product A
    second_guest_resp = await client.post(
        "/api/v1/orders",
        headers={"Idempotency-Key": "e2e-second-guest-last-unit"},
        json={
            **single_payload,
            "name": "Guest Two",
            "phone": "01718882222",
        },
    )
    assert second_guest_resp.status_code == 422

    # 4. Guest places multi-item COD order from cart (2 units of Product B)
    cart_payload = {
        "name": "Cart Guest",
        "phone": "01718883333",
        "district": "Chattogram",
        "thana": "Panchlaish",
        "address": "Flat 4B, CDA Avenue",
        "delivery_zone": "outside_dhaka",
        "items": [{"variant_id": var_b_id, "quantity": 2}],
        "offers_opt_in": False,
        "duplicate_override": False,
    }
    cart_resp = await client.post(
        "/api/v1/orders",
        headers={"Idempotency-Key": "e2e-cart-1"},
        json=cart_payload,
    )
    assert cart_resp.status_code == 201
    order_2 = cart_resp.json()
    assert order_2["status"] == "Pending"

    # 5. Duplicate order protection blocks same phone + same product with a new idempotency key
    dup_resp = await client.post(
        "/api/v1/orders",
        headers={"Idempotency-Key": "e2e-cart-duplicate"},
        json={
            **cart_payload,
            "items": [{"variant_id": var_b_id, "quantity": 1}],
        },
    )
    assert dup_resp.status_code == 409

    # 6. Staff logs in and sees both Pending orders in admin orders list
    admin_csrf, admin_cookies = await _login_admin(client)
    client.cookies.clear()
    client.cookies.update(admin_cookies)
    list_resp = await client.get("/api/v1/admin/orders")
    assert list_resp.status_code == 200
    items = list_resp.json()["items"]
    order_numbers = {item["order_number"]: item for item in items}
    assert order_1["order_number"] in order_numbers
    assert order_2["order_number"] in order_numbers
    assert order_numbers[order_1["order_number"]]["status"] == "Pending"
    assert order_numbers[order_2["order_number"]]["status"] == "Pending"

    order_1_id = order_numbers[order_1["order_number"]]["id"]
    order_2_id = order_numbers[order_2["order_number"]]["id"]

    # 7. Staff confirms Order 1 -> stock drops atomically from 1 to 0 (never negative)
    confirm_resp = await client.post(
        f"/api/v1/admin/orders/{order_1_id}/status",
        headers={"X-CSRF-Token": admin_csrf},
        json={"status": "Confirmed"},
    )
    assert confirm_resp.status_code == 200
    assert confirm_resp.json()["status"] == "Confirmed"

    var_a = await db_session.scalar(select(ProductVariant).where(ProductVariant.id == var_a_id))
    assert var_a is not None
    assert var_a.stock == 0

    # 8. Staff cancels Confirmed Order 1 -> stock restores back to 1
    cancel_confirmed_resp = await client.post(
        f"/api/v1/admin/orders/{order_1_id}/status",
        headers={"X-CSRF-Token": admin_csrf},
        json={"status": "Cancelled", "reason": "Customer requested cancellation"},
    )
    assert cancel_confirmed_resp.status_code == 200
    assert cancel_confirmed_resp.json()["status"] == "Cancelled"
    await db_session.refresh(var_a)
    assert var_a.stock == 1

    # 9. Staff puts Pending Order 2 on Hold -> then Cancels it (stock remains 3, never negative)
    hold_resp = await client.post(
        f"/api/v1/admin/orders/{order_2_id}/status",
        headers={"X-CSRF-Token": admin_csrf},
        json={"status": "Hold", "reason": "Waiting for customer confirmation"},
    )
    assert hold_resp.status_code == 200
    assert hold_resp.json()["status"] == "Hold"

    cancel_hold_resp = await client.post(
        f"/api/v1/admin/orders/{order_2_id}/status",
        headers={"X-CSRF-Token": admin_csrf},
        json={"status": "Cancelled", "reason": "No response from customer"},
    )
    assert cancel_hold_resp.status_code == 200
    assert cancel_hold_resp.json()["status"] == "Cancelled"
    client.cookies.clear()

    var_b = await db_session.scalar(select(ProductVariant).where(ProductVariant.id == var_b_id))
    assert var_b is not None
    assert var_b.stock == 3

"""Async tests for customer registration, login, logout, CSRF, and profile endpoints."""

from datetime import UTC, datetime

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from core.constants import (
    ADMIN_CSRF_COOKIE,
    CSRF_HEADER_NAME,
    CUSTOMER_AUTH_COOKIE,
    CUSTOMER_CSRF_COOKIE,
    LOGIN_RATE_LIMIT_MAX_ATTEMPTS,
)
from tests.conftest import make_customer

pytestmark = pytest.mark.anyio


async def _fetch_customer_csrf(client: AsyncClient) -> str:
    res = await client.get("/api/v1/auth/csrf")
    assert res.status_code == 200
    assert CUSTOMER_CSRF_COOKIE in res.cookies
    return str(res.json()["csrf_token"])


async def test_health_check(client: AsyncClient) -> None:
    response = await client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


async def test_customer_register_normalizes_phone_and_sets_cookies(
    client: AsyncClient,
) -> None:
    response = await client.post(
        "/api/v1/auth/register",
        json={
            "name": "Rakib Hasan",
            "phone": "+8801712-345678",
            "email": "Rakib@Example.com",
            "password": "Password123!",
        },
    )
    assert response.status_code == 201
    body = response.json()
    assert body["user"]["phone"] == "01712345678"
    assert body["user"]["email"] == "rakib@example.com"
    assert "password_hash" not in body["user"]
    assert CUSTOMER_AUTH_COOKIE in response.cookies
    assert CUSTOMER_CSRF_COOKIE in response.cookies

    me_res = await client.get("/api/v1/auth/me")
    assert me_res.status_code == 200
    assert me_res.json()["phone"] == "01712345678"


async def test_customer_register_rejects_duplicate_phone_and_email(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    await make_customer(db_session, phone="01812345678", email="dup@example.com")
    csrf_token = await _fetch_customer_csrf(client)

    dup_phone = await client.post(
        "/api/v1/auth/register",
        headers={CSRF_HEADER_NAME: csrf_token},
        json={
            "name": "Other User",
            "phone": "01812345678",
            "email": "other@example.com",
            "password": "Password123!",
        },
    )
    assert dup_phone.status_code == 409

    dup_email = await client.post(
        "/api/v1/auth/register",
        headers={CSRF_HEADER_NAME: csrf_token},
        json={
            "name": "Other User",
            "phone": "01912345678",
            "email": "DUP@example.com",
            "password": "Password123!",
        },
    )
    assert dup_email.status_code == 409


async def test_customer_register_rejects_invalid_bd_phone(client: AsyncClient) -> None:
    csrf_token = await _fetch_customer_csrf(client)
    response = await client.post(
        "/api/v1/auth/register",
        headers={CSRF_HEADER_NAME: csrf_token},
        json={
            "name": "Bad Phone",
            "phone": "02123456789",
            "password": "Password123!",
        },
    )
    assert response.status_code == 422


async def test_customer_login_with_phone_and_email(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    await make_customer(
        db_session,
        phone="01722223333",
        email="buyer@example.com",
        password="BuyerPass123!",
    )

    by_phone = await client.post(
        "/api/v1/auth/login",
        json={"identifier": "+8801722223333", "password": "BuyerPass123!"},
    )
    assert by_phone.status_code == 200
    assert by_phone.json()["user"]["phone"] == "01722223333"

    csrf_token = by_phone.json()["csrf_token"]
    by_email = await client.post(
        "/api/v1/auth/login",
        headers={CSRF_HEADER_NAME: csrf_token},
        json={"identifier": "BUYER@example.com", "password": "BuyerPass123!"},
    )
    assert by_email.status_code == 200
    assert by_email.json()["user"]["email"] == "buyer@example.com"

    bad_pw = await client.post(
        "/api/v1/auth/login",
        headers={CSRF_HEADER_NAME: by_email.json()["csrf_token"]},
        json={"identifier": "01722223333", "password": "WrongPassword"},
    )
    assert bad_pw.status_code == 401


async def test_customer_inactive_or_soft_deleted_rejected(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    inactive = await make_customer(
        db_session,
        phone="01733334444",
        email="inactive@example.com",
        password="UserPass123!",
        is_active=False,
    )
    deleted = await make_customer(
        db_session,
        phone="01744445555",
        email="deleted@example.com",
        password="UserPass123!",
    )
    deleted.deleted_at = datetime.now(UTC)
    await db_session.commit()

    csrf_token = await _fetch_customer_csrf(client)
    inactive_res = await client.post(
        "/api/v1/auth/login",
        headers={CSRF_HEADER_NAME: csrf_token},
        json={"identifier": inactive.phone, "password": "UserPass123!"},
    )
    assert inactive_res.status_code == 401

    deleted_res = await client.post(
        "/api/v1/auth/login",
        headers={CSRF_HEADER_NAME: csrf_token},
        json={"identifier": deleted.phone, "password": "UserPass123!"},
    )
    assert deleted_res.status_code == 401


async def test_customer_logout_requires_csrf_and_revokes_session(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    await make_customer(db_session, phone="01611112222", password="UserPass123!")
    csrf_token = await _fetch_customer_csrf(client)
    login_res = await client.post(
        "/api/v1/auth/login",
        headers={CSRF_HEADER_NAME: csrf_token},
        json={"identifier": "01611112222", "password": "UserPass123!"},
    )
    assert login_res.status_code == 200
    csrf_token = login_res.json()["csrf_token"]
    saved_auth_cookie = login_res.cookies.get(CUSTOMER_AUTH_COOKIE)
    assert saved_auth_cookie is not None

    no_csrf = await client.post("/api/v1/auth/logout")
    assert no_csrf.status_code == 403

    # Cross-scope admin CSRF token must also be rejected on customer endpoints.
    admin_csrf_res = await client.get("/api/v1/admin/auth/csrf")
    admin_csrf = admin_csrf_res.json()["csrf_token"]
    assert ADMIN_CSRF_COOKIE in admin_csrf_res.cookies
    client.cookies.set(CUSTOMER_CSRF_COOKIE, admin_csrf)
    cross_csrf = await client.post(
        "/api/v1/auth/logout",
        headers={CSRF_HEADER_NAME: admin_csrf},
    )
    assert cross_csrf.status_code == 403

    client.cookies.set(CUSTOMER_CSRF_COOKIE, csrf_token)
    logout_res = await client.post(
        "/api/v1/auth/logout",
        headers={CSRF_HEADER_NAME: csrf_token},
    )
    assert logout_res.status_code == 200

    # Even if an old cookie is replayed, the revoked session must be rejected.
    client.cookies.set(CUSTOMER_AUTH_COOKIE, saved_auth_cookie)
    replayed = await client.get("/api/v1/auth/me")
    assert replayed.status_code == 401


async def test_customer_login_rate_limit(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    await make_customer(db_session, phone="01755556666", password="UserPass123!")
    csrf_token = await _fetch_customer_csrf(client)
    for _ in range(LOGIN_RATE_LIMIT_MAX_ATTEMPTS):
        res = await client.post(
            "/api/v1/auth/login",
            headers={CSRF_HEADER_NAME: csrf_token},
            json={"identifier": "01755556666", "password": "WrongPassword"},
        )
        assert res.status_code == 401

    limited = await client.post(
        "/api/v1/auth/login",
        headers={CSRF_HEADER_NAME: csrf_token},
        json={"identifier": "01755556666", "password": "UserPass123!"},
    )
    assert limited.status_code == 429

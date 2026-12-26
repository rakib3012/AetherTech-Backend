"""Customer authentication router (`/api/v1/auth/*`)."""

from typing import Annotated

from fastapi import APIRouter, Depends, Request, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from api.deps import get_current_customer, require_customer_csrf
from core.config import Settings, get_settings
from core.constants import (
    CUSTOMER_AUTH_COOKIE,
    CUSTOMER_CSRF_COOKIE,
    CUSTOMER_JWT_AUDIENCE,
    LOGIN_RATE_LIMIT_MAX_ATTEMPTS,
    LOGIN_RATE_LIMIT_WINDOW_SECONDS,
    REGISTER_RATE_LIMIT_MAX_ATTEMPTS,
    REGISTER_RATE_LIMIT_WINDOW_SECONDS,
)
from core.database import get_db
from core.security import generate_csrf_token, rate_limiter
from schemas.auth import (
    CustomerAuthResponse,
    CustomerLoginRequest,
    CustomerProfileUpdateRequest,
    CustomerRegisterRequest,
    CustomerResponse,
)
from schemas.common import CsrfResponse, MessageResponse
from services import auth_service
from services.auth_service import CustomerSessionContext
from utils.helpers import get_client_ip

router = APIRouter(prefix="/auth", tags=["Customer Auth"])


def _set_customer_cookies(
    response: Response,
    *,
    token: str,
    csrf_token: str,
    settings: Settings,
) -> None:
    domain = settings.normalized_cookie_domain
    max_age = settings.CUSTOMER_SESSION_TTL_MINUTES * 60
    response.set_cookie(
        key=CUSTOMER_AUTH_COOKIE,
        value=token,
        max_age=max_age,
        httponly=True,
        secure=settings.COOKIE_SECURE,
        samesite="lax",
        domain=domain,
        path="/",
    )
    response.set_cookie(
        key=CUSTOMER_CSRF_COOKIE,
        value=csrf_token,
        max_age=max_age,
        httponly=False,
        secure=settings.COOKIE_SECURE,
        samesite="lax",
        domain=domain,
        path="/",
    )


def _clear_customer_cookies(response: Response, *, settings: Settings) -> None:
    domain = settings.normalized_cookie_domain
    response.delete_cookie(key=CUSTOMER_AUTH_COOKIE, domain=domain, path="/")
    response.delete_cookie(key=CUSTOMER_CSRF_COOKIE, domain=domain, path="/")


@router.get("/csrf", response_model=CsrfResponse)
async def get_customer_csrf(
    response: Response,
    settings: Annotated[Settings, Depends(get_settings)],
) -> CsrfResponse:
    """Issue a signed customer CSRF cookie/token pair for storefront requests."""
    csrf_token = generate_csrf_token(settings.CSRF_SECRET, scope=CUSTOMER_JWT_AUDIENCE)
    response.set_cookie(
        key=CUSTOMER_CSRF_COOKIE,
        value=csrf_token,
        max_age=settings.CUSTOMER_SESSION_TTL_MINUTES * 60,
        httponly=False,
        secure=settings.COOKIE_SECURE,
        samesite="lax",
        domain=settings.normalized_cookie_domain,
        path="/",
    )
    return CsrfResponse(csrf_token=csrf_token)


@router.post(
    "/register",
    response_model=CustomerAuthResponse,
    status_code=status.HTTP_201_CREATED,
)
async def register(
    payload: CustomerRegisterRequest,
    request: Request,
    response: Response,
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> CustomerAuthResponse:
    """Register a new customer account (name, unique BD phone, optional email, password)."""
    ip = get_client_ip(request, trust_proxy_headers=settings.TRUST_PROXY_HEADERS)
    rate_limiter.check(
        f"customer_register:{ip}",
        limit=REGISTER_RATE_LIMIT_MAX_ATTEMPTS,
        window_seconds=REGISTER_RATE_LIMIT_WINDOW_SECONDS,
    )
    result = await auth_service.register_customer(
        db,
        name=payload.name,
        phone=payload.phone,
        email=payload.email,
        password=payload.password,
        settings=settings,
        ip=ip,
    )
    csrf_token = generate_csrf_token(settings.CSRF_SECRET, scope=CUSTOMER_JWT_AUDIENCE)
    _set_customer_cookies(response, token=result.token, csrf_token=csrf_token, settings=settings)
    return CustomerAuthResponse(
        user=CustomerResponse.model_validate(result.user),
        csrf_token=csrf_token,
    )


@router.post(
    "/login",
    response_model=CustomerAuthResponse,
)
async def login(
    payload: CustomerLoginRequest,
    request: Request,
    response: Response,
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> CustomerAuthResponse:
    """Log in a customer with phone or email plus password."""
    ip = get_client_ip(request, trust_proxy_headers=settings.TRUST_PROXY_HEADERS)
    rate_limiter.check(
        f"customer_login:{ip}:{payload.identifier.strip().lower()}",
        limit=LOGIN_RATE_LIMIT_MAX_ATTEMPTS,
        window_seconds=LOGIN_RATE_LIMIT_WINDOW_SECONDS,
    )
    result = await auth_service.login_customer(
        db,
        identifier=payload.identifier,
        password=payload.password,
        settings=settings,
        ip=ip,
    )
    csrf_token = generate_csrf_token(settings.CSRF_SECRET, scope=CUSTOMER_JWT_AUDIENCE)
    _set_customer_cookies(response, token=result.token, csrf_token=csrf_token, settings=settings)
    return CustomerAuthResponse(
        user=CustomerResponse.model_validate(result.user),
        csrf_token=csrf_token,
    )


@router.post(
    "/logout",
    response_model=MessageResponse,
    dependencies=[Depends(require_customer_csrf)],
)
async def logout(
    request: Request,
    response: Response,
    principal: Annotated[CustomerSessionContext, Depends(get_current_customer)],
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> MessageResponse:
    """Revoke the customer session and clear auth cookies."""
    await auth_service.logout_customer(
        db,
        jti=principal.jti,
        user_id=principal.user.id,
        ip=get_client_ip(request, trust_proxy_headers=settings.TRUST_PROXY_HEADERS),
    )
    _clear_customer_cookies(response, settings=settings)
    return MessageResponse(message="Logged out successfully.")


@router.get("/me", response_model=CustomerResponse)
async def me(
    principal: Annotated[CustomerSessionContext, Depends(get_current_customer)],
) -> CustomerResponse:
    """Return the currently authenticated customer's profile."""
    return CustomerResponse.model_validate(principal.user)


@router.patch(
    "/me",
    response_model=CustomerResponse,
    dependencies=[Depends(require_customer_csrf)],
)
async def update_me(
    payload: CustomerProfileUpdateRequest,
    request: Request,
    principal: Annotated[CustomerSessionContext, Depends(get_current_customer)],
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> CustomerResponse:
    """Update the authenticated customer's name and optional email (phone immutable)."""
    updated = await auth_service.update_customer_profile(
        db,
        user_id=principal.user.id,
        name=payload.name,
        email=payload.email,
        ip=get_client_ip(request, trust_proxy_headers=settings.TRUST_PROXY_HEADERS),
    )
    return CustomerResponse.model_validate(updated)

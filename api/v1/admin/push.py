"""Admin Web Push endpoints (`/api/v1/admin/push`)."""

from typing import Annotated

from fastapi import APIRouter, Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession

from api.deps import require_admin_csrf, require_permission
from core.config import Settings, get_settings
from core.database import get_db
from core.permissions import ORDER_VIEW
from integrations.web_push import WebPushInterface, get_web_push_dependency
from schemas.push import (
    PushConfigResponse,
    PushSubscribeRequest,
    PushSubscribeResponse,
    PushTestResponse,
    PushUnsubscribeRequest,
)
from services import push_service
from services.auth_service import AdminSessionContext

router = APIRouter(prefix="/admin/push", tags=["Admin Push"])


@router.get("/config", response_model=PushConfigResponse)
async def get_admin_push_config(
    principal: Annotated[AdminSessionContext, Depends(require_permission(ORDER_VIEW))],
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> PushConfigResponse:
    """Return Web Push config (public VAPID key and subscription count for current admin)."""
    return await push_service.get_push_config(
        db,
        actor=principal.admin,
        settings=settings,
    )


@router.post("/subscribe", response_model=PushSubscribeResponse)
async def subscribe_admin_push(
    payload: PushSubscribeRequest,
    request: Request,
    principal: Annotated[AdminSessionContext, Depends(require_permission(ORDER_VIEW))],
    _csrf: Annotated[None, Depends(require_admin_csrf)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> PushSubscribeResponse:
    """Register or update the current admin's browser push subscription."""
    return await push_service.subscribe_admin(
        db,
        actor=principal.admin,
        payload=payload,
        user_agent=request.headers.get("user-agent"),
    )


@router.delete("/subscribe", response_model=PushSubscribeResponse)
async def unsubscribe_admin_push(
    payload: PushUnsubscribeRequest,
    principal: Annotated[AdminSessionContext, Depends(require_permission(ORDER_VIEW))],
    _csrf: Annotated[None, Depends(require_admin_csrf)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> PushSubscribeResponse:
    """Remove the specified browser push subscription for the current admin."""
    return await push_service.unsubscribe_admin(
        db,
        actor=principal.admin,
        payload=payload,
    )


@router.post("/test", response_model=PushTestResponse)
async def send_admin_test_push(
    principal: Annotated[AdminSessionContext, Depends(require_permission(ORDER_VIEW))],
    _csrf: Annotated[None, Depends(require_admin_csrf)],
    db: Annotated[AsyncSession, Depends(get_db)],
    push_adapter: Annotated[WebPushInterface | None, Depends(get_web_push_dependency)],
) -> PushTestResponse:
    """Send a test push notification to all subscriptions owned by the current admin."""
    return await push_service.send_test_push(
        db,
        actor=principal.admin,
        push_adapter=push_adapter,
    )

"""Admin Web Push subscription management and order alert delivery service (T29)."""

from __future__ import annotations

import logging
from decimal import Decimal

from sqlalchemy.ext.asyncio import AsyncSession

from core.config import Settings
from integrations.web_push import (
    WebPushInterface,
    WebPushPayload,
    WebPushSubscriptionData,
    is_web_push_configured,
)
from models.admin import AdminUser
from models.push_subscription import PushSubscription
from repositories import push_repository
from schemas.push import (
    PushConfigResponse,
    PushSubscribeRequest,
    PushSubscribeResponse,
    PushTestResponse,
    PushUnsubscribeRequest,
)
from utils.helpers import log_json_event

logger = logging.getLogger("aethertech.web_push")


def _to_subscription_data(sub: PushSubscription) -> WebPushSubscriptionData | None:
    keys = sub.keys if isinstance(sub.keys, dict) else {}
    p256dh = keys.get("p256dh")
    auth = keys.get("auth")
    if not isinstance(p256dh, str) or not isinstance(auth, str):
        return None
    if not p256dh.strip() or not auth.strip():
        return None
    return WebPushSubscriptionData(
        endpoint=sub.endpoint,
        p256dh=p256dh,
        auth=auth,
    )


async def get_push_config(
    db: AsyncSession,
    *,
    actor: AdminUser,
    settings: Settings,
) -> PushConfigResponse:
    """Return Web Push availability, public VAPID key, and actor's subscription count."""
    enabled = is_web_push_configured(settings)
    count = await push_repository.count_admin_subscriptions(db, actor.id)
    return PushConfigResponse(
        enabled=enabled,
        vapid_public_key=settings.VAPID_PUBLIC_KEY.strip() if enabled else None,
        subscription_count=count,
    )


async def subscribe_admin(
    db: AsyncSession,
    *,
    actor: AdminUser,
    payload: PushSubscribeRequest,
    user_agent: str | None,
) -> PushSubscribeResponse:
    """Register or refresh an admin browser Web Push subscription."""
    cleaned_ua = user_agent.strip()[:255] if user_agent and user_agent.strip() else None
    try:
        await push_repository.upsert_subscription(
            db,
            admin_id=actor.id,
            endpoint=payload.endpoint,
            keys={
                "p256dh": payload.keys.p256dh,
                "auth": payload.keys.auth,
            },
            user_agent=cleaned_ua,
        )
        count = await push_repository.count_admin_subscriptions(db, actor.id)
        await db.flush()
        await db.commit()
    except Exception:
        await db.rollback()
        raise
    return PushSubscribeResponse(subscribed=True, subscription_count=count)


async def unsubscribe_admin(
    db: AsyncSession,
    *,
    actor: AdminUser,
    payload: PushUnsubscribeRequest,
) -> PushSubscribeResponse:
    """Remove an admin browser Web Push subscription by endpoint."""
    try:
        await push_repository.delete_subscription(
            db,
            admin_id=actor.id,
            endpoint=payload.endpoint,
        )
        count = await push_repository.count_admin_subscriptions(db, actor.id)
        await db.flush()
        await db.commit()
    except Exception:
        await db.rollback()
        raise
    return PushSubscribeResponse(subscribed=False, subscription_count=count)


async def send_test_push(
    db: AsyncSession,
    *,
    actor: AdminUser,
    push_adapter: WebPushInterface | None,
) -> PushTestResponse:
    """Send a test browser push notification to all subscriptions owned by actor."""
    if push_adapter is None:
        return PushTestResponse(attempted=0, delivered=0, removed_expired=0)

    subscriptions = await push_repository.list_admin_subscriptions(db, actor.id)
    if not subscriptions:
        return PushTestResponse(attempted=0, delivered=0, removed_expired=0)

    payload = WebPushPayload(
        title="AetherTech Order Alerts",
        body="Browser notifications are working on this device.",
        url="/admin",
    )

    attempted = 0
    delivered = 0
    expired_ids: list[int] = []

    for sub in subscriptions:
        sub_data = _to_subscription_data(sub)
        if sub_data is None:
            expired_ids.append(sub.id)
            continue
        attempted += 1
        try:
            result = await push_adapter.send_notification(sub_data, payload)
        except Exception as exc:
            log_json_event(
                logger,
                "web_push.test_send_exception",
                admin_id=actor.id,
                subscription_id=sub.id,
                error_type=type(exc).__name__,
            )
            continue

        if result.delivered:
            delivered += 1
        elif result.expired:
            expired_ids.append(sub.id)

    removed_expired = 0
    if expired_ids:
        try:
            removed_expired = await push_repository.delete_subscriptions_by_ids(
                db,
                expired_ids,
            )
            await db.flush()
            await db.commit()
        except Exception:
            await db.rollback()
            raise

    return PushTestResponse(
        attempted=attempted,
        delivered=delivered,
        removed_expired=removed_expired,
    )


async def notify_admins_of_new_order(
    db: AsyncSession,
    *,
    order_id: int,
    order_number: str,
    customer_name: str,
    total: Decimal,
    push_adapter: WebPushInterface | None,
) -> int:
    """Fail-open post-commit Web Push alert to all subscribed active admins."""
    if push_adapter is None:
        return 0

    try:
        subscriptions = await push_repository.list_all_active_admin_subscriptions(db)
    except Exception as exc:
        log_json_event(
            logger,
            "web_push.load_subscriptions_failed",
            order_number=order_number,
            error_type=type(exc).__name__,
        )
        return 0

    if not subscriptions:
        return 0

    payload = WebPushPayload(
        title=f"New order {order_number}",
        body=f"{customer_name} · ৳{total:,.2f} COD",
        url=f"/admin/orders/{order_id}",
        tag=f"order-{order_number}",
    )

    delivered = 0
    expired_ids: list[int] = []

    for sub in subscriptions:
        sub_data = _to_subscription_data(sub)
        if sub_data is None:
            expired_ids.append(sub.id)
            continue
        try:
            result = await push_adapter.send_notification(sub_data, payload)
        except Exception as exc:
            log_json_event(
                logger,
                "web_push.order_alert_exception",
                order_number=order_number,
                subscription_id=sub.id,
                error_type=type(exc).__name__,
            )
            continue

        if result.delivered:
            delivered += 1
        elif result.expired:
            expired_ids.append(sub.id)

    if expired_ids:
        try:
            await push_repository.delete_subscriptions_by_ids(db, expired_ids)
            await db.flush()
            await db.commit()
        except Exception as exc:
            await db.rollback()
            log_json_event(
                logger,
                "web_push.cleanup_expired_failed",
                order_number=order_number,
                expired_count=len(expired_ids),
                error_type=type(exc).__name__,
            )

    return delivered


async def notify_super_admins_of_backup_failure(
    db: AsyncSession,
    *,
    error_message: str,
    push_adapter: WebPushInterface | None,
) -> int:
    """Fail-open Web Push alert to subscribed active Super Admins when a backup fails."""
    if push_adapter is None:
        return 0

    try:
        subscriptions = await push_repository.list_active_super_admin_subscriptions(db)
    except Exception as exc:
        log_json_event(
            logger,
            "web_push.backup_alert_load_failed",
            error_type=type(exc).__name__,
        )
        return 0

    if not subscriptions:
        return 0

    short_error = error_message.strip()[:140] or "Off-server backup failed."
    payload = WebPushPayload(
        title="AetherTech Backup Failed",
        body=short_error,
        url="/admin/settings",
        tag="backup-failed",
    )

    delivered = 0
    expired_ids: list[int] = []

    for sub in subscriptions:
        sub_data = _to_subscription_data(sub)
        if sub_data is None:
            expired_ids.append(sub.id)
            continue
        try:
            result = await push_adapter.send_notification(sub_data, payload)
        except Exception as exc:
            log_json_event(
                logger,
                "web_push.backup_alert_exception",
                subscription_id=sub.id,
                error_type=type(exc).__name__,
            )
            continue

        if result.delivered:
            delivered += 1
        elif result.expired:
            expired_ids.append(sub.id)

    if expired_ids:
        try:
            await push_repository.delete_subscriptions_by_ids(db, expired_ids)
            await db.flush()
            await db.commit()
        except Exception as exc:
            await db.rollback()
            log_json_event(
                logger,
                "web_push.backup_alert_cleanup_failed",
                expired_count=len(expired_ids),
                error_type=type(exc).__name__,
            )

    return delivered

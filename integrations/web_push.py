"""Web Push integration adapter (pywebpush) and in-memory test fake (T29)."""

from __future__ import annotations

import asyncio
import json
import logging
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Annotated, Any

from fastapi import Depends
from pywebpush import WebPushException, webpush

from core.config import Settings, get_settings
from utils.helpers import log_json_event

logger = logging.getLogger("aethertech.web_push")

_EXPIRED_STATUS_CODES = frozenset({404, 410})


@dataclass(frozen=True, slots=True)
class WebPushSubscriptionData:
    """Browser push subscription endpoint and encryption keys."""

    endpoint: str
    p256dh: str
    auth: str


@dataclass(frozen=True, slots=True)
class WebPushPayload:
    """Notification payload delivered to the admin service worker."""

    title: str
    body: str
    url: str
    tag: str | None = None


@dataclass(frozen=True, slots=True)
class WebPushSendResult:
    """Outcome of a single Web Push delivery attempt."""

    delivered: bool
    expired: bool = False
    status_code: int | None = None
    error: str | None = None


class WebPushInterface(ABC):
    """Abstract interface for Web Push notification delivery."""

    @abstractmethod
    async def send_notification(
        self,
        subscription: WebPushSubscriptionData,
        payload: WebPushPayload,
    ) -> WebPushSendResult:
        """Deliver a single Web Push notification to one subscription."""


class PyWebPushAdapter(WebPushInterface):
    """Production Web Push adapter backed by pywebpush in a worker thread."""

    def __init__(
        self,
        *,
        vapid_private_key: str,
        vapid_subject: str = "mailto:admin@aethertech.local",
        timeout_seconds: float = 5.0,
    ) -> None:
        self._vapid_private_key = vapid_private_key.strip()
        self._vapid_subject = vapid_subject.strip() or "mailto:admin@aethertech.local"
        self._timeout_seconds = timeout_seconds

    def _send_sync(
        self,
        subscription: WebPushSubscriptionData,
        payload_json: str,
    ) -> Any:
        return webpush(
            subscription_info={
                "endpoint": subscription.endpoint,
                "keys": {
                    "p256dh": subscription.p256dh,
                    "auth": subscription.auth,
                },
            },
            data=payload_json,
            vapid_private_key=self._vapid_private_key,
            vapid_claims={"sub": self._vapid_subject},
            timeout=self._timeout_seconds,
        )

    async def send_notification(
        self,
        subscription: WebPushSubscriptionData,
        payload: WebPushPayload,
    ) -> WebPushSendResult:
        """Deliver a notification without blocking the event loop or raising."""
        body_dict: dict[str, Any] = {
            "title": payload.title,
            "body": payload.body,
            "url": payload.url,
        }
        if payload.tag is not None:
            body_dict["tag"] = payload.tag
        payload_json = json.dumps(body_dict)

        try:
            response = await asyncio.to_thread(self._send_sync, subscription, payload_json)
            status_code = getattr(response, "status_code", 201)
            return WebPushSendResult(
                delivered=True,
                expired=False,
                status_code=int(status_code) if isinstance(status_code, int) else None,
            )
        except WebPushException as exc:
            response = getattr(exc, "response", None)
            raw_status = getattr(response, "status_code", None)
            status_code = int(raw_status) if isinstance(raw_status, int) else None
            if status_code in _EXPIRED_STATUS_CODES:
                return WebPushSendResult(
                    delivered=False,
                    expired=True,
                    status_code=status_code,
                    error="subscription_expired",
                )
            log_json_event(
                logger,
                "web_push.send_failed",
                status_code=status_code,
                error_type=type(exc).__name__,
            )
            return WebPushSendResult(
                delivered=False,
                expired=False,
                status_code=status_code,
                error=type(exc).__name__,
            )
        except Exception as exc:
            log_json_event(
                logger,
                "web_push.send_error",
                error_type=type(exc).__name__,
            )
            return WebPushSendResult(
                delivered=False,
                expired=False,
                status_code=None,
                error=type(exc).__name__,
            )


class FakeWebPushAdapter(WebPushInterface):
    """In-memory Web Push adapter for deterministic unit and API tests."""

    def __init__(
        self,
        *,
        expired_endpoints: set[str] | None = None,
        should_fail: bool = False,
    ) -> None:
        self.sent: list[tuple[WebPushSubscriptionData, WebPushPayload]] = []
        self.expired_endpoints: set[str] = set(expired_endpoints or ())
        self.should_fail = should_fail

    async def send_notification(
        self,
        subscription: WebPushSubscriptionData,
        payload: WebPushPayload,
    ) -> WebPushSendResult:
        """Record deliveries, simulate 410 expiry, or raise on simulated failure."""
        if self.should_fail:
            raise RuntimeError("Simulated Web Push failure.")
        if subscription.endpoint in self.expired_endpoints:
            return WebPushSendResult(
                delivered=False,
                expired=True,
                status_code=410,
                error="subscription_expired",
            )
        self.sent.append((subscription, payload))
        return WebPushSendResult(delivered=True, expired=False, status_code=201)


def is_web_push_configured(settings: Settings) -> bool:
    """Return True when both VAPID public and private keys are set in env."""
    return bool(settings.VAPID_PUBLIC_KEY.strip() and settings.VAPID_PRIVATE_KEY.strip())


def get_web_push_dependency(
    settings: Annotated[Settings, Depends(get_settings)],
) -> WebPushInterface | None:
    """FastAPI dependency returning a configured PyWebPushAdapter or None."""
    if not is_web_push_configured(settings):
        return None
    return PyWebPushAdapter(
        vapid_private_key=settings.VAPID_PRIVATE_KEY,
        vapid_subject=settings.VAPID_SUBJECT,
        timeout_seconds=settings.WEB_PUSH_TIMEOUT_SECONDS,
    )

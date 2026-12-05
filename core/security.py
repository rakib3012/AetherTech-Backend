"""Password hashing, isolated JWT helpers, signed CSRF tokens, and rate limiting."""

import asyncio
import hashlib
import hmac
import secrets
import threading
import time
from collections import defaultdict, deque
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import bcrypt
import jwt

from core.constants import (
    ADMIN_JWT_AUDIENCE,
    CUSTOMER_JWT_AUDIENCE,
    JWT_ALGORITHM,
    JWT_ISSUER,
)
from core.exceptions import AuthenticationError, RateLimitError


@dataclass(frozen=True)
class TokenPayload:
    """Validated JWT claims extracted from a customer or admin token."""

    subject_id: int
    jti: str
    audience: str
    role: str | None
    expires_at: datetime


def hash_password(plain_password: str) -> str:
    """Hash a plain-text password using bcrypt."""
    password_bytes = plain_password.encode("utf-8")
    if len(password_bytes) > 72:
        raise ValueError("Password exceeds maximum bcrypt length of 72 bytes.")
    hashed = bcrypt.hashpw(password_bytes, bcrypt.gensalt())
    return hashed.decode("utf-8")


def verify_password(plain_password: str, password_hash: str) -> bool:
    """Verify a plain-text password against a bcrypt hash."""
    try:
        return bcrypt.checkpw(
            plain_password.encode("utf-8"),
            password_hash.encode("utf-8"),
        )
    except ValueError:
        return False


async def hash_password_async(plain_password: str) -> str:
    """Hash a password off the asyncio event loop using a worker thread."""
    return await asyncio.to_thread(hash_password, plain_password)


async def verify_password_async(plain_password: str, password_hash: str) -> bool:
    """Verify a password off the asyncio event loop using a worker thread."""
    return await asyncio.to_thread(verify_password, plain_password, password_hash)


def _create_jwt(
    *,
    subject_id: int,
    secret: str,
    audience: str,
    ttl_minutes: int,
    role: str | None = None,
) -> tuple[str, str, datetime]:
    now = datetime.now(UTC)
    expires_at = now + timedelta(minutes=ttl_minutes)
    jti = uuid4().hex
    payload: dict[str, object] = {
        "sub": str(subject_id),
        "jti": jti,
        "aud": audience,
        "iss": JWT_ISSUER,
        "iat": int(now.timestamp()),
        "exp": int(expires_at.timestamp()),
    }
    if role is not None:
        payload["role"] = role
    token = jwt.encode(payload, secret, algorithm=JWT_ALGORITHM)
    return token, jti, expires_at


def _decode_jwt(*, token: str, secret: str, expected_audience: str) -> TokenPayload:
    try:
        decoded = jwt.decode(
            token,
            secret,
            algorithms=[JWT_ALGORITHM],
            audience=expected_audience,
            issuer=JWT_ISSUER,
            options={"require": ["sub", "jti", "aud", "iss", "exp", "iat"]},
        )
        subject_id = int(decoded["sub"])
        jti = str(decoded["jti"])
        exp_ts = int(decoded["exp"])
    except (jwt.PyJWTError, KeyError, TypeError, ValueError) as exc:
        raise AuthenticationError("Invalid or expired session token.") from exc

    role_raw = decoded.get("role")
    role = str(role_raw) if role_raw is not None else None
    return TokenPayload(
        subject_id=subject_id,
        jti=jti,
        audience=expected_audience,
        role=role,
        expires_at=datetime.fromtimestamp(exp_ts, tz=UTC),
    )


def create_customer_token(
    *,
    user_id: int,
    secret: str,
    ttl_minutes: int,
) -> tuple[str, str, datetime]:
    """Create a customer-scoped JWT signed with JWT_CUSTOMER_SECRET."""
    return _create_jwt(
        subject_id=user_id,
        secret=secret,
        audience=CUSTOMER_JWT_AUDIENCE,
        ttl_minutes=ttl_minutes,
    )


def decode_customer_token(*, token: str, secret: str) -> TokenPayload:
    """Decode and validate a customer-scoped JWT."""
    return _decode_jwt(
        token=token,
        secret=secret,
        expected_audience=CUSTOMER_JWT_AUDIENCE,
    )


def create_admin_token(
    *,
    admin_id: int,
    role: str,
    secret: str,
    ttl_minutes: int,
) -> tuple[str, str, datetime]:
    """Create an admin-scoped JWT signed with JWT_ADMIN_SECRET."""
    return _create_jwt(
        subject_id=admin_id,
        secret=secret,
        audience=ADMIN_JWT_AUDIENCE,
        ttl_minutes=ttl_minutes,
        role=role,
    )


def decode_admin_token(*, token: str, secret: str) -> TokenPayload:
    """Decode and validate an admin-scoped JWT."""
    return _decode_jwt(
        token=token,
        secret=secret,
        expected_audience=ADMIN_JWT_AUDIENCE,
    )


def generate_csrf_token(secret: str, *, scope: str) -> str:
    """Generate a domain-separated HMAC-signed CSRF token (`nonce.signature`)."""
    nonce = secrets.token_urlsafe(24)
    message = f"{scope}:{nonce}".encode()
    signature = hmac.new(secret.encode("utf-8"), message, hashlib.sha256).hexdigest()
    return f"{nonce}.{signature}"


def verify_csrf_token(
    *,
    cookie_token: str | None,
    header_token: str | None,
    secret: str,
    scope: str,
) -> bool:
    """Validate that double-submitted CSRF tokens match and are signed for scope."""
    if not cookie_token or not header_token:
        return False
    if not hmac.compare_digest(cookie_token, header_token):
        return False
    parts = cookie_token.split(".", 1)
    if len(parts) != 2 or not parts[0] or not parts[1]:
        return False
    nonce, provided_sig = parts
    message = f"{scope}:{nonce}".encode()
    expected_sig = hmac.new(secret.encode("utf-8"), message, hashlib.sha256).hexdigest()
    return hmac.compare_digest(provided_sig, expected_sig)


def mask_phone(phone: str) -> str:
    """Mask a phone number for structured logging without exposing PII."""
    cleaned = phone.strip()
    if len(cleaned) <= 5:
        return "***"
    return f"{cleaned[:3]}****{cleaned[-4:]}"


class InMemoryRateLimiter:
    """Sliding-window rate limiter placeholder until Redis is wired."""

    def __init__(self) -> None:
        self._buckets: dict[str, deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()

    def check(self, key: str, *, limit: int, window_seconds: int) -> None:
        """Raise RateLimitError if key exceeds limit within window_seconds."""
        now = time.monotonic()
        cutoff = now - window_seconds
        with self._lock:
            bucket = self._buckets[key]
            while bucket and bucket[0] <= cutoff:
                bucket.popleft()
            if len(bucket) >= limit:
                raise RateLimitError("Too many requests. Please try again shortly.")
            bucket.append(now)

            # Prune expired keys periodically to avoid unbounded growth.
            if len(self._buckets) > 1000:
                stale_keys = [
                    k
                    for k, entries in self._buckets.items()
                    if not entries or entries[-1] <= cutoff
                ]
                for stale_key in stale_keys:
                    del self._buckets[stale_key]

    def reset(self) -> None:
        """Clear all rate-limit buckets (used by tests)."""
        with self._lock:
            self._buckets.clear()


rate_limiter = InMemoryRateLimiter()

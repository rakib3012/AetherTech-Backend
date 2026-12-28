"""Shared async HTTP client wrapper for external provider integrations."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import httpx

from core.exceptions import IntegrationError
from utils.helpers import log_json_event

logger = logging.getLogger("aethertech.integrations.http")

_RETRYABLE_METHODS: frozenset[str] = frozenset({"GET"})


class AsyncHttpClient:
    """Typed httpx.AsyncClient wrapper with explicit timeouts and safe GET-only retries."""

    def __init__(
        self,
        *,
        base_url: str,
        provider_name: str,
        timeout_seconds: float = 10.0,
        max_retries: int = 2,
        default_headers: dict[str, str] | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        backoff_base_seconds: float = 0.1,
    ) -> None:
        self._base_url = base_url.strip().rstrip("/")
        self._provider_name = provider_name
        self._timeout = httpx.Timeout(
            connect=timeout_seconds,
            read=timeout_seconds,
            write=timeout_seconds,
            pool=timeout_seconds,
        )
        self._max_retries = max(0, max_retries)
        self._default_headers = dict(default_headers or {})
        self._transport = transport
        self._backoff_base_seconds = max(0.0, backoff_base_seconds)

    async def get_json(
        self,
        path: str,
        *,
        headers: dict[str, str] | None = None,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Execute an idempotent GET request and parse a JSON object response."""
        return await self.request_json("GET", path, headers=headers, params=params)

    async def post_json(
        self,
        path: str,
        *,
        json_body: dict[str, Any],
        headers: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """Execute a non-retried POST request and parse a JSON object response."""
        return await self.request_json("POST", path, headers=headers, json_body=json_body)

    async def request_json(
        self,
        method: str,
        path: str,
        *,
        headers: dict[str, str] | None = None,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Execute an outbound HTTP request with explicit timeouts and GET-only retries."""
        normalized_method = method.upper()
        normalized_path = "/" + path.lstrip("/")
        can_retry = normalized_method in _RETRYABLE_METHODS
        max_attempts = (self._max_retries + 1) if can_retry else 1

        merged_headers = dict(self._default_headers)
        if headers:
            merged_headers.update(headers)

        async with httpx.AsyncClient(
            base_url=self._base_url,
            timeout=self._timeout,
            headers=merged_headers,
            transport=self._transport,
        ) as client:
            for attempt in range(1, max_attempts + 1):
                try:
                    response = await client.request(
                        normalized_method,
                        normalized_path,
                        params=params,
                        json=json_body,
                    )
                except httpx.TimeoutException as exc:
                    log_json_event(
                        logger,
                        "integration.http.timeout",
                        provider=self._provider_name,
                        method=normalized_method,
                        path=normalized_path,
                        attempt=attempt,
                        error_type=type(exc).__name__,
                    )
                    if can_retry and attempt < max_attempts:
                        await self._sleep_backoff(attempt)
                        continue
                    raise IntegrationError(
                        f"{self._provider_name} request timed out.",
                        status_code=504,
                        code="integration_timeout",
                        provider=self._provider_name,
                    ) from exc
                except httpx.HTTPError as exc:
                    log_json_event(
                        logger,
                        "integration.http.network_error",
                        provider=self._provider_name,
                        method=normalized_method,
                        path=normalized_path,
                        attempt=attempt,
                        error_type=type(exc).__name__,
                    )
                    if can_retry and attempt < max_attempts:
                        await self._sleep_backoff(attempt)
                        continue
                    raise IntegrationError(
                        f"{self._provider_name} network error.",
                        status_code=502,
                        code="integration_network_error",
                        provider=self._provider_name,
                    ) from exc

                status_code = response.status_code
                if 500 <= status_code < 600:
                    log_json_event(
                        logger,
                        "integration.http.upstream_error",
                        provider=self._provider_name,
                        method=normalized_method,
                        path=normalized_path,
                        status_code=status_code,
                        attempt=attempt,
                    )
                    if can_retry and attempt < max_attempts:
                        await self._sleep_backoff(attempt)
                        continue
                    raise IntegrationError(
                        f"{self._provider_name} returned an upstream server error.",
                        status_code=502,
                        code="integration_upstream_error",
                        provider=self._provider_name,
                        upstream_status=status_code,
                    )

                if status_code in (401, 403):
                    log_json_event(
                        logger,
                        "integration.http.auth_error",
                        provider=self._provider_name,
                        method=normalized_method,
                        path=normalized_path,
                        status_code=status_code,
                    )
                    raise IntegrationError(
                        f"{self._provider_name} authentication failed.",
                        status_code=502,
                        code="integration_auth_error",
                        provider=self._provider_name,
                        upstream_status=status_code,
                    )

                if status_code == 422:
                    log_json_event(
                        logger,
                        "integration.http.validation_error",
                        provider=self._provider_name,
                        method=normalized_method,
                        path=normalized_path,
                        status_code=status_code,
                    )
                    raise IntegrationError(
                        f"{self._provider_name} rejected the request payload.",
                        status_code=422,
                        code="integration_validation_error",
                        provider=self._provider_name,
                        upstream_status=status_code,
                    )

                if status_code == 429:
                    log_json_event(
                        logger,
                        "integration.http.rate_limited",
                        provider=self._provider_name,
                        method=normalized_method,
                        path=normalized_path,
                        status_code=status_code,
                    )
                    raise IntegrationError(
                        f"{self._provider_name} rate limit exceeded.",
                        status_code=503,
                        code="integration_rate_limited",
                        provider=self._provider_name,
                        upstream_status=status_code,
                    )

                if status_code >= 400:
                    log_json_event(
                        logger,
                        "integration.http.client_error",
                        provider=self._provider_name,
                        method=normalized_method,
                        path=normalized_path,
                        status_code=status_code,
                    )
                    raise IntegrationError(
                        f"{self._provider_name} request failed.",
                        status_code=502,
                        code="integration_client_error",
                        provider=self._provider_name,
                        upstream_status=status_code,
                    )

                try:
                    payload = response.json()
                except ValueError as exc:
                    log_json_event(
                        logger,
                        "integration.http.invalid_json",
                        provider=self._provider_name,
                        method=normalized_method,
                        path=normalized_path,
                        status_code=status_code,
                    )
                    raise IntegrationError(
                        f"{self._provider_name} returned invalid JSON.",
                        status_code=502,
                        code="integration_invalid_response",
                        provider=self._provider_name,
                        upstream_status=status_code,
                    ) from exc

                if not isinstance(payload, dict):
                    raise IntegrationError(
                        f"{self._provider_name} returned an unexpected response shape.",
                        status_code=502,
                        code="integration_invalid_response",
                        provider=self._provider_name,
                        upstream_status=status_code,
                    )

                return payload

        raise IntegrationError(
            f"{self._provider_name} request failed.",
            status_code=502,
            code="integration_error",
            provider=self._provider_name,
        )

    async def _sleep_backoff(self, attempt: int) -> None:
        if self._backoff_base_seconds > 0:
            await asyncio.sleep(self._backoff_base_seconds * (2 ** (attempt - 1)))

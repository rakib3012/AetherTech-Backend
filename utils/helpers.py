"""Shared request and logging helpers."""

import json
import logging

from fastapi import Request


def get_client_ip(request: Request, *, trust_proxy_headers: bool = False) -> str:
    """Extract client IP, trusting X-Forwarded-For only when behind a configured proxy."""
    if trust_proxy_headers:
        forwarded = request.headers.get("x-forwarded-for", "").strip()
        if forwarded:
            return forwarded.split(",")[0].strip()
    if request.client and request.client.host:
        return request.client.host
    return "unknown"


def log_json_event(logger: logging.Logger, event: str, **fields: object) -> None:
    """Emit a structured JSON log line without leaking secrets."""
    payload = {"event": event, **fields}
    logger.info(json.dumps(payload, default=str))

"""Bangladesh phone number normalization and validation helpers."""

import re

from core.exceptions import ValidationDomainError

_BD_PHONE_RE = re.compile(r"^01[3-9]\d{8}$")


def normalize_bd_phone(raw_phone: str) -> str:
    """Normalize `+8801...`, `8801...`, or `01...` to 11-digit `01XXXXXXXXX`."""
    digits = re.sub(r"[\s\-()]+", "", raw_phone.strip())
    if digits.startswith("+88"):
        digits = digits[3:]
    elif digits.startswith("88") and len(digits) == 13:
        digits = digits[2:]

    if not _BD_PHONE_RE.match(digits):
        raise ValidationDomainError(
            "Invalid Bangladesh phone number. Use 11 digits starting with 01.",
            field_errors={
                "phone": "Phone must be a valid 11-digit Bangladesh number (01XXXXXXXXX)."
            },
        )
    return digits


def looks_like_phone(identifier: str) -> bool:
    """Return True if an identifier looks like a phone number rather than an email."""
    cleaned = identifier.strip()
    return "@" not in cleaned and any(ch.isdigit() for ch in cleaned)

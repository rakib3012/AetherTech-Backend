"""Risk scoring engine, value-rule band overrides, and Risk Center services (T17, T19)."""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Literal, cast

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from core.config import get_settings
from core.constants import (
    DEFAULT_FAKE_BLACKLIST_THRESHOLD,
    SETTING_RISK_RULES,
    TRUST_LEVEL_TRUSTED,
    TRUST_LEVEL_VIP,
)
from core.exceptions import (
    IntegrationError,
    NotFoundError,
    PermissionDeniedError,
    ValidationDomainError,
)
from core.permissions import CUSTOMER_BLOCK, SETTINGS_MANAGE
from core.security import mask_phone
from integrations.fraud_provider import FAIL_OPEN_NOTE, FraudCheckResult, FraudProvider
from models.admin import AdminUser
from models.base import utc_now
from models.order import Order
from models.risk_assessment import RiskAssessment
from repositories import (
    audit_repository,
    blacklist_repository,
    fraud_cache_repository,
    risk_repository,
    setting_repository,
)
from schemas.risk import (
    BlacklistEntryCreateRequest,
    BlacklistEntryResponse,
    BlacklistListResponse,
    BlacklistSuggestionItem,
    BlacklistSuggestionListResponse,
    FlaggedOrderItem,
    FlaggedOrderListResponse,
    FlaggedOrderReasonItem,
    RiskRulesResponse,
    RiskRulesUpdateRequest,
)
from services.auth_service import get_admin_permissions
from utils.helpers import log_json_event
from utils.phone import normalize_bd_phone

logger = logging.getLogger("aethertech.services.risk")

RiskBand = Literal["Low", "Medium", "High"]
TrustLevel = Literal["New", "Trusted", "VIP", "Flagged"]

# Bangladesh has no daylight saving; a fixed UTC+6 offset avoids a tzdata dependency.
_DHAKA_TZ = timezone(timedelta(hours=6), name="Asia/Dhaka")

_BAND_RANK: dict[RiskBand, int] = {
    "Low": 0,
    "Medium": 1,
    "High": 2,
}

# Canonical 64 districts of Bangladesh (lowercase) plus common spelling aliases.
_BD_DISTRICT_CANONICAL: tuple[str, ...] = (
    "bagerhat",
    "bandarban",
    "barguna",
    "barishal",
    "bhola",
    "bogura",
    "brahmanbaria",
    "chandpur",
    "chapainawabganj",
    "chattogram",
    "chuadanga",
    "cox's bazar",
    "cumilla",
    "dhaka",
    "dinajpur",
    "faridpur",
    "feni",
    "gaibandha",
    "gazipur",
    "gopalganj",
    "habiganj",
    "jamalpur",
    "jashore",
    "jhalokati",
    "jhenaidah",
    "joypurhat",
    "khagrachhari",
    "khulna",
    "kishoreganj",
    "kurigram",
    "kushtia",
    "lakshmipur",
    "lalmonirhat",
    "madaripur",
    "magura",
    "manikganj",
    "meherpur",
    "moulvibazar",
    "munshiganj",
    "mymensingh",
    "naogaon",
    "narail",
    "narayanganj",
    "narsingdi",
    "natore",
    "netrokona",
    "nilphamari",
    "noakhali",
    "pabna",
    "panchagarh",
    "patuakhali",
    "pirojpur",
    "rajbari",
    "rajshahi",
    "rangamati",
    "rangpur",
    "satkhira",
    "shariatpur",
    "sherpur",
    "sirajganj",
    "sunamganj",
    "sylhet",
    "tangail",
    "thakurgaon",
)

_BD_DISTRICT_ALIASES: dict[str, str] = {
    "barisal": "barishal",
    "bogra": "bogura",
    "chapai nawabganj": "chapainawabganj",
    "chittagong": "chattogram",
    "comilla": "cumilla",
    "coxs bazar": "cox's bazar",
    "jessore": "jashore",
    "jhalokathi": "jhalokati",
    "khagrachari": "khagrachhari",
    "maulvibazar": "moulvibazar",
    "netrakona": "netrokona",
}

_ALL_DISTRICT_TERMS: dict[str, str] = {
    **{name: name for name in _BD_DISTRICT_CANONICAL},
    **_BD_DISTRICT_ALIASES,
}

# Match longer names first so multi-word districts (e.g. "cox's bazar") match cleanly.
_DISTRICT_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = tuple(
    (
        re.compile(rf"(?<![a-z0-9]){re.escape(term)}(?![a-z0-9])", re.IGNORECASE),
        canonical,
    )
    for term, canonical in sorted(
        _ALL_DISTRICT_TERMS.items(),
        key=lambda item: len(item[0]),
        reverse=True,
    )
)

_VALUE_RULE_CODES: frozenset[str] = frozenset({"value_rule_medium", "value_rule_high"})


@dataclass(frozen=True, slots=True)
class RiskConfig:
    """Configurable risk weights, caps, floors, band boundaries, and value thresholds."""

    base_score: int = 20
    delivered_order_delta: int = -15
    delivered_floor: int = -30
    returned_or_fake_delta: int = 25
    returned_or_fake_cap: int = 50
    new_customer_high_value_points: int = 15
    phone_multi_address_threshold: int = 3
    phone_multi_address_points: int = 15
    address_multi_phone_threshold: int = 3
    address_multi_phone_points: int = 15
    district_mismatch_points: int = 20
    quantity_limit: int = 5
    high_quantity_points: int = 20
    late_night_min_items: int = 3
    late_night_points: int = 5
    ip_multi_phone_threshold: int = 3
    ip_multi_phone_points: int = 15
    external_ratio_threshold: Decimal = Decimal("70.00")
    low_external_ratio_points: int = 25
    strict_mode: bool = False
    strict_mode_no_record_points: int = 10
    duplicate_override_points: int = 10
    low_band_max: int = 30
    medium_band_max: int = 65
    medium_value_threshold: Decimal = Decimal("10000.00")
    high_value_threshold: Decimal = Decimal("30000.00")


DEFAULT_RISK_CONFIG = RiskConfig()


@dataclass(frozen=True, slots=True)
class RiskSignalInput:
    """Pure input snapshot of all PRD 6.5 signals for risk calculation."""

    order_total: Decimal
    max_single_product_qty: int = 1
    total_item_count: int = 1
    created_at_utc: datetime = field(default_factory=utc_now)
    delivered_orders_count: int = 0
    returned_or_fake_orders_count: int = 0
    delivered_spend: Decimal = Decimal("0.00")
    is_blacklisted: bool = False
    is_whitelisted: bool = False
    trust_level: TrustLevel | None = None
    distinct_addresses_30d: int = 1
    distinct_phones_for_address: int = 1
    district_mismatch: bool = False
    distinct_phones_for_ip_24h: int = 1
    external_delivery_ratio: Decimal | None = None
    fraud_provider_failed_open: bool = False
    fraud_provider_note: str | None = None
    duplicate_override: bool = False


@dataclass(frozen=True, slots=True)
class RiskCalculationResult:
    """Deterministic risk score, band, readable reasons, and resolved trust level."""

    score: int
    band: RiskBand
    reasons: list[dict[str, Any]]
    external_ratio: Decimal | None
    trust_level: TrustLevel


def _canonical_district(name: str) -> str:
    cleaned = re.sub(r"\s+", " ", name.strip().lower())
    return _ALL_DISTRICT_TERMS.get(cleaned, cleaned)


def detect_district_mismatch(district: str, address: str) -> bool:
    """Return True if address text explicitly names a different Bangladesh district."""
    selected = _canonical_district(district)
    if not selected or not address.strip():
        return False
    for pattern, canonical in _DISTRICT_PATTERNS:
        if pattern.search(address) and canonical != selected:
            return True
    return False


def derive_trust_level(
    delivered_count: int,
    returned_or_fake_count: int,
    delivered_spend: Decimal,
    is_blacklisted: bool,
) -> TrustLevel:
    """Derive PRD 6.6 customer trust level from delivered/failed history and blacklist."""
    if is_blacklisted or returned_or_fake_count >= 2:
        return "Flagged"
    if delivered_spend >= Decimal("30000.00") or delivered_count >= 3:
        return "VIP"
    if delivered_count >= 1:
        return "Trusted"
    return "New"


def _score_to_band(score: int, config: RiskConfig) -> RiskBand:
    if score <= config.low_band_max:
        return "Low"
    if score <= config.medium_band_max:
        return "Medium"
    return "High"


def _to_dhaka(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC).astimezone(_DHAKA_TZ)
    return dt.astimezone(_DHAKA_TZ)


def _apply_value_rules(
    *,
    band: RiskBand,
    reasons: list[dict[str, Any]],
    order_total: Decimal,
    trust_level: TrustLevel,
    config: RiskConfig,
) -> tuple[RiskBand, list[dict[str, Any]]]:
    """Apply PRD 6.2 upward-only value-rule band overrides."""
    updated_reasons = list(reasons)
    resolved_band = band

    if order_total >= config.high_value_threshold:
        resolved_band = "High"
        updated_reasons.append(
            {
                "code": "value_rule_high",
                "label": "Order total is Tk 30,000 or more (forced High band)",
                "points": 0,
            }
        )
    elif order_total >= config.medium_value_threshold and trust_level not in ("Trusted", "VIP"):
        if _BAND_RANK[resolved_band] < _BAND_RANK["Medium"]:
            resolved_band = "Medium"
        updated_reasons.append(
            {
                "code": "value_rule_medium",
                "label": "Order total is Tk 10,000 or more (forced at least Medium band)",
                "points": 0,
            }
        )

    return resolved_band, updated_reasons


def calculate_risk_assessment(
    signals: RiskSignalInput,
    config: RiskConfig = DEFAULT_RISK_CONFIG,
) -> RiskCalculationResult:
    """Compute PRD 6.5 risk score, band, and readable reasons with PRD 6.2 value rules."""
    trust_level = signals.trust_level or derive_trust_level(
        delivered_count=signals.delivered_orders_count,
        returned_or_fake_count=signals.returned_or_fake_orders_count,
        delivered_spend=signals.delivered_spend,
        is_blacklisted=signals.is_blacklisted,
    )

    if signals.is_blacklisted:
        return RiskCalculationResult(
            score=100,
            band="High",
            reasons=[
                {
                    "code": "phone_blacklisted",
                    "label": "Phone is blacklisted",
                    "points": 100,
                }
            ],
            external_ratio=signals.external_delivery_ratio,
            trust_level="Flagged",
        )

    if signals.is_whitelisted and trust_level != TRUST_LEVEL_VIP:
        trust_level = cast(TrustLevel, TRUST_LEVEL_TRUSTED)

    raw_score = config.base_score
    reasons: list[dict[str, Any]] = [
        {
            "code": "base_score",
            "label": "Base risk score",
            "points": config.base_score,
        }
    ]
    if signals.is_whitelisted:
        reasons.append(
            {
                "code": "phone_whitelisted",
                "label": "Phone is whitelisted",
                "points": 0,
            }
        )

    if signals.delivered_orders_count > 0:
        delivered_pts = max(
            config.delivered_floor,
            signals.delivered_orders_count * config.delivered_order_delta,
        )
        raw_score += delivered_pts
        reasons.append(
            {
                "code": "delivered_history",
                "label": f"{signals.delivered_orders_count} earlier delivered order(s)",
                "points": delivered_pts,
            }
        )

    if signals.returned_or_fake_orders_count > 0:
        failed_pts = min(
            config.returned_or_fake_cap,
            signals.returned_or_fake_orders_count * config.returned_or_fake_delta,
        )
        raw_score += failed_pts
        reasons.append(
            {
                "code": "returned_or_fake_history",
                "label": (
                    f"{signals.returned_or_fake_orders_count} earlier returned or fake order(s)"
                ),
                "points": failed_pts,
            }
        )

    if (
        signals.delivered_orders_count == 0
        and signals.order_total >= config.medium_value_threshold
    ):
        raw_score += config.new_customer_high_value_points
        reasons.append(
            {
                "code": "new_customer_high_value",
                "label": "New customer with order total of Tk 10,000 or more",
                "points": config.new_customer_high_value_points,
            }
        )

    if signals.distinct_addresses_30d >= config.phone_multi_address_threshold:
        raw_score += config.phone_multi_address_points
        reasons.append(
            {
                "code": "phone_multi_address",
                "label": (
                    f"Phone used {signals.distinct_addresses_30d} different addresses in 30 days"
                ),
                "points": config.phone_multi_address_points,
            }
        )

    if signals.distinct_phones_for_address >= config.address_multi_phone_threshold:
        raw_score += config.address_multi_phone_points
        reasons.append(
            {
                "code": "address_multi_phone",
                "label": (
                    f"Address used by {signals.distinct_phones_for_address} different phones"
                ),
                "points": config.address_multi_phone_points,
            }
        )

    if signals.district_mismatch:
        raw_score += config.district_mismatch_points
        reasons.append(
            {
                "code": "district_mismatch",
                "label": "Address text names a different district than the selected district",
                "points": config.district_mismatch_points,
            }
        )

    if signals.max_single_product_qty >= config.quantity_limit:
        raw_score += config.high_quantity_points
        reasons.append(
            {
                "code": "high_quantity",
                "label": (
                    f"Single product quantity ({signals.max_single_product_qty}) "
                    f"is at or above limit ({config.quantity_limit})"
                ),
                "points": config.high_quantity_points,
            }
        )

    local_created = _to_dhaka(signals.created_at_utc)
    if 0 <= local_created.hour < 5 and signals.total_item_count >= config.late_night_min_items:
        raw_score += config.late_night_points
        reasons.append(
            {
                "code": "late_night_multi_item",
                "label": (
                    "Order placed between 00:00 and 05:00 (Asia/Dhaka) with 3 or more items"
                ),
                "points": config.late_night_points,
            }
        )

    if signals.distinct_phones_for_ip_24h >= config.ip_multi_phone_threshold:
        raw_score += config.ip_multi_phone_points
        reasons.append(
            {
                "code": "ip_multi_phone",
                "label": (
                    f"Same IP used by {signals.distinct_phones_for_ip_24h} "
                    "different phones in 24 hours"
                ),
                "points": config.ip_multi_phone_points,
            }
        )

    if signals.external_delivery_ratio is not None:
        if signals.external_delivery_ratio < config.external_ratio_threshold:
            raw_score += config.low_external_ratio_points
            reasons.append(
                {
                    "code": "low_external_ratio",
                    "label": (
                        f"External delivery ratio ({signals.external_delivery_ratio:.2f}%) "
                        f"below {config.external_ratio_threshold:.0f}%"
                    ),
                    "points": config.low_external_ratio_points,
                }
            )
    elif config.strict_mode and not signals.fraud_provider_failed_open:
        raw_score += config.strict_mode_no_record_points
        reasons.append(
            {
                "code": "strict_mode_no_external_record",
                "label": "No external delivery record and strict mode is enabled",
                "points": config.strict_mode_no_record_points,
            }
        )

    if signals.fraud_provider_failed_open:
        reasons.append(
            {
                "code": "fraud_provider_failed_open",
                "label": signals.fraud_provider_note or FAIL_OPEN_NOTE,
                "points": 0,
            }
        )

    if signals.duplicate_override:
        raw_score += config.duplicate_override_points
        reasons.append(
            {
                "code": "duplicate_override",
                "label": "Duplicate order override used",
                "points": config.duplicate_override_points,
            }
        )

    score = max(0, min(100, raw_score))
    initial_band = _score_to_band(score, config)
    final_band, final_reasons = _apply_value_rules(
        band=initial_band,
        reasons=reasons,
        order_total=signals.order_total,
        trust_level=trust_level,
        config=config,
    )
    return RiskCalculationResult(
        score=score,
        band=final_band,
        reasons=final_reasons,
        external_ratio=signals.external_delivery_ratio,
        trust_level=trust_level,
    )


def _config_to_dict(config: RiskConfig, fake_blacklist_threshold: int) -> dict[str, Any]:
    return {
        "base_score": config.base_score,
        "delivered_order_delta": config.delivered_order_delta,
        "delivered_floor": config.delivered_floor,
        "returned_or_fake_delta": config.returned_or_fake_delta,
        "returned_or_fake_cap": config.returned_or_fake_cap,
        "new_customer_high_value_points": config.new_customer_high_value_points,
        "phone_multi_address_threshold": config.phone_multi_address_threshold,
        "phone_multi_address_points": config.phone_multi_address_points,
        "address_multi_phone_threshold": config.address_multi_phone_threshold,
        "address_multi_phone_points": config.address_multi_phone_points,
        "district_mismatch_points": config.district_mismatch_points,
        "quantity_limit": config.quantity_limit,
        "high_quantity_points": config.high_quantity_points,
        "late_night_min_items": config.late_night_min_items,
        "late_night_points": config.late_night_points,
        "ip_multi_phone_threshold": config.ip_multi_phone_threshold,
        "ip_multi_phone_points": config.ip_multi_phone_points,
        "external_ratio_threshold": str(config.external_ratio_threshold.quantize(Decimal("0.01"))),
        "low_external_ratio_points": config.low_external_ratio_points,
        "strict_mode": config.strict_mode,
        "strict_mode_no_record_points": config.strict_mode_no_record_points,
        "duplicate_override_points": config.duplicate_override_points,
        "low_band_max": config.low_band_max,
        "medium_band_max": config.medium_band_max,
        "fake_blacklist_threshold": fake_blacklist_threshold,
    }


def _config_to_response(config: RiskConfig, fake_blacklist_threshold: int) -> RiskRulesResponse:
    return RiskRulesResponse(
        base_score=config.base_score,
        delivered_order_delta=config.delivered_order_delta,
        delivered_floor=config.delivered_floor,
        returned_or_fake_delta=config.returned_or_fake_delta,
        returned_or_fake_cap=config.returned_or_fake_cap,
        new_customer_high_value_points=config.new_customer_high_value_points,
        phone_multi_address_threshold=config.phone_multi_address_threshold,
        phone_multi_address_points=config.phone_multi_address_points,
        address_multi_phone_threshold=config.address_multi_phone_threshold,
        address_multi_phone_points=config.address_multi_phone_points,
        district_mismatch_points=config.district_mismatch_points,
        quantity_limit=config.quantity_limit,
        high_quantity_points=config.high_quantity_points,
        late_night_min_items=config.late_night_min_items,
        late_night_points=config.late_night_points,
        ip_multi_phone_threshold=config.ip_multi_phone_threshold,
        ip_multi_phone_points=config.ip_multi_phone_points,
        external_ratio_threshold=config.external_ratio_threshold.quantize(Decimal("0.01")),
        low_external_ratio_points=config.low_external_ratio_points,
        strict_mode=config.strict_mode,
        strict_mode_no_record_points=config.strict_mode_no_record_points,
        duplicate_override_points=config.duplicate_override_points,
        low_band_max=config.low_band_max,
        medium_band_max=config.medium_band_max,
        fake_blacklist_threshold=fake_blacklist_threshold,
    )


def _parse_int(data: dict[str, Any], key: str, default: int) -> int:
    raw = data.get(key)
    if isinstance(raw, bool) or raw is None:
        return default
    if isinstance(raw, int):
        return raw
    if isinstance(raw, str):
        try:
            return int(raw.strip())
        except ValueError:
            return default
    return default


def _parse_decimal(data: dict[str, Any], key: str, default: Decimal) -> Decimal:
    raw = data.get(key)
    if isinstance(raw, bool) or raw is None:
        return default
    try:
        return Decimal(str(raw)).quantize(Decimal("0.01"))
    except (InvalidOperation, ValueError):
        return default


def _parse_bool(data: dict[str, Any], key: str, default: bool) -> bool:
    raw = data.get(key)
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, str):
        lowered = raw.strip().lower()
        if lowered == "true":
            return True
        if lowered == "false":
            return False
    return default


async def load_risk_config(db: AsyncSession) -> tuple[RiskConfig, int]:
    """Load persisted risk rules from settings table, falling back cleanly to PRD 6.5 defaults."""
    setting = await setting_repository.get_setting(db, SETTING_RISK_RULES)
    if setting is None:
        return DEFAULT_RISK_CONFIG, DEFAULT_FAKE_BLACKLIST_THRESHOLD

    raw = setting.value
    data: dict[str, Any] | None = None
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                data = parsed
        except json.JSONDecodeError:
            data = None
    elif isinstance(raw, dict):
        data = raw

    if not data:
        return DEFAULT_RISK_CONFIG, DEFAULT_FAKE_BLACKLIST_THRESHOLD

    defaults = DEFAULT_RISK_CONFIG
    low_band_max = _parse_int(data, "low_band_max", defaults.low_band_max)
    medium_band_max = _parse_int(data, "medium_band_max", defaults.medium_band_max)
    if not (0 <= low_band_max < medium_band_max < 100):
        low_band_max = defaults.low_band_max
        medium_band_max = defaults.medium_band_max

    fake_threshold = max(
        1,
        _parse_int(data, "fake_blacklist_threshold", DEFAULT_FAKE_BLACKLIST_THRESHOLD),
    )

    config = RiskConfig(
        base_score=_parse_int(data, "base_score", defaults.base_score),
        delivered_order_delta=_parse_int(
            data, "delivered_order_delta", defaults.delivered_order_delta
        ),
        delivered_floor=_parse_int(data, "delivered_floor", defaults.delivered_floor),
        returned_or_fake_delta=_parse_int(
            data, "returned_or_fake_delta", defaults.returned_or_fake_delta
        ),
        returned_or_fake_cap=_parse_int(
            data, "returned_or_fake_cap", defaults.returned_or_fake_cap
        ),
        new_customer_high_value_points=_parse_int(
            data,
            "new_customer_high_value_points",
            defaults.new_customer_high_value_points,
        ),
        phone_multi_address_threshold=_parse_int(
            data,
            "phone_multi_address_threshold",
            defaults.phone_multi_address_threshold,
        ),
        phone_multi_address_points=_parse_int(
            data,
            "phone_multi_address_points",
            defaults.phone_multi_address_points,
        ),
        address_multi_phone_threshold=_parse_int(
            data,
            "address_multi_phone_threshold",
            defaults.address_multi_phone_threshold,
        ),
        address_multi_phone_points=_parse_int(
            data,
            "address_multi_phone_points",
            defaults.address_multi_phone_points,
        ),
        district_mismatch_points=_parse_int(
            data, "district_mismatch_points", defaults.district_mismatch_points
        ),
        quantity_limit=_parse_int(data, "quantity_limit", defaults.quantity_limit),
        high_quantity_points=_parse_int(
            data, "high_quantity_points", defaults.high_quantity_points
        ),
        late_night_min_items=_parse_int(
            data, "late_night_min_items", defaults.late_night_min_items
        ),
        late_night_points=_parse_int(data, "late_night_points", defaults.late_night_points),
        ip_multi_phone_threshold=_parse_int(
            data, "ip_multi_phone_threshold", defaults.ip_multi_phone_threshold
        ),
        ip_multi_phone_points=_parse_int(
            data, "ip_multi_phone_points", defaults.ip_multi_phone_points
        ),
        external_ratio_threshold=_parse_decimal(
            data, "external_ratio_threshold", defaults.external_ratio_threshold
        ),
        low_external_ratio_points=_parse_int(
            data, "low_external_ratio_points", defaults.low_external_ratio_points
        ),
        strict_mode=_parse_bool(data, "strict_mode", defaults.strict_mode),
        strict_mode_no_record_points=_parse_int(
            data,
            "strict_mode_no_record_points",
            defaults.strict_mode_no_record_points,
        ),
        duplicate_override_points=_parse_int(
            data, "duplicate_override_points", defaults.duplicate_override_points
        ),
        low_band_max=low_band_max,
        medium_band_max=medium_band_max,
        medium_value_threshold=defaults.medium_value_threshold,
        high_value_threshold=defaults.high_value_threshold,
    )
    return config, fake_threshold


async def _ensure_permission(db: AsyncSession, actor: AdminUser, permission_key: str) -> None:
    perms = frozenset(await get_admin_permissions(db, actor.role))
    if permission_key not in perms:
        raise PermissionDeniedError(f"Missing required permission: {permission_key}")


async def get_risk_rules(db: AsyncSession) -> RiskRulesResponse:
    """Return current configurable risk rules and fake-blacklist threshold."""
    config, fake_threshold = await load_risk_config(db)
    return _config_to_response(config, fake_threshold)


async def update_risk_rules(
    db: AsyncSession,
    *,
    payload: RiskRulesUpdateRequest,
    actor: AdminUser,
    ip_address: str,
) -> RiskRulesResponse:
    """Partially update risk scoring rules (Super Admin settings:manage) with audit log."""
    await _ensure_permission(db, actor, SETTINGS_MANAGE)
    fields = set(payload.model_fields_set)
    if not fields:
        raise ValidationDomainError("No risk rule fields were supplied for update.")

    try:
        current_config, current_threshold = await load_risk_config(db)
        before_snapshot = _config_to_dict(current_config, current_threshold)

        updates: dict[str, Any] = {}
        new_threshold = current_threshold
        for field_name in fields:
            val = getattr(payload, field_name)
            if val is None:
                continue
            if field_name == "fake_blacklist_threshold":
                new_threshold = int(val)
            else:
                updates[field_name] = val

        updated_config = replace(current_config, **updates)
        if not (0 <= updated_config.low_band_max < updated_config.medium_band_max < 100):
            raise ValidationDomainError(
                "Band thresholds must satisfy 0 <= low_band_max < medium_band_max < 100.",
                field_errors={
                    "low_band_max": "Must be strictly less than medium_band_max.",
                    "medium_band_max": "Must be greater than low_band_max and less than 100.",
                },
            )

        after_snapshot = _config_to_dict(updated_config, new_threshold)
        await setting_repository.upsert_setting(
            db,
            key=SETTING_RISK_RULES,
            value=json.dumps(after_snapshot, sort_keys=True),
        )
        await audit_repository.create_audit_log(
            db,
            actor_type="admin",
            actor_id=actor.id,
            action="risk.rules_updated",
            entity=f"setting:{SETTING_RISK_RULES}",
            before=before_snapshot,
            after=after_snapshot,
            ip=ip_address,
        )
        await db.commit()
    except Exception:
        await db.rollback()
        raise
    return _config_to_response(updated_config, new_threshold)


async def list_blacklist_entries(
    db: AsyncSession,
    *,
    is_whitelisted: bool,
    page: int,
    page_size: int,
    search: str | None = None,
) -> BlacklistListResponse:
    """Return paginated blacklist or whitelist entries."""
    rows, total = await blacklist_repository.list_entries(
        db,
        is_whitelisted=is_whitelisted,
        page=page,
        page_size=page_size,
        search=search,
    )
    return BlacklistListResponse(
        items=[
            BlacklistEntryResponse(
                id=entry.id,
                phone=entry.phone,
                is_whitelisted=entry.is_whitelisted,
                reason=entry.reason,
                added_by=entry.added_by,
                added_by_name=admin_name,
                created_at=entry.created_at,
                updated_at=entry.updated_at,
            )
            for entry, admin_name in rows
        ],
        total=total,
        page=page,
        page_size=page_size,
    )


async def add_blacklist_entry(
    db: AsyncSession,
    *,
    payload: BlacklistEntryCreateRequest,
    is_whitelisted: bool,
    actor: AdminUser,
    ip_address: str,
) -> BlacklistEntryResponse:
    """Add or move a phone number to the blacklist or whitelist with audit logging."""
    await _ensure_permission(db, actor, CUSTOMER_BLOCK)
    normalized_phone = normalize_bd_phone(payload.phone)
    action = "risk.whitelist_added" if is_whitelisted else "risk.blacklist_added"
    try:
        entry, previous_state = await blacklist_repository.create_or_update_entry(
            db,
            phone=normalized_phone,
            is_whitelisted=is_whitelisted,
            reason=payload.reason,
            added_by=actor.id,
        )
        await audit_repository.create_audit_log(
            db,
            actor_type="admin",
            actor_id=actor.id,
            action=action,
            entity=f"blacklist:{entry.id}",
            before=previous_state,
            after={
                "id": entry.id,
                "phone": entry.phone,
                "is_whitelisted": entry.is_whitelisted,
                "reason": entry.reason,
                "added_by": entry.added_by,
            },
            ip=ip_address,
        )
        response = BlacklistEntryResponse(
            id=entry.id,
            phone=entry.phone,
            is_whitelisted=entry.is_whitelisted,
            reason=entry.reason,
            added_by=entry.added_by,
            added_by_name=actor.name,
            created_at=entry.created_at,
            updated_at=entry.updated_at,
        )
        await db.commit()
    except Exception:
        await db.rollback()
        raise
    return response


async def remove_blacklist_entry(
    db: AsyncSession,
    *,
    entry_id: int,
    is_whitelisted: bool,
    actor: AdminUser,
    ip_address: str,
) -> None:
    """Delete a blacklist or whitelist entry with audit logging."""
    await _ensure_permission(db, actor, CUSTOMER_BLOCK)
    action = "risk.whitelist_removed" if is_whitelisted else "risk.blacklist_removed"
    label = "Whitelist" if is_whitelisted else "Blacklist"
    try:
        entry = await blacklist_repository.get_by_id(db, entry_id)
        if entry is None or entry.is_whitelisted != is_whitelisted:
            raise NotFoundError(f"{label} entry not found.")
        before_snapshot: dict[str, object] = {
            "id": entry.id,
            "phone": entry.phone,
            "is_whitelisted": entry.is_whitelisted,
            "reason": entry.reason,
            "added_by": entry.added_by,
        }
        await blacklist_repository.delete_entry(db, entry)
        await audit_repository.create_audit_log(
            db,
            actor_type="admin",
            actor_id=actor.id,
            action=action,
            entity=f"blacklist:{entry_id}",
            before=before_snapshot,
            after=None,
            ip=ip_address,
        )
        await db.commit()
    except Exception:
        await db.rollback()
        raise


async def list_flagged_orders(
    db: AsyncSession,
    *,
    band: RiskBand | None = None,
    page: int = 1,
    page_size: int = 20,
    search: str | None = None,
) -> FlaggedOrderListResponse:
    """Return paginated flagged orders (default High + Medium bands) with risk details."""
    rows, total = await blacklist_repository.list_flagged_orders(
        db,
        band=band,
        page=page,
        page_size=page_size,
        search=search,
    )
    items: list[FlaggedOrderItem] = []
    for order, assessment in rows:
        reason_items = [
            FlaggedOrderReasonItem(
                code=str(r.get("code", "")),
                label=str(r.get("label", "")),
                points=int(r.get("points", 0)),
            )
            for r in list(assessment.reasons or [])
            if isinstance(r, dict)
        ]
        items.append(
            FlaggedOrderItem(
                order_id=order.id,
                order_number=order.order_number,
                status=order.status,
                customer_name=order.name,
                phone=order.phone,
                total=order.total,
                score=assessment.score,
                band=cast(RiskBand, assessment.band),
                reasons=reason_items,
                created_at=order.created_at,
            )
        )
    return FlaggedOrderListResponse(
        items=items,
        total=total,
        page=page,
        page_size=page_size,
    )


async def list_blacklist_suggestions(db: AsyncSession) -> BlacklistSuggestionListResponse:
    """Return phones meeting or exceeding the configured Fake-order blacklist threshold."""
    _, threshold = await load_risk_config(db)
    raw_items = await blacklist_repository.list_fake_blacklist_suggestions(
        db,
        min_fake_count=threshold,
    )
    return BlacklistSuggestionListResponse(
        items=[BlacklistSuggestionItem(**item) for item in raw_items],
        threshold=threshold,
    )


def _serialize_fraud_result_for_cache(result: FraudCheckResult) -> dict[str, Any]:
    """Serialize normalized non-PII FraudCheckResult fields for DB storage."""
    checked_at = result.checked_at
    if checked_at.tzinfo is None:
        checked_at = checked_at.replace(tzinfo=UTC)
    return {
        "total_parcels": int(result.total_parcels),
        "delivered_parcels": int(result.delivered_parcels),
        "cancelled_parcels": int(result.cancelled_parcels),
        "delivery_ratio": (
            str(result.delivery_ratio.quantize(Decimal("0.01")))
            if result.delivery_ratio is not None
            else None
        ),
        "provider_name": result.provider_name,
        "checked_at": checked_at.isoformat(),
    }


def _deserialize_cached_fraud_result(
    *,
    phone: str,
    payload: dict[str, Any],
    fetched_at: datetime,
) -> FraudCheckResult:
    """Reconstruct a FraudCheckResult from a cached JSON payload."""
    raw_ratio = payload.get("delivery_ratio")
    delivery_ratio: Decimal | None = None
    if raw_ratio is not None:
        try:
            delivery_ratio = Decimal(str(raw_ratio)).quantize(Decimal("0.01"))
        except (InvalidOperation, ValueError):
            delivery_ratio = None

    raw_checked_at = payload.get("checked_at")
    checked_at = fetched_at
    if isinstance(raw_checked_at, str):
        try:
            parsed_dt = datetime.fromisoformat(raw_checked_at)
            checked_at = (
                parsed_dt if parsed_dt.tzinfo is not None else parsed_dt.replace(tzinfo=UTC)
            )
        except ValueError:
            checked_at = fetched_at

    return FraudCheckResult(
        phone=phone,
        total_parcels=int(payload.get("total_parcels", 0)),
        delivered_parcels=int(payload.get("delivered_parcels", 0)),
        cancelled_parcels=int(payload.get("cancelled_parcels", 0)),
        delivery_ratio=delivery_ratio,
        provider_name=str(payload.get("provider_name", "fraud_provider")),
        raw_payload={},
        checked_at=checked_at,
        from_cache=True,
        failed_open=False,
        note=None,
    )


async def fetch_fraud_check_with_db_cache(
    db: AsyncSession,
    *,
    phone: str,
    fraud_provider: FraudProvider | None,
    ttl_seconds: int | None = None,
    now_utc: datetime | None = None,
) -> tuple[FraudCheckResult | None, bool]:
    """Read fraud_check_cache by phone_hash, call provider on miss/expiry, fail open on error."""
    if fraud_provider is None:
        return None, False

    now = now_utc or utc_now()
    if now.tzinfo is None:
        now = now.replace(tzinfo=UTC)

    effective_ttl = (
        get_settings().FRAUD_CACHE_TTL_SECONDS if ttl_seconds is None else ttl_seconds
    )
    phone_hash = fraud_cache_repository.hash_phone_for_cache(phone)
    cached = await fraud_cache_repository.get_by_phone_hash(db, phone_hash)
    if cached is not None and effective_ttl > 0:
        cached_fetched_at = cached.fetched_at
        if cached_fetched_at.tzinfo is None:
            cached_fetched_at = cached_fetched_at.replace(tzinfo=UTC)
        if cached_fetched_at + timedelta(seconds=effective_ttl) > now:
            return (
                _deserialize_cached_fraud_result(
                    phone=phone,
                    payload=cached.result,
                    fetched_at=cached_fetched_at,
                ),
                False,
            )

    try:
        result = await fraud_provider.check_phone(phone)
    except (IntegrationError, httpx.HTTPError, TimeoutError, Exception) as exc:
        log_json_event(
            logger,
            "fraud_provider.failed_open",
            phone=mask_phone(phone),
            error_type=type(exc).__name__,
        )
        return (
            FraudCheckResult(
                phone=phone,
                total_parcels=0,
                delivered_parcels=0,
                cancelled_parcels=0,
                delivery_ratio=None,
                provider_name="fraud_provider",
                raw_payload={},
                checked_at=now,
                from_cache=False,
                failed_open=True,
                note=FAIL_OPEN_NOTE,
            ),
            False,
        )

    should_persist = not result.failed_open
    return result, should_persist


async def persist_fraud_cache_result(
    db: AsyncSession,
    *,
    phone: str,
    result: FraudCheckResult,
) -> None:
    """Persist a successful FraudCheckResult in fraud_check_cache keyed by phone_hash."""
    if result.failed_open:
        return
    fetched_at = result.checked_at
    if fetched_at.tzinfo is None:
        fetched_at = fetched_at.replace(tzinfo=UTC)
    await fraud_cache_repository.upsert_cache(
        db,
        phone_hash=fraud_cache_repository.hash_phone_for_cache(phone),
        result=_serialize_fraud_result_for_cache(result),
        fetched_at=fetched_at,
    )


async def assess_and_store_order_risk(
    db: AsyncSession,
    order: Order,
    *,
    duplicate_override: bool = False,
    is_blacklisted: bool = False,
    is_whitelisted: bool = False,
    external_delivery_ratio: Decimal | None = None,
    fraud_result: FraudCheckResult | None = None,
    config: RiskConfig | None = None,
) -> RiskAssessment:
    """Compute and store/update the single RiskAssessment row within the caller's transaction."""
    if config is None:
        resolved_config, _ = await load_risk_config(db)
    else:
        resolved_config = config
    now_utc = order.created_at or utc_now()
    if now_utc.tzinfo is None:
        now_utc = now_utc.replace(tzinfo=UTC)

    product_quantities = await risk_repository.get_order_product_quantities(db, order.id)
    max_single_product_qty = max((qty for _, qty in product_quantities), default=0)
    total_item_count = sum(qty for _, qty in product_quantities)

    delivered_count = await risk_repository.count_orders_by_phone_and_statuses(
        db,
        phone=order.phone,
        statuses=("Delivered",),
        exclude_order_id=order.id,
    )
    returned_or_fake_count = await risk_repository.count_orders_by_phone_and_statuses(
        db,
        phone=order.phone,
        statuses=("Returned", "Fake"),
        exclude_order_id=order.id,
    )
    delivered_spend = await risk_repository.sum_delivered_total_by_phone(
        db,
        phone=order.phone,
        exclude_order_id=order.id,
    )
    distinct_addresses_30d = await risk_repository.count_distinct_addresses_for_phone_since(
        db,
        phone=order.phone,
        since_utc=now_utc - timedelta(days=30),
    )
    distinct_phones_for_address = await risk_repository.count_distinct_phones_for_address_since(
        db,
        normalized_address=order.address,
    )
    distinct_phones_for_ip_24h = (
        await risk_repository.count_distinct_phones_for_ip_since(
            db,
            ip=order.ip,
            since_utc=now_utc - timedelta(hours=24),
        )
        if order.ip
        else 0
    )

    if external_delivery_ratio is not None:
        resolved_external_ratio: Decimal | None = external_delivery_ratio
    elif fraud_result is not None and not fraud_result.failed_open:
        resolved_external_ratio = fraud_result.delivery_ratio
    else:
        resolved_external_ratio = None

    fraud_failed_open = fraud_result is not None and fraud_result.failed_open
    fraud_note = fraud_result.note if fraud_failed_open and fraud_result is not None else None

    signals = RiskSignalInput(
        order_total=order.total,
        max_single_product_qty=max_single_product_qty,
        total_item_count=total_item_count,
        created_at_utc=now_utc,
        delivered_orders_count=delivered_count,
        returned_or_fake_orders_count=returned_or_fake_count,
        delivered_spend=delivered_spend,
        is_blacklisted=is_blacklisted,
        is_whitelisted=is_whitelisted,
        distinct_addresses_30d=distinct_addresses_30d,
        distinct_phones_for_address=distinct_phones_for_address,
        district_mismatch=detect_district_mismatch(order.district, order.address),
        distinct_phones_for_ip_24h=distinct_phones_for_ip_24h,
        external_delivery_ratio=resolved_external_ratio,
        fraud_provider_failed_open=fraud_failed_open,
        fraud_provider_note=fraud_note,
        duplicate_override=duplicate_override,
    )
    result = calculate_risk_assessment(signals, config=resolved_config)

    existing = await risk_repository.get_by_order_id(db, order.id, for_update=True)
    if existing is not None:
        return await risk_repository.update_assessment(
            db,
            existing,
            score=result.score,
            band=result.band,
            reasons=result.reasons,
            external_ratio=result.external_ratio,
        )
    return await risk_repository.create_assessment(
        db,
        order_id=order.id,
        score=result.score,
        band=result.band,
        reasons=result.reasons,
        external_ratio=result.external_ratio,
    )


async def reapply_value_rules_on_order_edit(
    db: AsyncSession,
    order: Order,
    *,
    is_blacklisted: bool = False,
    is_whitelisted: bool = False,
    config: RiskConfig | None = None,
) -> RiskAssessment | None:
    """Re-apply PRD 6.2 value rules to an existing RiskAssessment when order.total changes."""
    if config is None:
        resolved_config, _ = await load_risk_config(db)
    else:
        resolved_config = config
    assessment = await risk_repository.get_by_order_id(db, order.id, for_update=True)
    if assessment is None:
        return None

    delivered_count = await risk_repository.count_orders_by_phone_and_statuses(
        db,
        phone=order.phone,
        statuses=("Delivered",),
        exclude_order_id=order.id,
    )
    returned_or_fake_count = await risk_repository.count_orders_by_phone_and_statuses(
        db,
        phone=order.phone,
        statuses=("Returned", "Fake"),
        exclude_order_id=order.id,
    )
    delivered_spend = await risk_repository.sum_delivered_total_by_phone(
        db,
        phone=order.phone,
        exclude_order_id=order.id,
    )
    trust_level = derive_trust_level(
        delivered_count=delivered_count,
        returned_or_fake_count=returned_or_fake_count,
        delivered_spend=delivered_spend,
        is_blacklisted=is_blacklisted,
    )
    if is_whitelisted and not is_blacklisted and trust_level != TRUST_LEVEL_VIP:
        trust_level = cast(TrustLevel, TRUST_LEVEL_TRUSTED)

    base_reasons = [
        reason
        for reason in list(assessment.reasons)
        if reason.get("code") not in _VALUE_RULE_CODES
    ]
    base_band: RiskBand = (
        "High" if is_blacklisted else _score_to_band(assessment.score, resolved_config)
    )
    final_band, final_reasons = _apply_value_rules(
        band=base_band,
        reasons=base_reasons,
        order_total=order.total,
        trust_level=trust_level,
        config=resolved_config,
    )
    return await risk_repository.update_assessment(
        db,
        assessment,
        score=assessment.score,
        band=final_band,
        reasons=final_reasons,
        external_ratio=assessment.external_ratio,
    )


__all__ = [
    "DEFAULT_RISK_CONFIG",
    "RiskBand",
    "RiskCalculationResult",
    "RiskConfig",
    "RiskSignalInput",
    "TrustLevel",
    "add_blacklist_entry",
    "assess_and_store_order_risk",
    "calculate_risk_assessment",
    "derive_trust_level",
    "detect_district_mismatch",
    "fetch_fraud_check_with_db_cache",
    "get_risk_rules",
    "list_blacklist_entries",
    "list_blacklist_suggestions",
    "list_flagged_orders",
    "load_risk_config",
    "persist_fraud_cache_result",
    "reapply_value_rules_on_order_edit",
    "remove_blacklist_entry",
    "update_risk_rules",
]

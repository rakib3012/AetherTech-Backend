"""Risk scoring engine, value-rule band overrides, and stored assessment helpers (T17)."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Literal

from sqlalchemy.ext.asyncio import AsyncSession

from models.base import utc_now
from models.order import Order
from models.risk_assessment import RiskAssessment
from repositories import risk_repository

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
    trust_level: TrustLevel | None = None
    distinct_addresses_30d: int = 1
    distinct_phones_for_address: int = 1
    district_mismatch: bool = False
    distinct_phones_for_ip_24h: int = 1
    external_delivery_ratio: Decimal | None = None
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

    raw_score = config.base_score
    reasons: list[dict[str, Any]] = [
        {
            "code": "base_score",
            "label": "Base risk score",
            "points": config.base_score,
        }
    ]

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
    elif config.strict_mode:
        raw_score += config.strict_mode_no_record_points
        reasons.append(
            {
                "code": "strict_mode_no_external_record",
                "label": "No external delivery record and strict mode is enabled",
                "points": config.strict_mode_no_record_points,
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


async def assess_and_store_order_risk(
    db: AsyncSession,
    order: Order,
    *,
    duplicate_override: bool = False,
    is_blacklisted: bool = False,
    external_delivery_ratio: Decimal | None = None,
    config: RiskConfig | None = None,
) -> RiskAssessment:
    """Compute and store/update the single RiskAssessment row within the caller's transaction."""
    resolved_config = config or DEFAULT_RISK_CONFIG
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

    signals = RiskSignalInput(
        order_total=order.total,
        max_single_product_qty=max_single_product_qty,
        total_item_count=total_item_count,
        created_at_utc=now_utc,
        delivered_orders_count=delivered_count,
        returned_or_fake_orders_count=returned_or_fake_count,
        delivered_spend=delivered_spend,
        is_blacklisted=is_blacklisted,
        distinct_addresses_30d=distinct_addresses_30d,
        distinct_phones_for_address=distinct_phones_for_address,
        district_mismatch=detect_district_mismatch(order.district, order.address),
        distinct_phones_for_ip_24h=distinct_phones_for_ip_24h,
        external_delivery_ratio=external_delivery_ratio,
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
    config: RiskConfig | None = None,
) -> RiskAssessment | None:
    """Re-apply PRD 6.2 value rules to an existing RiskAssessment when order.total changes."""
    resolved_config = config or DEFAULT_RISK_CONFIG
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

    base_reasons = [
        reason
        for reason in list(assessment.reasons)
        if reason.get("code") not in _VALUE_RULE_CODES
    ]
    base_band = _score_to_band(assessment.score, resolved_config)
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
    "assess_and_store_order_risk",
    "calculate_risk_assessment",
    "derive_trust_level",
    "detect_district_mismatch",
    "reapply_value_rules_on_order_edit",
]

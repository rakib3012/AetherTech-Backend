"""Public product detail and server-recomputed cart validation operations."""

import re
from decimal import Decimal
from typing import Literal, cast

from sqlalchemy.ext.asyncio import AsyncSession

from core.constants import (
    DEFAULT_FREE_DELIVERY_THRESHOLD,
    SETTING_DELIVERY_RATE_DHAKA,
    SETTING_DELIVERY_RATE_OUTSIDE_DHAKA,
    SETTING_FREE_DELIVERY_THRESHOLD,
)
from core.exceptions import ConfigurationError, NotFoundError, ValidationDomainError
from models.base import utc_now
from models.product import Product
from models.product_variant import ProductVariant
from repositories import inventory_repository, setting_repository, storefront_repository
from schemas.product import ProductSeoSchema
from schemas.storefront import (
    CartValidatedItem,
    CartValidateRequest,
    CartValidateResponse,
    CartVariantOption,
    ProductFeedItem,
    ProductFeedResponse,
    PublicProductDetailResponse,
    PublicProductImage,
    PublicProductVariant,
)
from services.coupon_service import evaluate_coupon_discount
from services.inventory_service import get_available_stock_map

MONEY_ZERO = Decimal("0.00")
MONEY_QUANTUM = Decimal("0.01")
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_WHITESPACE_RE = re.compile(r"\s+")


def _build_feed_title(product: Product, variant: ProductVariant) -> str:
    if product.product_type == "variable" and variant.options:
        option_values = [
            str(val).strip()
            for val in variant.options.values()
            if val is not None and str(val).strip()
        ]
        if option_values:
            return f"{product.name} - {' / '.join(option_values)}"
    return product.name


def _build_feed_description(product: Product, title: str) -> str:
    raw = product.short_description or product.description or title
    cleaned = _WHITESPACE_RE.sub(" ", _HTML_TAG_RE.sub(" ", raw)).strip()
    return cleaned or title


def _configured_decimal(value: object, *, key: str) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, (str, int, Decimal)):
        raise ConfigurationError(f"Delivery setting '{key}' must be a decimal string.")
    try:
        result = Decimal(value)
    except (ValueError, TypeError):
        raise ConfigurationError(f"Delivery setting '{key}' is invalid.") from None
    if not result.is_finite() or result < 0:
        raise ConfigurationError(f"Delivery setting '{key}' must be non-negative.")
    return result.quantize(MONEY_QUANTUM)


async def _get_free_delivery_threshold(db: AsyncSession) -> Decimal:
    values = await setting_repository.get_settings_map(db, [SETTING_FREE_DELIVERY_THRESHOLD])
    raw = values.get(SETTING_FREE_DELIVERY_THRESHOLD, DEFAULT_FREE_DELIVERY_THRESHOLD)
    return _configured_decimal(raw, key=SETTING_FREE_DELIVERY_THRESHOLD)


async def _get_zone_delivery_rate(db: AsyncSession, zone: str) -> Decimal:
    key = (
        SETTING_DELIVERY_RATE_DHAKA
        if zone == "dhaka"
        else SETTING_DELIVERY_RATE_OUTSIDE_DHAKA
    )
    values = await setting_repository.get_settings_map(db, [key])
    if key not in values:
        raise ConfigurationError(f"Delivery setting '{key}' is not configured.")
    return _configured_decimal(values[key], key=key)


async def get_public_product_detail(
    db: AsyncSession,
    *,
    slug: str,
) -> PublicProductDetailResponse:
    """Return a public product detail response without administrative fields."""
    product = await storefront_repository.get_active_product_by_slug(db, slug)
    if product is None or not product.variants:
        raise NotFoundError("Product not found.")

    active_variants = [variant for variant in product.variants if variant.is_active]
    if not active_variants:
        raise NotFoundError("Product not found.")
    tracked_ids = [variant.id for variant in active_variants if variant.track_stock]
    available_by_variant = await get_available_stock_map(db, tracked_ids)
    seo = ProductSeoSchema.model_validate(product.seo) if product.seo else None
    return PublicProductDetailResponse(
        id=product.id,
        name=product.name,
        slug=product.slug,
        product_type=cast(Literal["single", "variable"], product.product_type),
        category_name=product.category.name,
        brand_name=product.brand.name if product.brand is not None else None,
        price=product.price,
        offer_price=product.offer_price,
        short_description=product.short_description,
        description=product.description,
        specs=product.specs,
        warranty_type=product.warranty_type,
        warranty_months=product.warranty_months,
        delivery_charge=product.delivery_charge,
        always_charge_delivery=product.always_charge_delivery,
        free_delivery=product.free_delivery,
        seo=seo,
        images=[
            PublicProductImage(url=image.url, position=image.position)
            for image in product.images
        ],
        variants=[
            PublicProductVariant(
                id=variant.id,
                sku=variant.sku,
                options=dict(variant.options),
                price=variant.price,
                available_stock=(
                    available_by_variant.get(variant.id) if variant.track_stock else None
                ),
            )
            for variant in active_variants
        ],
    )


async def validate_cart(
    db: AsyncSession,
    *,
    payload: CartValidateRequest,
) -> CartValidateResponse:
    """Reprice cart variants, enforce available stock and compute delivery server-side."""
    requested_ids = [item.variant_id for item in payload.items]
    if len(set(requested_ids)) != len(requested_ids):
        raise ValidationDomainError(
            "Each variant may appear only once in the cart.",
            field_errors={"items": "Combine quantities for duplicate variants."},
        )

    variants = await storefront_repository.get_active_cart_variants(db, requested_ids)
    variant_by_id = {variant.id: variant for variant in variants}
    if len(variant_by_id) != len(requested_ids):
        raise ValidationDomainError(
            "One or more cart variants are unavailable.",
            field_errors={"items": "Remove unavailable products and try again."},
        )

    product_ids = sorted({variant.product_id for variant in variants})
    sibling_variants = await storefront_repository.get_active_variants_by_product_ids(
        db,
        product_ids,
    )
    variants_by_product: dict[int, list[ProductVariant]] = {}
    for sibling in sibling_variants:
        variants_by_product.setdefault(sibling.product_id, []).append(sibling)

    tracked_ids = sorted(
        {
            item_variant.id
            for item_variant in (*variants, *sibling_variants)
            if item_variant.track_stock
        }
    )
    reserved_by_variant = await inventory_repository.get_active_reserved_qty_map(
        db,
        tracked_ids,
    )
    requested_by_id = {item.variant_id: item.quantity for item in payload.items}

    response_items: list[CartValidatedItem] = []
    subtotal = MONEY_ZERO
    discount = MONEY_ZERO
    qualifying_subtotal = MONEY_ZERO
    needs_zone_rate = False

    for variant_id in requested_ids:
        variant = variant_by_id[variant_id]
        product: Product = variant.product
        quantity = requested_by_id[variant_id]
        available = (
            max(0, variant.stock - reserved_by_variant.get(variant.id, 0))
            if variant.track_stock
            else None
        )
        if available is not None and quantity > available:
            raise ValidationDomainError(
                "Requested quantity exceeds available stock.",
                field_errors={
                    "items": (
                        f"Variant {variant_id} has {available} available; "
                        f"{quantity} requested."
                    )
                },
            )

        original_unit_price = variant.price.quantize(MONEY_QUANTUM)
        unit_price = original_unit_price
        if product.offer_price is not None and product.offer_price < unit_price:
            unit_price = product.offer_price.quantize(MONEY_QUANTUM)
        line_subtotal = original_unit_price * quantity
        line_discount = (original_unit_price - unit_price) * quantity
        line_total = line_subtotal - line_discount
        subtotal += line_subtotal
        discount += line_discount
        if not product.always_charge_delivery:
            qualifying_subtotal += line_total

        image_url = product.images[0].url if product.images else None
        available_variants: list[CartVariantOption] = []
        for sibling in variants_by_product.get(product.id, []):
            if sibling.track_stock:
                tracked_available = max(
                    0, sibling.stock - reserved_by_variant.get(sibling.id, 0)
                )
                sibling_available: int | None = tracked_available
                sibling_in_stock = tracked_available > 0
            else:
                sibling_available = None
                sibling_in_stock = True
            available_variants.append(
                CartVariantOption(
                    variant_id=sibling.id,
                    sku=sibling.sku,
                    options=dict(sibling.options),
                    in_stock=sibling_in_stock,
                    available_stock=sibling_available,
                )
            )

        response_items.append(
            CartValidatedItem(
                variant_id=variant.id,
                product_id=product.id,
                product_name=product.name,
                sku=variant.sku,
                options=dict(variant.options),
                quantity=quantity,
                original_unit_price=original_unit_price,
                unit_price=unit_price,
                line_subtotal=line_subtotal,
                line_discount=line_discount,
                line_total=line_total,
                available_stock=available,
                image_url=image_url,
                available_variants=available_variants,
            )
        )

    threshold = await _get_free_delivery_threshold(db)
    threshold_reached = qualifying_subtotal >= threshold
    for variant in variants:
        product = variant.product
        if product.free_delivery or (threshold_reached and not product.always_charge_delivery):
            continue
        if product.delivery_charge is None:
            needs_zone_rate = True
            break
    zone_rate = (
        await _get_zone_delivery_rate(db, payload.delivery_zone) if needs_zone_rate else None
    )

    charge_candidates: list[tuple[Decimal, str]] = []
    for variant in variants:
        product = variant.product
        if product.free_delivery:
            continue
        if threshold_reached and not product.always_charge_delivery:
            continue
        if product.delivery_charge is not None:
            charge_candidates.append((product.delivery_charge, "product_rate"))
        elif zone_rate is not None:
            charge_candidates.append((zone_rate, "zone_rate"))

    if charge_candidates:
        delivery_charge, raw_reason = max(
            charge_candidates,
            key=lambda charge: (charge[0], charge[1] == "product_rate"),
        )
        delivery_reason = cast(Literal["zone_rate", "product_rate", "free"], raw_reason)
        if delivery_charge == MONEY_ZERO:
            delivery_reason = "free"
    else:
        delivery_charge, delivery_reason = MONEY_ZERO, "free"

    coupon_code_applied: str | None = None
    coupon_discount = MONEY_ZERO
    if payload.coupon_code is not None:
        subtotal_after_offers = (subtotal - discount).quantize(MONEY_QUANTUM)
        coupon, coupon_discount = await evaluate_coupon_discount(
            db,
            code=payload.coupon_code,
            subtotal_after_offers=subtotal_after_offers,
            for_update=False,
        )
        coupon_code_applied = coupon.code
        discount = min(subtotal, discount + coupon_discount).quantize(MONEY_QUANTUM)

    return CartValidateResponse(
        items=response_items,
        subtotal=subtotal.quantize(MONEY_QUANTUM),
        discount=discount.quantize(MONEY_QUANTUM),
        coupon_code=coupon_code_applied,
        coupon_discount=coupon_discount.quantize(MONEY_QUANTUM),
        delivery_charge=delivery_charge.quantize(MONEY_QUANTUM),
        delivery_reason=delivery_reason,
        total=max(MONEY_ZERO, subtotal - discount + delivery_charge).quantize(MONEY_QUANTUM),
        free_delivery_threshold=threshold,
        qualifying_subtotal=qualifying_subtotal.quantize(MONEY_QUANTUM),
        amount_to_free_delivery=max(MONEY_ZERO, threshold - qualifying_subtotal).quantize(
            MONEY_QUANTUM
        ),
    )


async def get_public_product_feed(db: AsyncSession) -> ProductFeedResponse:
    """Return active product variants with live price, offer price, and stock availability."""
    products = await storefront_repository.list_active_feed_products(db)
    tracked_variant_ids = [
        variant.id
        for product in products
        for variant in product.variants
        if variant.is_active and variant.track_stock
    ]
    reserved_by_variant = await inventory_repository.get_active_reserved_qty_map(
        db,
        tracked_variant_ids,
    )

    items: list[ProductFeedItem] = []
    for product in products:
        active_variants = [variant for variant in product.variants if variant.is_active]
        if not active_variants:
            continue
        image_url = product.images[0].url if product.images else None
        brand_name = product.brand.name if product.brand is not None else None
        category_name = product.category.name if product.category is not None else None

        for variant in active_variants:
            title = _build_feed_title(product, variant)
            description = _build_feed_description(product, title)
            regular_price = variant.price.quantize(MONEY_QUANTUM)
            offer_price: Decimal | None = None
            if product.offer_price is not None:
                candidate_offer = product.offer_price.quantize(MONEY_QUANTUM)
                if candidate_offer < regular_price:
                    offer_price = candidate_offer

            if variant.track_stock:
                reserved_qty = reserved_by_variant.get(variant.id, 0)
                available_stock = max(0, variant.stock - reserved_qty)
                availability: Literal["in_stock", "out_of_stock"] = (
                    "in_stock" if available_stock > 0 else "out_of_stock"
                )
            else:
                available_stock = max(0, variant.stock)
                availability = "in_stock"

            items.append(
                ProductFeedItem(
                    sku=variant.sku,
                    product_id=product.id,
                    variant_id=variant.id,
                    product_slug=product.slug,
                    title=title,
                    description=description,
                    brand_name=brand_name,
                    category_name=category_name,
                    image_url=image_url,
                    price=regular_price,
                    offer_price=offer_price,
                    currency="BDT",
                    availability=availability,
                    available_stock=available_stock,
                )
            )

    return ProductFeedResponse(items=items, generated_at=utc_now())

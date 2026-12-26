"""Async repository for CMS (banners, pages, FAQs), reviews, and contact messages."""

from __future__ import annotations

from typing import Any

from sqlalchemy import ColumnElement, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from models.banner import Banner
from models.category import Category
from models.contact_message import ContactMessage
from models.faq import Faq
from models.order import Order
from models.page import Page
from models.product import Product
from models.review import Review

# ---------------------------------------------------------------------------
# Banners
# ---------------------------------------------------------------------------


async def list_banners(
    db: AsyncSession,
    *,
    page: int,
    page_size: int,
    placement: str | None = None,
    is_active: bool | None = None,
) -> tuple[list[Banner], int]:
    """Return paginated banners for admin management."""
    filters = []
    if placement is not None:
        filters.append(Banner.placement == placement)
    if is_active is not None:
        filters.append(Banner.is_active.is_(is_active))

    count_stmt = select(func.count(Banner.id))
    items_stmt = select(Banner).order_by(Banner.sort_order.asc(), Banner.id.asc())
    if filters:
        count_stmt = count_stmt.where(*filters)
        items_stmt = items_stmt.where(*filters)

    total = int((await db.scalar(count_stmt)) or 0)
    offset = (page - 1) * page_size
    result = await db.execute(items_stmt.offset(offset).limit(page_size))
    return list(result.scalars().all()), total


async def list_active_banners(
    db: AsyncSession,
    *,
    placement: str | None = None,
) -> list[Banner]:
    """Return active banners ordered by sort_order, id."""
    stmt = (
        select(Banner)
        .where(Banner.is_active.is_(True))
        .order_by(Banner.sort_order.asc(), Banner.id.asc())
    )
    if placement is not None:
        stmt = stmt.where(Banner.placement == placement)
    result = await db.execute(stmt)
    return list(result.scalars().all())


async def get_banner_by_id(db: AsyncSession, banner_id: int) -> Banner | None:
    """Fetch a banner by primary key."""
    return await db.scalar(select(Banner).where(Banner.id == banner_id))


async def create_banner(
    db: AsyncSession,
    *,
    title: str,
    subtitle: str | None,
    image_url: str,
    link_url: str | None,
    placement: str,
    sort_order: int,
    is_active: bool,
) -> Banner:
    """Insert a banner and flush."""
    banner = Banner(
        title=title,
        subtitle=subtitle,
        image_url=image_url,
        link_url=link_url,
        placement=placement,
        sort_order=sort_order,
        is_active=is_active,
    )
    db.add(banner)
    await db.flush()
    return banner


async def delete_banner(db: AsyncSession, banner: Banner) -> None:
    """Delete a banner row."""
    await db.delete(banner)
    await db.flush()


# ---------------------------------------------------------------------------
# Pages
# ---------------------------------------------------------------------------


async def list_pages(
    db: AsyncSession,
    *,
    page: int,
    page_size: int,
    is_active: bool | None = None,
) -> tuple[list[Page], int]:
    """Return paginated static CMS pages."""
    filters = []
    if is_active is not None:
        filters.append(Page.is_active.is_(is_active))

    count_stmt = select(func.count(Page.id))
    items_stmt = select(Page).order_by(Page.slug.asc(), Page.id.asc())
    if filters:
        count_stmt = count_stmt.where(*filters)
        items_stmt = items_stmt.where(*filters)

    total = int((await db.scalar(count_stmt)) or 0)
    offset = (page - 1) * page_size
    result = await db.execute(items_stmt.offset(offset).limit(page_size))
    return list(result.scalars().all()), total


async def get_page_by_slug(
    db: AsyncSession,
    slug: str,
    *,
    active_only: bool = False,
) -> Page | None:
    """Fetch a static CMS page by slug."""
    stmt = select(Page).where(Page.slug == slug)
    if active_only:
        stmt = stmt.where(Page.is_active.is_(True))
    return await db.scalar(stmt)


async def create_page(
    db: AsyncSession,
    *,
    slug: str,
    title: str,
    content: str,
    seo: dict[str, Any] | None,
    is_active: bool,
) -> Page:
    """Insert a static CMS page and flush."""
    page_obj = Page(
        slug=slug,
        title=title,
        content=content,
        seo=seo,
        is_active=is_active,
    )
    db.add(page_obj)
    await db.flush()
    return page_obj


# ---------------------------------------------------------------------------
# FAQs
# ---------------------------------------------------------------------------


async def list_faqs(
    db: AsyncSession,
    *,
    page: int,
    page_size: int,
    category: str | None = None,
    is_active: bool | None = None,
) -> tuple[list[Faq], int]:
    """Return paginated FAQs for admin management."""
    filters = []
    if category is not None:
        filters.append(Faq.category == category)
    if is_active is not None:
        filters.append(Faq.is_active.is_(is_active))

    count_stmt = select(func.count(Faq.id))
    items_stmt = select(Faq).order_by(Faq.sort_order.asc(), Faq.id.asc())
    if filters:
        count_stmt = count_stmt.where(*filters)
        items_stmt = items_stmt.where(*filters)

    total = int((await db.scalar(count_stmt)) or 0)
    offset = (page - 1) * page_size
    result = await db.execute(items_stmt.offset(offset).limit(page_size))
    return list(result.scalars().all()), total


async def list_active_faqs(
    db: AsyncSession,
    *,
    category: str | None = None,
) -> list[Faq]:
    """Return active FAQs ordered by sort_order, id."""
    stmt = (
        select(Faq)
        .where(Faq.is_active.is_(True))
        .order_by(Faq.sort_order.asc(), Faq.id.asc())
    )
    if category is not None:
        stmt = stmt.where(Faq.category == category)
    result = await db.execute(stmt)
    return list(result.scalars().all())


async def get_faq_by_id(db: AsyncSession, faq_id: int) -> Faq | None:
    """Fetch an FAQ by primary key."""
    return await db.scalar(select(Faq).where(Faq.id == faq_id))


async def create_faq(
    db: AsyncSession,
    *,
    question: str,
    answer: str,
    category: str | None,
    sort_order: int,
    is_active: bool,
) -> Faq:
    """Insert an FAQ entry and flush."""
    faq = Faq(
        question=question,
        answer=answer,
        category=category,
        sort_order=sort_order,
        is_active=is_active,
    )
    db.add(faq)
    await db.flush()
    return faq


async def delete_faq(db: AsyncSession, faq: Faq) -> None:
    """Delete an FAQ row."""
    await db.delete(faq)
    await db.flush()


# ---------------------------------------------------------------------------
# Reviews
# ---------------------------------------------------------------------------


async def get_active_product_by_id(db: AsyncSession, product_id: int) -> Product | None:
    """Fetch a non-deleted product by ID."""
    stmt = select(Product).where(Product.id == product_id, Product.deleted_at.is_(None))
    return await db.scalar(stmt)


async def get_order_by_id(db: AsyncSession, order_id: int) -> Order | None:
    """Fetch a non-deleted order by ID."""
    stmt = select(Order).where(Order.id == order_id, Order.deleted_at.is_(None))
    return await db.scalar(stmt)


async def list_admin_reviews(
    db: AsyncSession,
    *,
    page: int,
    page_size: int,
    product_id: int | None = None,
    is_active: bool | None = None,
) -> tuple[list[Review], int]:
    """Return paginated reviews with eagerly loaded product and order."""
    filters = []
    if product_id is not None:
        filters.append(Review.product_id == product_id)
    if is_active is not None:
        filters.append(Review.is_active.is_(is_active))

    count_stmt = select(func.count(Review.id))
    items_stmt = (
        select(Review)
        .options(
            selectinload(Review.product),
            selectinload(Review.order),
        )
        .order_by(Review.id.desc())
    )
    if filters:
        count_stmt = count_stmt.where(*filters)
        items_stmt = items_stmt.where(*filters)

    total = int((await db.scalar(count_stmt)) or 0)
    offset = (page - 1) * page_size
    result = await db.execute(items_stmt.offset(offset).limit(page_size))
    return list(result.scalars().all()), total


async def get_review_by_id(db: AsyncSession, review_id: int) -> Review | None:
    """Fetch a review with eagerly loaded product and order."""
    stmt = (
        select(Review)
        .options(
            selectinload(Review.product),
            selectinload(Review.order),
        )
        .where(Review.id == review_id)
    )
    return await db.scalar(stmt)


async def create_review(
    db: AsyncSession,
    *,
    product_id: int,
    name: str,
    rating: int,
    text: str,
    order_id: int | None,
    is_active: bool,
) -> Review:
    """Insert a review and return it with product and order eagerly loaded."""
    review = Review(
        product_id=product_id,
        name=name,
        rating=rating,
        text=text,
        order_id=order_id,
        is_active=is_active,
    )
    db.add(review)
    await db.flush()
    loaded = await get_review_by_id(db, review.id)
    assert loaded is not None
    return loaded


async def delete_review(db: AsyncSession, review: Review) -> None:
    """Delete a review row."""
    await db.delete(review)
    await db.flush()


async def list_public_reviews(
    db: AsyncSession,
    *,
    page: int,
    page_size: int,
    category_id: int | None = None,
    product_id: int | None = None,
) -> tuple[list[Review], int, float, int, list[tuple[int, str, str, int]]]:
    """Return active public reviews, filtered count, overall summary, and category counts."""
    base_filters: list[ColumnElement[bool]] = [
        Review.is_active.is_(True),
        Product.is_active.is_(True),
        Product.deleted_at.is_(None),
    ]
    filtered = list(base_filters)
    if category_id is not None:
        filtered.append(Product.category_id == category_id)
    if product_id is not None:
        filtered.append(Review.product_id == product_id)

    total = int(
        (
            await db.scalar(
                select(func.count(Review.id))
                .join(Product, Product.id == Review.product_id)
                .where(*filtered)
            )
        )
        or 0
    )

    offset = (page - 1) * page_size
    items_result = await db.execute(
        select(Review)
        .join(Product, Product.id == Review.product_id)
        .options(
            selectinload(Review.product),
            selectinload(Review.order),
        )
        .where(*filtered)
        .order_by(Review.created_at.desc(), Review.id.desc())
        .offset(offset)
        .limit(page_size)
    )
    items = list(items_result.scalars().all())

    summary_row = (
        await db.execute(
            select(
                func.coalesce(func.avg(Review.rating), 0.0),
                func.count(Review.id),
            )
            .join(Product, Product.id == Review.product_id)
            .where(*base_filters)
        )
    ).one()
    avg_rating = round(float(summary_row[0] or 0.0), 2)
    total_reviews = int(summary_row[1] or 0)

    cat_rows = (
        await db.execute(
            select(
                Category.id,
                Category.name,
                Category.slug,
                func.count(Review.id),
            )
            .join(Product, Product.category_id == Category.id)
            .join(Review, Review.product_id == Product.id)
            .where(*base_filters)
            .group_by(Category.id, Category.name, Category.slug)
            .order_by(Category.name.asc())
        )
    ).all()
    categories = [(int(r[0]), str(r[1]), str(r[2]), int(r[3])) for r in cat_rows]

    return items, total, avg_rating, total_reviews, categories


# ---------------------------------------------------------------------------
# Contact Messages
# ---------------------------------------------------------------------------


async def create_contact_message(
    db: AsyncSession,
    *,
    name: str,
    phone: str,
    message: str,
) -> ContactMessage:
    """Insert a public contact form submission."""
    entry = ContactMessage(
        name=name,
        phone=phone,
        message=message,
        status="new",
    )
    db.add(entry)
    await db.flush()
    return entry

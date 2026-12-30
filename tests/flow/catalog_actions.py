"""What the merchant and our staff do with a shop's products, for the serial and the
concurrent runs of the sync (docs/design-storefront.md §10)."""

import random
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import datetime

from postgresql_kit.connection import transaction
from postgresql_kit.rows import (
    all_values,
    maybe_value,
)

from mor.audit import Actor, ActorKind
from mor.catalog.classifying import (
    ChangedSince,
    Classified,
    classify_product,
    product_codes_in_force,
    shown_as,
)
from mor.catalog.store import merchant_of_product, products_of
from mor.catalog.suggestions import suggestions_in_force
from mor.db.connect import Connection
from mor.ids import (
    ActorId,
    BrandColor,
    HsCode,
    MerchantSku,
    ProductId,
    ShopDomain,
    ShopProductId,
    ShopVariantId,
)
from mor.shops.port import ShopBrand
from tests.shops.catalog import Goods, Size, name_of


STAFF = Actor(ActorKind.STAFF, ActorId("test"))
# Few of each, so that products meet: a SKU given twice, or moved to another.
PRODUCTS = (
    ShopProductId("p-1"),
    ShopProductId("p-2"),
    ShopProductId("p-3"),
    ShopProductId("p-4"),
)
SKUS = (MerchantSku("A"), MerchantSku("B"), MerchantSku("C"))
# Of one good that several products of a shop list, from one pool.
LISTED = MerchantSku("LISTED")
CODES = (HsCode("620449"), HsCode("610910"), HsCode("420222"))
OWN_CODES = ("6204.49", "610910", None)
MOST_SIZES = 3


def new_stock(picks: random.Random) -> int | None:
    """None: the shop does not count it."""
    return picks.choice((-1, 0, 1, 2, 3, None))


def new_goods(platform_product_id: ShopProductId, picks: random.Random) -> Goods:
    """The product's next version, all of it drawn anew."""
    sizes: list[Size] = []
    # Some of its variants share a count, or two, beside others with their own.
    shared = {"a": new_stock(picks), "b": new_stock(picks)}
    shares = picks.random() < 0.5
    for name in picks.sample(range(MOST_SIZES), picks.randint(0, MOST_SIZES)):
        pool = picks.choice((None, "a", "a", "b")) if shares else None
        sizes.append(
            Size(
                platform_variant_id=ShopVariantId(f"{platform_product_id}-{name}"),
                sku=picks.choice((*SKUS, None)),
                pool=pool,
                stock=new_stock(picks) if pool is None else shared[pool],
                price_minor=picks.choice((890_000, 1_200_000)),
                hs_code=picks.choice(OWN_CODES),
            )
        )
    if picks.random() < 0.4:
        sizes.append(_one_listing(platform_product_id, picks))
    drawn = Goods(
        platform_product_id=platform_product_id,
        title=picks.choice(("Linen shirt", "Shirt")),
        description=picks.choice(("<p>Woven.</p>", "", "<ul><li>Wash cold</li></ul>")),
        active=picks.random() < 0.8,
        sizes=tuple(sizes),
    )
    if len(sizes) < 2 or picks.random() >= 0.15:
        return drawn
    # Two of its variants are the same choice, each with its own price and stock.
    sizes[1] = replace(sizes[1], called=name_of(sizes[0]))
    return replace(drawn, sizes=tuple(sizes))


def _one_listing(platform_product_id: ShopProductId, picks: random.Random) -> Size:
    """Mostly as the other products list the good, and now and then under a SKU that
    other goods have, or counted apart from them."""
    return Size(
        platform_variant_id=ShopVariantId(f"{platform_product_id}-listed"),
        sku=picks.choice((LISTED, LISTED, LISTED, LISTED, SKUS[0])),
        pool=picks.choice((LISTED, LISTED, LISTED, LISTED, LISTED, None)),
        across=True,
        stock=new_stock(picks),
        price_minor=picks.choice((890_000, 1_200_000)),
        hs_code=picks.choice(OWN_CODES),
    )


@dataclass(frozen=True)
class InShop:
    """What the shop has now, by id."""

    products: Sequence[ShopProductId]
    variants: Sequence[ShopVariantId]


async def shop_has(conn: Connection, shop: ShopDomain) -> InShop:
    products = await all_values(
        conn,
        """
        SELECT product FROM fake_vendor.shop_fake_product
        WHERE shop = %(shop)s ORDER BY product, flavour, app, shop
        """,
        {"shop": shop},
        str,
    )
    variants = await all_values(
        conn,
        """
        SELECT variant FROM fake_vendor.shop_fake_variant
        WHERE shop = %(shop)s ORDER BY variant, flavour, app, shop
        """,
        {"shop": shop},
        str,
    )
    return InShop(
        [ShopProductId(each) for each in products],
        [ShopVariantId(each) for each in variants],
    )


# How a shop may look: its logo, and its color.
BRANDS: tuple[ShopBrand, ...] = (
    ShopBrand(None, None),
    ShopBrand(None, BrandColor("#1d5fd1")),
    ShopBrand("https://shop.example/logo.png", None),
    ShopBrand("https://shop.example/new-logo.png", BrandColor("#ffcc00")),
)


async def known_products(conn: Connection) -> list[ProductId]:
    """That a person can open."""
    found = await all_values(
        conn,
        "SELECT id FROM product WHERE state <> 'removed' ORDER BY id",
        {},
        uuid.UUID,
    )
    return [ProductId(each) for each in found]


async def product_in(
    conn: Connection, shop: ShopDomain, platform_product_id: ShopProductId
) -> ProductId | None:
    found = await maybe_value(
        conn,
        """
        SELECT s.id FROM shop_product s JOIN shop_connection c ON c.id = s.connection_id
        WHERE c.shop_domain = %(shop)s AND s.platform_product_id = %(product)s
        ORDER BY s.id, c.id LIMIT 1
        """,
        {"shop": shop, "product": platform_product_id},
        uuid.UUID,
    )
    return None if found is None else ProductId(found)


async def shown_now(conn: Connection, product_id: ProductId) -> str | None:
    """What the product's page shows a person, to be sent back with the code."""
    merchant_id = await merchant_of_product(conn, product_id)
    if merchant_id is None:
        return None
    for product in await products_of(conn, merchant_id):
        if product.id == product_id:
            suggested = await suggestions_in_force(conn, merchant_id)
            codes = await product_codes_in_force(conn, merchant_id)
            return shown_as(
                product, suggested.get(product_id, []), codes.get(product_id)
            )
    return None


async def classify(
    conn: Connection,
    product_id: ProductId,
    hs_code: HsCode,
    shown: str,
    now: datetime,
    rng: random.Random,
) -> Classified | ChangedSince | None:
    """None: removed since."""
    async with transaction(conn):
        merchant_id = await merchant_of_product(conn, product_id)
        if merchant_id is None:
            return None
        return await classify_product(
            conn, merchant_id, product_id, hs_code, shown, STAFF, now, rng
        )

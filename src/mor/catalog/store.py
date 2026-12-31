"""Products and variants in the database (docs/design-storefront.md §3). Persistence
functions take the connection first and never commit."""

import random
import uuid
from dataclasses import dataclass
from datetime import datetime

from postgresql_kit.rows import fetch_all, has_row, maybe_value

from mor.audit import Actor
from mor.catalog.records import (
    HandmadeVariant,
    Product,
    ProductDetails,
    ProductState,
    ProductText,
    StockPool,
    Variant,
    VariantDetails,
)
from mor.db.connect import Connection
from mor.ids import (
    CountryCode,
    HsCode,
    LanguageCode,
    MakerId,
    MerchantId,
    MerchantSku,
    ProductId,
    ShopConnectionId,
    ShopVariantId,
    StockPoolId,
    VariantId,
    new_uuid7,
)
from mor.money.amount import Money
from mor.money.currency import Currency


async def create_product(
    conn: Connection,
    merchant_id: MerchantId,
    details: ProductDetails,
    variants: tuple[HandmadeVariant, ...],
    actor: Actor,
    now: datetime,
    rng: random.Random,
) -> Product:
    product_id = ProductId(new_uuid7(now, rng))
    await conn.execute(
        """
        INSERT INTO product
          (id, merchant_id, state, product_type, material,
           origin_country, weight_g, maker_id, option_names, image_urls,
           created_at, actor_kind, actor_id)
        VALUES
          (%(id)s, %(merchant)s, %(state)s, %(product_type)s, %(material)s,
           %(origin)s, %(weight_g)s, %(maker)s, %(option_names)s,
           %(image_urls)s, %(now)s, %(actor_kind)s, %(actor_id)s)
        """,
        {
            "id": product_id,
            "merchant": merchant_id,
            "state": details.state,
            "product_type": details.product_type,
            "material": details.material,
            "origin": details.origin_country,
            "weight_g": details.weight_g,
            "maker": details.maker_id,
            "option_names": list(details.option_names),
            "image_urls": list(details.image_urls),
            "now": now,
            "actor_kind": actor.kind.value,
            "actor_id": actor.id,
        },
    )
    for text in details.texts:
        await insert_text(conn, product_id, text)
    pools: list[StockPool] = []
    stored: list[Variant] = []
    for position, handmade in enumerate(variants):
        pool = StockPool(StockPoolId(new_uuid7(now, rng)), handmade.stock)
        await conn.execute(
            "INSERT INTO stock_pool (id, quantity) VALUES (%(id)s, %(quantity)s)",
            {"id": pool.id, "quantity": pool.quantity},
        )
        pools.append(pool)
        variant = Variant(VariantId(new_uuid7(now, rng)), pool.id, handmade.details)
        await insert_variant(conn, product_id, position, variant, None, None)
        stored.append(variant)
    return Product(
        id=product_id,
        merchant_id=merchant_id,
        connection_id=None,
        details=details,
        pools=tuple(pools),
        variants=tuple(stored),
    )


async def insert_variant(
    conn: Connection,
    product_id: ProductId,
    position: int,
    variant: Variant,
    connection_id: ShopConnectionId | None,
    platform_variant_id: ShopVariantId | None,
) -> None:
    """The last two are both given, or both None for one made by hand."""
    details = variant.details
    await conn.execute(
        """
        INSERT INTO variant
          (id, product_id, connection_id, platform_variant_id, stock_pool_id,
           position, option_values, merchant_sku, price_minor, currency, weight_g,
           origin_country, merchant_hs_code)
        VALUES
          (%(id)s, %(product)s, %(connection)s, %(platform_id)s, %(pool)s,
           %(position)s, %(option_values)s, %(sku)s, %(price_minor)s, %(currency)s,
           %(weight_g)s, %(origin)s, %(merchant_hs_code)s)
        """,
        {
            "id": variant.id,
            "product": product_id,
            "connection": connection_id,
            "platform_id": platform_variant_id,
            "pool": variant.stock_pool_id,
            "position": position,
            "option_values": list(details.option_values),
            "sku": details.merchant_sku,
            "price_minor": details.price.amount_minor,
            "currency": details.price.currency,
            "weight_g": details.weight_g,
            "origin": details.origin_country,
            "merchant_hs_code": details.merchant_hs_code,
        },
    )


async def insert_text(
    conn: Connection, product_id: ProductId, text: ProductText
) -> None:
    await conn.execute(
        """
        INSERT INTO product_text (product_id, language, title, description)
        VALUES (%(product)s, %(language)s, %(title)s, %(description)s)
        """,
        {
            "product": product_id,
            "language": text.language,
            "title": text.title,
            "description": text.description,
        },
    )


async def lock_product(conn: Connection, product_id: ProductId) -> bool:
    """The product's row lock, to the end of the transaction. Whoever changes the
    product, its texts or its variants takes it, so what a decision is made from
    stands still. After the merchant's lock, where a step takes both. False if there
    is no such product.

    `FOR NO KEY UPDATE`: an insert that names the product need not wait. Only its shop's
    deletion deletes it, which takes `FOR UPDATE` (`mor.catalog.forgetting`)."""
    return await has_row(
        conn,
        "SELECT 1 FROM product WHERE id = %(product)s FOR NO KEY UPDATE",
        {"product": product_id},
    )


async def merchant_of_product(
    conn: Connection, product_id: ProductId
) -> MerchantId | None:
    """None for one that its shop removed, too."""
    found = await maybe_value(
        conn,
        """
        SELECT merchant_id FROM product
        WHERE id = %(product)s AND state <> 'removed'
        """,
        {"product": product_id},
        uuid.UUID,
    )
    return None if found is None else MerchantId(found)


@dataclass(frozen=True, kw_only=True)
class _ProductRow:
    id: ProductId
    connection_id: ShopConnectionId | None
    state: ProductState
    product_type: str | None
    material: str | None
    origin_country: CountryCode | None
    weight_g: int | None
    maker_id: MakerId | None
    option_names: list[str]
    image_urls: list[str]


@dataclass(frozen=True, kw_only=True)
class _TextRow:
    product_id: ProductId
    language: LanguageCode
    title: str
    description: str


@dataclass(frozen=True, kw_only=True)
class _VariantRow:
    id: VariantId
    product_id: ProductId
    option_values: list[str]
    merchant_sku: MerchantSku | None
    price_minor: int
    currency: Currency
    weight_g: int | None
    origin_country: CountryCode | None
    merchant_hs_code: HsCode | None
    stock_pool_id: StockPoolId
    stock: int | None  # the pool's


async def products_of(conn: Connection, merchant_id: MerchantId) -> list[Product]:
    """Every product of the merchant, the newest first, but those its shop removed.
    The whole catalog at once: whether a SKU is given twice shows only there
    (`mor.catalog.needs`)."""
    products = await fetch_all(
        conn,
        """
        SELECT id, connection_id, state, product_type, material, origin_country,
               weight_g, maker_id, option_names, image_urls
        FROM product WHERE merchant_id = %(merchant)s AND state <> 'removed'
        ORDER BY created_at DESC, id
        """,
        {"merchant": merchant_id},
        _ProductRow,
    )
    text_rows = await fetch_all(
        conn,
        """
        SELECT t.product_id, t.language, t.title, t.description
        FROM product_text t JOIN product p ON p.id = t.product_id
        WHERE p.merchant_id = %(merchant)s
        ORDER BY t.product_id, t.language
        """,
        {"merchant": merchant_id},
        _TextRow,
    )
    variant_rows = await fetch_all(
        conn,
        """
        SELECT v.id, v.product_id, v.option_values, v.merchant_sku, v.price_minor,
               v.currency, v.weight_g, v.origin_country, v.merchant_hs_code,
               v.stock_pool_id, s.quantity AS stock
        FROM variant v JOIN product p ON p.id = v.product_id
        JOIN stock_pool s ON s.id = v.stock_pool_id
        WHERE p.merchant_id = %(merchant)s
        ORDER BY v.product_id, v.position, v.id
        """,
        {"merchant": merchant_id},
        _VariantRow,
    )
    texts: dict[ProductId, list[ProductText]] = {}
    for text in text_rows:
        texts.setdefault(text.product_id, []).append(
            ProductText(text.language, text.title, text.description)
        )
    variants: dict[ProductId, list[Variant]] = {}
    pools: dict[ProductId, list[StockPool]] = {}
    for variant in variant_rows:
        pool = StockPool(variant.stock_pool_id, variant.stock)
        known = pools.setdefault(variant.product_id, [])
        if pool not in known:
            known.append(pool)
        variants.setdefault(variant.product_id, []).append(
            Variant(
                variant.id,
                variant.stock_pool_id,
                VariantDetails(
                    option_values=tuple(variant.option_values),
                    merchant_sku=variant.merchant_sku,
                    price=Money(variant.price_minor, variant.currency),
                    weight_g=variant.weight_g,
                    origin_country=variant.origin_country,
                    merchant_hs_code=variant.merchant_hs_code,
                ),
            )
        )
    found: list[Product] = []
    for product in products:
        if product.id not in texts:
            continue  # its shop was deleted between these reads
        found.append(
            Product(
                id=product.id,
                merchant_id=merchant_id,
                connection_id=product.connection_id,
                pools=tuple(pools.get(product.id, [])),
                details=ProductDetails(
                    state=product.state,
                    texts=tuple(texts[product.id]),
                    product_type=product.product_type,
                    material=product.material,
                    origin_country=product.origin_country,
                    weight_g=product.weight_g,
                    maker_id=product.maker_id,
                    option_names=tuple(product.option_names),
                    image_urls=tuple(product.image_urls),
                ),
                variants=tuple(variants.get(product.id, [])),
            )
        )
    return found

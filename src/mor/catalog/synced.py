"""A product as its shop has it now, written over what we held
(docs/design-storefront.md §5). What the platform does not say (material, and the
product's own origin, weight and maker) stays as it was. A variant the shop has no more
goes, as what was sold of it is in the order's own lines. Never commits."""

import random
import uuid
from dataclasses import dataclass
from datetime import datetime

from postgresql_kit.rows import fetch_all, fetch_one, has_row, one_value

from mor.audit import Actor
from mor.catalog.classifying import carriers_of, follow_the_products
from mor.catalog.descriptions import text_of_html
from mor.catalog.quantities import copies_changed_it, release_pool
from mor.catalog.records import (
    Product,
    ProductDetails,
    ProductState,
    ProductText,
    StockPool,
    Variant,
    VariantDetails,
)
from mor.catalog.store import insert_text, lock_product
from mor.catalog.suggestions import suggest_merchant_code
from mor.db.connect import Connection
from mor.ids import (
    CountryCode,
    MakerId,
    MerchantId,
    MerchantSku,
    ProductId,
    ShopConnectionId,
    ShopItemId,
    ShopVariantId,
    StockPoolId,
    VariantId,
    new_uuid7,
)
from mor.merchants.store import lock_merchant
from mor.shops.port import ShopPool, ShopProduct


@dataclass(frozen=True)
class Written:
    added_variants: bool  # or draws on another pool: news may wait for that item
    counted_otherwise: bool  # a pool it is new to, which another product draws on


@dataclass(frozen=True, kw_only=True)
class _KeptRow:
    """What of a product is ours, not the platform's."""

    material: str | None
    origin_country: CountryCode | None
    weight_g: int | None
    maker_id: MakerId | None


@dataclass(frozen=True, kw_only=True)
class _VariantRow:
    id: VariantId
    platform_variant_id: ShopVariantId
    merchant_sku: MerchantSku | None


async def _held_variants(conn: Connection, product_id: ProductId) -> list[_VariantRow]:
    return await fetch_all(
        conn,
        """
        SELECT id, platform_variant_id, merchant_sku FROM variant
        WHERE product_id = %(product)s ORDER BY id
        """,
        {"product": product_id},
        _VariantRow,
    )


def _skus(found: list[MerchantSku | None]) -> list[MerchantSku]:
    skus: set[MerchantSku] = set()
    for sku in found:
        if sku is not None:
            skus.add(sku)
    return sorted(skus)


async def write_product(
    conn: Connection,
    merchant_id: MerchantId,
    connection_id: ShopConnectionId,
    product_id: ProductId,
    read: ShopProduct,
    copy_number: int,
    actor: Actor,
    now: datetime,
    rng: random.Random,
) -> Written:
    """Under the merchant's lock and then the product's: which products carry a SKU
    decides its code. `copy_number`: the shop's as the read began."""
    await lock_merchant(conn, merchant_id)
    known = await lock_product(conn, product_id)
    held = await _held_variants(conn, product_id)
    skus = _skus(
        [variant.merchant_sku for variant in held]
        + [variant.details.merchant_sku for variant in read.variants]
    )
    before = await carriers_of(conn, merchant_id, skus)
    state = ProductState.ACTIVE if read.active else ProductState.INACTIVE
    if known:
        await conn.execute(
            """
            UPDATE product
            SET state = %(state)s, product_type = %(product_type)s,
                option_names = %(option_names)s, image_urls = %(image_urls)s
            WHERE id = %(product)s
            """,
            {
                "state": state,
                "product_type": read.product_type,
                "option_names": list(read.option_names),
                "image_urls": list(read.image_urls),
                "product": product_id,
            },
        )
        await _remove_texts(conn, product_id)
    else:
        await conn.execute(
            """
            INSERT INTO product
              (id, merchant_id, connection_id, state, product_type,
               option_names, image_urls, created_at, actor_kind, actor_id)
            VALUES
              (%(id)s, %(merchant)s, %(connection)s, %(state)s, %(product_type)s,
               %(option_names)s, %(image_urls)s, %(now)s, %(actor_kind)s, %(actor_id)s)
            """,
            {
                "id": product_id,
                "merchant": merchant_id,
                "connection": connection_id,
                "state": state,
                "product_type": read.product_type,
                "option_names": list(read.option_names),
                "image_urls": list(read.image_urls),
                "now": now,
                "actor_kind": actor.kind.value,
                "actor_id": actor.id,
            },
        )
    text = ProductText(read.language, read.title, text_of_html(read.description_html))
    await insert_text(conn, product_id, text)
    ids: dict[ShopVariantId, VariantId] = {}
    for variant in held:
        ids[variant.platform_variant_id] = variant.id
    added, counted_otherwise = False, False
    pools: dict[ShopItemId, StockPool] = {}
    for counted in read.pools:
        pool = await _write_pool(
            conn, connection_id, product_id, counted, copy_number, actor, now, rng
        )
        pools[counted.platform_item_id] = pool.pool
        added = added or pool.is_new_here
        counted_otherwise = counted_otherwise or pool.counted_otherwise
    variants: list[Variant] = []
    for position, variant in enumerate(read.variants):
        pool_id = pools[variant.platform_item_id].id
        variant_id = ids.pop(variant.platform_variant_id, None)
        if variant_id is None:
            added = True
            variant_id = await _id_of(
                conn, connection_id, variant.platform_variant_id, now, rng
            )
            await _insert_variant(
                conn,
                variant_id,
                product_id,
                connection_id,
                variant.platform_variant_id,
                pool_id,
                position,
                variant.details,
            )
        else:
            await _update_variant(conn, variant_id, pool_id, position, variant.details)
        variants.append(Variant(variant_id, pool_id, variant.details))
    for variant in held:
        if variant.platform_variant_id in ids:
            await _remove_variant(conn, variant.id)
    await follow_the_products(conn, merchant_id, before, actor, now, rng)
    kept = await fetch_one(
        conn,
        """
        SELECT material, origin_country, weight_g, maker_id FROM product
        WHERE id = %(product)s
        """,
        {"product": product_id},
        _KeptRow,
    )
    assert kept is not None, "written above"
    product = Product(
        id=product_id,
        merchant_id=merchant_id,
        connection_id=connection_id,
        details=ProductDetails(
            state=state,
            texts=(text,),
            product_type=read.product_type,
            material=kept.material,
            origin_country=kept.origin_country,
            weight_g=kept.weight_g,
            maker_id=kept.maker_id,
            option_names=read.option_names,
            image_urls=read.image_urls,
        ),
        pools=tuple(pools.values()),
        variants=tuple(variants),
    )
    await suggest_merchant_code(conn, product, now, rng)
    return Written(added, counted_otherwise)


async def remove_product(
    conn: Connection,
    merchant_id: MerchantId,
    product_id: ProductId,
    actor: Actor,
    now: datetime,
    rng: random.Random,
) -> bool:
    """The shop has it no more: it carries no SKU from now, and what we decided of it
    stays, should the shop bring it back. False if we never had it, or had it so."""
    await lock_merchant(conn, merchant_id)
    await lock_product(conn, product_id)
    held = await _held_variants(conn, product_id)
    removed = await has_row(
        conn,
        """
        UPDATE product SET state = %(removed)s
        WHERE id = %(product)s AND state <> %(removed)s
        RETURNING id
        """,
        {"removed": ProductState.REMOVED, "product": product_id},
    )
    if not removed:
        return False
    before = await carriers_of(
        conn, merchant_id, _skus([variant.merchant_sku for variant in held])
    )
    for variant in held:
        await _remove_variant(conn, variant.id)
    await follow_the_products(conn, merchant_id, before, actor, now, rng)
    return True


async def _remove_texts(conn: Connection, product_id: ProductId) -> None:
    """Under the product's lock, which every writer of a text takes."""
    await conn.execute(
        """
        WITH held AS (
          SELECT product_id, language FROM product_text
          WHERE product_id = %(product)s
          ORDER BY product_id, language FOR UPDATE
        )
        DELETE FROM product_text t USING held
        WHERE t.product_id = held.product_id AND t.language = held.language
        """,
        {"product": product_id},
    )


async def _remove_variant(conn: Connection, variant_id: VariantId) -> None:
    await conn.execute(
        "DELETE FROM variant WHERE id = %(variant)s", {"variant": variant_id}
    )


@dataclass(frozen=True, kw_only=True)
class _PoolRow:
    id: StockPoolId
    quantity: int | None
    counted_to: int
    drawn_on: bool  # by any variant
    drawn_on_here: bool  # by one of this product's


@dataclass(frozen=True)
class _WrittenPool:
    pool: StockPool
    is_new_here: bool  # no variant of the product drew on it until now
    counted_otherwise: bool  # and it kept the count that another product's read gave


async def _write_pool(
    conn: Connection,
    connection_id: ShopConnectionId,
    product_id: ProductId,
    read: ShopPool,
    copy_number: int,
    actor: Actor,
    now: datetime,
    rng: random.Random,
) -> _WrittenPool:
    """Before the variants that draw on it. It keeps its id while nothing does, so what
    was taken from it goes on counting once its shop brings a variant back; of such a
    one, too, the shop says anew what there is.

    News of a pool's stock finds the products known to draw on it. One that others draw
    on and this product did not may have been counted anew while this product was read,
    and the news of that passed it by. So a count that differs is not taken: the
    product is known from now, and is read again.

    The count keeps how many copies of our orders the shop had seen as it was read, also
    where an older read lands last: what they took is off it, or counts still."""
    held = await fetch_one(
        conn,
        """
        SELECT s.id, s.quantity, s.counted_to, EXISTS (
                 SELECT 1 FROM variant v WHERE v.stock_pool_id = s.id
               ) AS drawn_on, EXISTS (
                 SELECT 1 FROM variant v
                 WHERE v.stock_pool_id = s.id AND v.product_id = %(product)s
               ) AS drawn_on_here
        FROM stock_pool s
        WHERE s.connection_id = %(connection)s AND s.platform_item_id = %(item)s
        """,
        {
            "connection": connection_id,
            "product": product_id,
            "item": read.platform_item_id,
        },
        _PoolRow,
    )
    if held is None:
        pool = StockPool(StockPoolId(new_uuid7(now, rng)), read.quantity)
        await conn.execute(
            """
            INSERT INTO stock_pool
              (id, connection_id, platform_item_id, quantity, counted_to)
            VALUES (%(id)s, %(connection)s, %(item)s, %(quantity)s, %(counted_to)s)
            """,
            {
                "id": pool.id,
                "connection": connection_id,
                "item": read.platform_item_id,
                "quantity": pool.quantity,
                "counted_to": copy_number,
            },
        )
        return _WrittenPool(pool, is_new_here=True, counted_otherwise=False)
    is_new_here = not held.drawn_on_here
    if is_new_here and held.drawn_on and held.quantity != read.quantity:
        kept = StockPool(held.id, held.quantity)
        return _WrittenPool(kept, is_new_here=True, counted_otherwise=True)
    if held.quantity != read.quantity or held.counted_to != copy_number:
        await conn.execute(
            """
            UPDATE stock_pool
            SET quantity = %(quantity)s, counted_to = %(counted_to)s
            WHERE id = %(id)s
            """,
            {"quantity": read.quantity, "counted_to": copy_number, "id": held.id},
        )
    corrected = held.quantity != read.quantity and not await copies_changed_it(
        conn, connection_id, held.id, held.counted_to, copy_number
    )
    if corrected or not held.drawn_on:
        await release_pool(conn, held.id, actor, now)
    return _WrittenPool(
        StockPool(held.id, read.quantity), is_new_here, counted_otherwise=False
    )


async def are_counted_so(
    conn: Connection, connection_id: ShopConnectionId, pools: tuple[ShopPool, ...]
) -> bool:
    """Whether we hold each of these with the count read, and that count sees every copy
    that took of it or gave back. A product's own digest does not say so: another
    product's read may have counted a pool of its since."""
    held = await fetch_all(
        conn,
        """
        SELECT platform_item_id, quantity FROM stock_pool
        WHERE connection_id = %(connection)s AND platform_item_id = ANY(%(items)s)
        ORDER BY id
        """,
        {
            "connection": connection_id,
            "items": [pool.platform_item_id for pool in pools],
        },
        ShopPool,
    )
    if set(held) != set(pools):
        return False
    return not await has_row(
        conn,
        """
        SELECT 1 FROM stock_pool s
        JOIN stock_taking t ON t.stock_pool_id = s.id
          OR t.variant_id IN (SELECT v.id FROM variant v WHERE v.stock_pool_id = s.id)
        JOIN order_ o ON o.attempt_id = t.attempt_id
        JOIN order_copy c ON c.order_id = o.id AND c.connection_id = s.connection_id
        WHERE s.connection_id = %(connection)s AND s.platform_item_id = ANY(%(items)s)
          AND t.stock_pool_id IS NOT NULL
          AND c.takes_stock
          AND (c.made_number > s.counted_to OR c.cancelled_number > s.counted_to)
        """,
        {
            "connection": connection_id,
            "items": [pool.platform_item_id for pool in pools],
        },
    )


async def _id_of(
    conn: Connection,
    connection_id: ShopConnectionId,
    platform_variant_id: ShopVariantId,
    now: datetime,
    rng: random.Random,
) -> VariantId:
    """The id we know the shop's variant by, also from before it took it away."""
    named = {
        "id": VariantId(new_uuid7(now, rng)),
        "connection": connection_id,
        "platform_id": platform_variant_id,
    }
    await conn.execute(
        """
        INSERT INTO shop_variant (id, connection_id, platform_variant_id)
        VALUES (%(id)s, %(connection)s, %(platform_id)s)
        ON CONFLICT (connection_id, platform_variant_id) DO NOTHING
        """,
        named,
    )
    known = await one_value(
        conn,
        """
        SELECT id FROM shop_variant
        WHERE connection_id = %(connection)s AND platform_variant_id = %(platform_id)s
        """,
        {"connection": connection_id, "platform_id": platform_variant_id},
        uuid.UUID,
    )
    return VariantId(known)


async def _insert_variant(
    conn: Connection,
    variant_id: VariantId,
    product_id: ProductId,
    connection_id: ShopConnectionId,
    platform_variant_id: ShopVariantId,
    stock_pool_id: StockPoolId,
    position: int,
    details: VariantDetails,
) -> None:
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
            "id": variant_id,
            "product": product_id,
            "connection": connection_id,
            "platform_id": platform_variant_id,
            "pool": stock_pool_id,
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


async def _update_variant(
    conn: Connection,
    variant_id: VariantId,
    stock_pool_id: StockPoolId,
    position: int,
    details: VariantDetails,
) -> None:
    await conn.execute(
        """
        UPDATE variant
        SET stock_pool_id = %(pool)s, position = %(position)s,
            option_values = %(option_values)s,
            merchant_sku = %(sku)s, price_minor = %(price_minor)s,
            currency = %(currency)s, weight_g = %(weight_g)s,
            origin_country = %(origin)s, merchant_hs_code = %(merchant_hs_code)s
        WHERE id = %(id)s
        """,
        {
            "id": variant_id,
            "pool": stock_pool_id,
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

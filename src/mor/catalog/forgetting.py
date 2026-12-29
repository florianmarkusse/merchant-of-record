"""Deleting a shop's products, and what a merchant entered for them
(docs/design-storefront.md §9). The database lets the append-only rows go only while the
shop is uninstalled and has asked for it. Never commits."""

import random
import uuid
from dataclasses import dataclass
from datetime import datetime

from postgresql_kit.rows import (
    all_values,
    fetch_all,
    fetch_one,
    has_row,
)

from mor.audit import Actor
from mor.catalog.classifying import carriers_of, follow_the_products
from mor.db.connect import Connection
from mor.ids import (
    HsCode,
    MerchantId,
    MerchantSku,
    ShopConnectionId,
)
from mor.merchants.classifications import withdraw


@dataclass(frozen=True, kw_only=True)
class _DecidedSku:
    merchant_sku: MerchantSku
    in_force: bool  # its newest code is one the shop's products decided


async def has_products(conn: Connection, merchant_id: MerchantId) -> bool:
    """In any state, made by hand or in any shop."""
    return await has_row(
        conn,
        "SELECT 1 FROM product WHERE merchant_id = %(merchant)s",
        {"merchant": merchant_id},
    )


async def forget_products(
    conn: Connection,
    merchant_id: MerchantId,
    connection_id: ShopConnectionId,
    actor: Actor,
    now: datetime,
    rng: random.Random,
) -> None:
    """Under the connection's row lock and then the merchant's. The SKUs that another
    product still carries get its code, as when the shop removes a product."""
    shop = {"connection": connection_id}
    # Whoever classifies one waits here, and finds it gone.
    await all_values(
        conn,
        "SELECT id FROM product WHERE connection_id = %(connection)s"
        " ORDER BY id FOR UPDATE",
        shop,
        uuid.UUID,
    )
    carried = await all_values(
        conn,
        """
        SELECT DISTINCT merchant_sku FROM variant
        WHERE connection_id = %(connection)s AND merchant_sku IS NOT NULL
        ORDER BY merchant_sku
        """,
        shop,
        str,
    )
    before = await carriers_of(
        conn, merchant_id, [MerchantSku(each) for each in carried]
    )
    await conn.execute(
        """
        WITH gone AS (
          SELECT id FROM variant WHERE connection_id = %(connection)s
          ORDER BY id FOR UPDATE
        )
        DELETE FROM variant v USING gone WHERE v.id = gone.id
        """,
        shop,
    )
    await _forget_numbers(conn, connection_id)
    await follow_the_products(conn, merchant_id, before, actor, now, rng)
    await _forget_codes(conn, merchant_id, connection_id, actor, now, rng)
    await _forget_decisions(conn, connection_id)
    await conn.execute(
        """
        WITH gone AS (
          SELECT product_id, language FROM product_text
          WHERE product_id IN (
            SELECT id FROM product WHERE connection_id = %(connection)s
          )
          ORDER BY product_id, language FOR UPDATE
        )
        DELETE FROM product_text t USING gone
        WHERE t.product_id = gone.product_id AND t.language = gone.language
        """,
        shop,
    )
    await conn.execute(
        """
        WITH gone AS (
          SELECT id FROM product WHERE connection_id = %(connection)s
          ORDER BY id FOR UPDATE
        )
        DELETE FROM product p USING gone WHERE p.id = gone.id
        """,
        shop,
    )
    await conn.execute(
        """
        WITH gone AS (
          SELECT id FROM shop_product WHERE connection_id = %(connection)s
          ORDER BY id FOR UPDATE
        )
        DELETE FROM shop_product s USING gone WHERE s.id = gone.id
        """,
        shop,
    )
    await conn.execute(
        """
        WITH gone AS (
          SELECT inbox_id FROM shop_stock_unmatched
          WHERE connection_id = %(connection)s
          ORDER BY inbox_id FOR UPDATE
        )
        DELETE FROM shop_stock_unmatched u USING gone
        WHERE u.inbox_id = gone.inbox_id
        """,
        shop,
    )


async def _forget_numbers(conn: Connection, connection_id: ShopConnectionId) -> None:
    """How many there were and the merchant let us sell, and which variants the shop
    named, once those are gone. What our buyers took of them stays with their orders."""
    shop = {"connection": connection_id}
    await conn.execute(
        """
        WITH gone AS (
          SELECT id FROM storefront_quantity WHERE connection_id = %(connection)s
          ORDER BY id FOR UPDATE
        )
        DELETE FROM storefront_quantity q USING gone WHERE q.id = gone.id
        """,
        shop,
    )
    await conn.execute(
        """
        WITH gone AS (
          SELECT id FROM stock_pool WHERE connection_id = %(connection)s
          ORDER BY id FOR UPDATE
        )
        DELETE FROM stock_pool s USING gone WHERE s.id = gone.id
        """,
        shop,
    )
    await conn.execute(
        """
        WITH gone AS (
          SELECT id FROM shop_variant WHERE connection_id = %(connection)s
          ORDER BY id FOR UPDATE
        )
        DELETE FROM shop_variant s USING gone WHERE s.id = gone.id
        """,
        shop,
    )


async def forget_prices(conn: Connection, connection_id: ShopConnectionId) -> None:
    """How the shop's prices are read. One that comes back is read and asked anew."""
    shop = {"connection": connection_id}
    await conn.execute(
        """
        WITH gone AS (
          SELECT connection_id, number FROM shop_price_answer
          WHERE connection_id = %(connection)s
          ORDER BY connection_id, number FOR UPDATE
        )
        DELETE FROM shop_price_answer a USING gone
        WHERE a.connection_id = gone.connection_id AND a.number = gone.number
        """,
        shop,
    )
    await conn.execute(
        "UPDATE shop_connection SET prices_include_tax = NULL"
        " WHERE id = %(connection)s",
        shop,
    )


async def _forget_codes(
    conn: Connection,
    merchant_id: MerchantId,
    connection_id: ShopConnectionId,
    actor: Actor,
    now: datetime,
    rng: random.Random,
) -> None:
    """The codes of SKUs that the shop's products decided, but for those a checkout line
    names, which lose their decision and hold no longer. One set for a SKU by itself is
    not the shop's, and stays."""
    decided = await fetch_all(
        conn,
        """
        SELECT k.merchant_sku, bool_or(k.number = (
                 SELECT max(n.number) FROM sku_classification n
                 WHERE n.merchant_id = k.merchant_id
                   AND n.merchant_sku = k.merchant_sku
               )) AS in_force
        FROM sku_classification k
        JOIN product_classification c ON c.id = k.product_classification_id
        JOIN product p ON p.id = c.product_id
        WHERE p.connection_id = %(connection)s
        GROUP BY k.merchant_sku ORDER BY k.merchant_sku
        """,
        {"connection": connection_id},
        _DecidedSku,
    )
    await conn.execute(
        """
        WITH gone AS (
          SELECT k.id FROM sku_classification k
          WHERE k.product_classification_id IN (
            SELECT c.id FROM product_classification c
            JOIN product p ON p.id = c.product_id
            WHERE p.connection_id = %(connection)s
          ) AND NOT EXISTS (
            SELECT 1 FROM checkout_session_line l WHERE l.classification_id = k.id
          )
          ORDER BY k.id FOR UPDATE
        )
        DELETE FROM sku_classification k USING gone WHERE k.id = gone.id
        """,
        {"connection": connection_id},
    )
    await conn.execute(
        """
        WITH sold AS (
          SELECT k.id FROM sku_classification k
          WHERE k.product_classification_id IN (
            SELECT c.id FROM product_classification c
            JOIN product p ON p.id = c.product_id
            WHERE p.connection_id = %(connection)s
          )
          ORDER BY k.id FOR UPDATE
        )
        UPDATE sku_classification k SET product_classification_id = NULL
        FROM sold WHERE k.id = sold.id
        """,
        {"connection": connection_id},
    )
    for each in decided:
        await _end_code(
            conn, merchant_id, each.merchant_sku, each.in_force, actor, now, rng
        )


@dataclass(frozen=True)
class _CodeRow:
    hs_code: HsCode | None


async def _end_code(
    conn: Connection,
    merchant_id: MerchantId,
    sku: MerchantSku,
    was_in_force: bool,
    actor: Actor,
    now: datetime,
    rng: random.Random,
) -> None:
    """What is left of the SKU's codes, once the shop's are gone: an older one must not
    hold again, and rows that only say it has none say nothing."""
    named = {"merchant": merchant_id, "sku": sku}
    has_code = await has_row(
        conn,
        """
        SELECT 1 FROM sku_classification
        WHERE merchant_id = %(merchant)s AND merchant_sku = %(sku)s
          AND hs_code IS NOT NULL
        """,
        named,
    )
    if not has_code:
        await conn.execute(
            """
            WITH empty AS (
              SELECT id FROM sku_classification
              WHERE merchant_id = %(merchant)s AND merchant_sku = %(sku)s
              ORDER BY id FOR UPDATE
            )
            DELETE FROM sku_classification k USING empty WHERE k.id = empty.id
            """,
            named,
        )
        return
    newest = await fetch_one(
        conn,
        """
        SELECT hs_code FROM sku_classification
        WHERE merchant_id = %(merchant)s AND merchant_sku = %(sku)s
        ORDER BY number DESC LIMIT 1
        """,
        named,
        _CodeRow,
    )
    assert newest is not None, "it has a code"
    if was_in_force and newest.hs_code is not None:
        await withdraw(conn, merchant_id, sku, actor, now, rng)


async def _forget_decisions(conn: Connection, connection_id: ShopConnectionId) -> None:
    """The labelled examples too: they hold the shop's texts."""
    shop = {"connection": connection_id}
    await conn.execute(
        """
        WITH gone AS (
          SELECT product_classification_id, suggestion_id
          FROM product_classification_suggestion
          WHERE product_id IN (
            SELECT id FROM product WHERE connection_id = %(connection)s
          )
          ORDER BY product_classification_id, suggestion_id FOR UPDATE
        )
        DELETE FROM product_classification_suggestion s USING gone
        WHERE s.product_classification_id = gone.product_classification_id
          AND s.suggestion_id = gone.suggestion_id
        """,
        shop,
    )
    await conn.execute(
        """
        WITH gone AS (
          SELECT id FROM product_classification
          WHERE product_id IN (
            SELECT id FROM product WHERE connection_id = %(connection)s
          )
          ORDER BY id FOR UPDATE
        )
        DELETE FROM product_classification c USING gone WHERE c.id = gone.id
        """,
        shop,
    )
    await conn.execute(
        """
        WITH gone AS (
          SELECT id FROM classification_suggestion
          WHERE product_id IN (
            SELECT id FROM product WHERE connection_id = %(connection)s
          )
          ORDER BY id FOR UPDATE
        )
        DELETE FROM classification_suggestion s USING gone WHERE s.id = gone.id
        """,
        shop,
    )
    await conn.execute(
        """
        WITH gone AS (
          SELECT product_id, number FROM product_category_choice
          WHERE product_id IN (
            SELECT id FROM product WHERE connection_id = %(connection)s
          )
          ORDER BY product_id, number FOR UPDATE
        )
        DELETE FROM product_category_choice c USING gone
        WHERE c.product_id = gone.product_id AND c.number = gone.number
        """,
        shop,
    )


async def forget_entered(conn: Connection, merchant_id: MerchantId) -> None:
    """What the merchant entered in our app, under its lock and once it has no product.
    The maker of goods we sold stays: we may have to name it years later."""
    owner = {"merchant": merchant_id}
    await conn.execute(
        "DELETE FROM catalog_defaults WHERE merchant_id = %(merchant)s", owner
    )
    await conn.execute(
        """
        WITH gone AS (
          SELECT merchant_id, product_type FROM product_type_weight
          WHERE merchant_id = %(merchant)s
          ORDER BY merchant_id, product_type FOR UPDATE
        )
        DELETE FROM product_type_weight w USING gone
        WHERE w.merchant_id = gone.merchant_id AND w.product_type = gone.product_type
        """,
        owner,
    )
    await conn.execute(
        """
        WITH gone AS (
          SELECT m.id FROM maker m
          WHERE m.merchant_id = %(merchant)s AND NOT EXISTS (
            SELECT 1 FROM checkout_session_line l WHERE l.maker_id = m.id
          )
          ORDER BY m.id FOR UPDATE
        )
        DELETE FROM maker m USING gone WHERE m.id = gone.id
        """,
        owner,
    )
    await conn.execute(
        """
        WITH gone AS (
          SELECT box_set_id, position FROM merchant_box
          WHERE box_set_id IN (
            SELECT id FROM merchant_box_set WHERE merchant_id = %(merchant)s
          )
          ORDER BY box_set_id, position FOR UPDATE
        )
        DELETE FROM merchant_box b USING gone
        WHERE b.box_set_id = gone.box_set_id AND b.position = gone.position
        """,
        owner,
    )
    await conn.execute(
        """
        WITH gone AS (
          SELECT id FROM merchant_box_set WHERE merchant_id = %(merchant)s
          ORDER BY id FOR UPDATE
        )
        DELETE FROM merchant_box_set s USING gone WHERE s.id = gone.id
        """,
        owner,
    )

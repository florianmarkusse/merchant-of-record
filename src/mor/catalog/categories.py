"""The category a person chose for a product, over the one its HS code gives
(docs/design-storefront.md §4; `mor.catalog.needs.category_of` puts the two together).
One row per choice, append-only, the newest in force. Never commits."""

from dataclasses import dataclass
from datetime import datetime

from postgresql_kit.rows import fetch_all, maybe_value

from mor.audit import Actor
from mor.catalog.store import lock_product, merchant_of_product
from mor.db.connect import Connection
from mor.ids import ActorId, GoodsCategory, MerchantId, ProductId
from mor.merchants.store import lock_merchant


@dataclass(frozen=True, kw_only=True)
class CategoryChoice:
    product_id: ProductId
    number: int
    category: GoodsCategory | None  # None: back to what the code gives
    created_at: datetime
    actor_id: ActorId


@dataclass(frozen=True)
class ChosenSince:
    """Another choice was made since the one the person was shown."""


async def choose_category(
    conn: Connection,
    product_id: ProductId,
    category: GoodsCategory | None,
    seen: int,
    actor: Actor,
    now: datetime,
) -> ChosenSince | None:
    """`seen`: the number in force when the person looked, 0 for none. Decided under
    the merchant's lock, as it bears on what may be sold, and then the product's. The
    caller knows the category is one of ours."""
    merchant_id = await merchant_of_product(conn, product_id)
    if merchant_id is None:
        return ChosenSince()  # its shop removed it since the caller read it
    await lock_merchant(conn, merchant_id)
    known = await lock_product(conn, product_id)
    if not known:
        return ChosenSince()  # deleted with its shop since the caller read it
    last = await maybe_value(
        conn,
        "SELECT max(number) FROM product_category_choice WHERE product_id = %(id)s",
        {"id": product_id},
        int,
    )
    number = 0 if last is None else last
    if number != seen:
        return ChosenSince()
    await conn.execute(
        """
        INSERT INTO product_category_choice
          (product_id, number, category, created_at, actor_kind, actor_id)
        VALUES
          (%(product)s, %(number)s, %(category)s, %(now)s, %(actor_kind)s,
           %(actor_id)s)
        """,
        {
            "product": product_id,
            "number": number + 1,
            "category": category,
            "now": now,
            "actor_kind": actor.kind.value,
            "actor_id": actor.id,
        },
    )
    return None


async def choices_in_force(
    conn: Connection, merchant_id: MerchantId
) -> dict[ProductId, CategoryChoice]:
    """For each of the merchant's products a person ever chose for."""
    rows = await fetch_all(
        conn,
        """
        SELECT DISTINCT ON (c.product_id)
               c.product_id, c.number, c.category, c.created_at, c.actor_id
        FROM product_category_choice c
        JOIN product p ON p.id = c.product_id
        WHERE p.merchant_id = %(merchant)s
        ORDER BY c.product_id, c.number DESC
        """,
        {"merchant": merchant_id},
        CategoryChoice,
    )
    in_force: dict[ProductId, CategoryChoice] = {}
    for choice in rows:
        in_force[choice.product_id] = choice
    return in_force

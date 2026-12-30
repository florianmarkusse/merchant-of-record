"""A shop that gets copies of our orders, and what it has of them
(docs/design-in-shop.md §4)."""

from dataclasses import dataclass

from postgresql_kit.connection import transaction
from postgresql_kit.rows import fetch_all, maybe_value

from mor.db.connect import Connection, connect
from mor.ids import OrderId, ShopDomain, ShopVariantId
from mor.order_copies.records import Keeping, OrderCopy
from mor.order_copies.settings import KeepingSet, choose_keeping
from mor.order_copies.store import copies_of
from mor.shops.store import connection_of_shop, lock_connection
from tests.helpers import KEYS
from tests.shops.support import SHOP, STAFF, Shops, at_the_platform


async def new_write_key(shops: Shops, shop: ShopDomain = SHOP) -> str:
    """The merchant makes one there; the one before it writes no more."""
    url = f"{shops.app.base_url}/{shop}/write-key"
    return str((await at_the_platform(shops, url, {})).json()["write_key"])


async def keep_copies(
    shops: Shops, shop: ShopDomain = SHOP, keeping: Keeping = Keeping.ONCE_CONFIRMED
) -> None:
    """Of each order from now, in a shop that has our app and may have it so."""
    write_key = await new_write_key(shops, shop)
    now, rng = shops.clock[0], shops.rng
    async with await connect(shops.url) as conn, transaction(conn):
        named = await connection_of_shop(conn, shops.app.id, shop)
        assert named is not None, shop
        connection = await lock_connection(conn, KEYS, named.id)
        chosen = await choose_keeping(
            conn, KEYS, shops.app, connection, keeping, write_key, STAFF, now, rng
        )
        assert chosen == KeepingSet(), chosen


async def only_copy(shops: Shops, order_id: OrderId) -> OrderCopy:
    async with await connect(shops.url) as conn:
        (copy,) = await copies_of(conn, order_id)
    return copy


@dataclass(frozen=True, kw_only=True)
class InShop:
    """An order of ours as the shop has it."""

    reference: str
    took_stock: bool
    cancelled: bool
    put_back: bool
    body: str


async def orders_in_shops(conn: Connection) -> list[InShop]:
    return await fetch_all(
        conn,
        """
        SELECT reference, took_stock, cancelled, put_back, body
        FROM fake_vendor.shop_fake_order ORDER BY id
        """,
        {},
        InShop,
    )


async def in_shop(shops: Shops) -> list[InShop]:
    async with await connect(shops.url) as conn:
        return await orders_in_shops(conn)


async def stock_there(shops: Shops, variant: ShopVariantId) -> int | None:
    async with await connect(shops.url) as conn:
        return await maybe_value(
            conn,
            """
            SELECT p.stock FROM fake_vendor.shop_fake_pool p
            JOIN fake_vendor.shop_fake_variant v
              ON v.flavour = p.flavour AND v.app = p.app AND v.shop = p.shop
              AND v.item = p.item
            WHERE v.variant = %(variant)s AND p.stock IS NOT NULL
            ORDER BY v.flavour, v.app, v.shop, v.variant,
                     p.flavour, p.app, p.shop, p.item
            """,
            {"variant": variant},
            int,
        )

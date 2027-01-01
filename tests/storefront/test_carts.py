"""A buyer's cart (docs/design-storefront.md §6)."""

import random
import uuid
from datetime import timedelta

from postgresql_kit.connection import transaction

from mor.checkout.records import CheckoutSession, SessionState
from mor.checkout.sessions import lock_session, set_session_state
from mor.db.connect import connect
from mor.ids import MerchantSku, StorefrontId, VariantId
from mor.storefront.carts import (
    CartRefused,
    CartSet,
    cart_of,
    lock_cart,
    open_cart,
    set_quantity,
)
from mor.storefront.records import CART_LIFETIME, MOST_LINES, MOST_OF_ONE, CartItem
from tests.shops.catalog import goods, open_shop
from tests.shops.support import Shops, run_shops, work_after
from tests.storefront.support import (
    cart_with,
    check_out,
    count,
    live_shop,
    storefront,
)


ALMOST = CART_LIFETIME - timedelta(seconds=1)


def _variant(number: int) -> VariantId:
    return VariantId(uuid.UUID(int=number))


def test_a_cart_holds_what_was_put_in_and_opens_only_by_its_own_token_and_storefront(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(shops: Shops) -> None:
        now = shops.clock[0]
        merchant_id = await open_shop(shops)
        async with await connect(shops.url) as conn, transaction(conn):
            where = await storefront(conn, merchant_id)
            opened = await open_cart(conn, where.id, now, shops.rng)
            for number, quantity in ((3, 1), (1, 2), (2, 5), (1, 4), (3, 0)):
                cart = await lock_cart(conn, opened.id, now)
                assert cart is not None
                put = await set_quantity(conn, cart, _variant(number), quantity, now)
                assert put == CartSet()
            read = await cart_of(conn, where.id, opened.token, now)
            assert read is not None
            assert read.items == (CartItem(_variant(1), 4), CartItem(_variant(2), 5))
            assert await cart_of(conn, where.id, "another", now) is None
            elsewhere = StorefrontId(uuid.UUID(int=9))
            assert await cart_of(conn, elsewhere, opened.token, now) is None

    run_shops(database_url, body, rng)


def test_a_cart_takes_only_so_many_lines_and_of_each(
    database_url: str, rng: random.Random
) -> None:
    async def body(shops: Shops) -> None:
        now = shops.clock[0]
        merchant_id = await open_shop(shops)
        async with await connect(shops.url) as conn, transaction(conn):
            where = await storefront(conn, merchant_id)
            opened = await open_cart(conn, where.id, now, shops.rng)
            for number in range(1, MOST_LINES + 1):
                cart = await lock_cart(conn, opened.id, now)
                assert cart is not None
                await set_quantity(conn, cart, _variant(number), MOST_OF_ONE, now)
            cart = await lock_cart(conn, opened.id, now)
            assert cart is not None
            one_more = await set_quantity(conn, cart, _variant(99), 1, now)
            assert one_more == CartRefused("too_many_lines")
            many = await set_quantity(conn, cart, _variant(1), MOST_OF_ONE + 1, now)
            assert many == CartRefused("too_many_of_one")
            assert await count(conn, "cart_line") == MOST_LINES

    run_shops(database_url, body, rng)


def test_a_cart_goes_a_month_after_its_last_change(
    database_url: str, rng: random.Random
) -> None:
    async def body(shops: Shops) -> None:
        merchant_id = await open_shop(shops)
        async with await connect(shops.url) as conn:
            async with transaction(conn):
                where = await storefront(conn, merchant_id)
                opened = await open_cart(conn, where.id, shops.clock[0], shops.rng)
            await work_after(shops, ALMOST)
            async with transaction(conn):
                cart = await lock_cart(conn, opened.id, shops.clock[0])
                assert cart is not None
                await set_quantity(conn, cart, _variant(1), 1, shops.clock[0])
            await work_after(shops, ALMOST)
            now = shops.clock[0]
            assert await cart_of(conn, where.id, opened.token, now) is not None
            shops.clock[0] += timedelta(seconds=1)
            # Over at that moment, before its worker comes.
            now = shops.clock[0]
            assert await cart_of(conn, where.id, opened.token, now) is None
            assert await count(conn, "cart") == 1
            await work_after(shops, timedelta(0))
            assert await count(conn, "cart") == 0
            assert await count(conn, "cart_line") == 0

    run_shops(database_url, body, rng)


def test_a_cart_is_over_once_its_newest_checkout_is_paid(
    database_url: str, rng: random.Random
) -> None:
    async def body(shops: Shops) -> None:
        merchant_id = await live_shop(shops, goods("p-1", "LIN-S"))
        cart_id = await cart_with(shops, merchant_id, {MerchantSku("LIN-S"): 1})
        started = await check_out(shops, cart_id)
        assert isinstance(started, CheckoutSession), started
        async with await connect(shops.url) as conn, transaction(conn):
            cart = await lock_cart(conn, cart_id, shops.clock[0])
            assert cart is not None and cart.session_id == started.id
            session = await lock_session(conn, started.id)
            assert session is not None
            await set_session_state(conn, session, SessionState.COMPLETED, None, None)
            assert await lock_cart(conn, cart_id, shops.clock[0]) is None

    run_shops(database_url, body, rng)

"""An order of ours kept in its merchant's shop too (docs/design-in-shop.md §4)."""

import dataclasses
from datetime import timedelta

import msgspec
import pytest
from postgresql_kit.connection import transaction

from mor.checkout import addresses
from mor.config import load_settings
from mor.db.connect import connect
from mor.dev_vendors.shop import OrderBody
from mor.ids import MerchantSku, OrderId
from mor.messaging.guard import DuplicateGuard
from mor.order_copies.flow import AskedAgain, NothingToAsk, Retry, ask_again
from mor.order_copies.records import OrderCopyState
from mor.orders.confirmations import TIME_TO_CONFIRM
from mor.public_ids import order_public_id
from mor.shops.__main__ import switch_copies
from mor.shops.records import CopyStock, OrderCopies
from tests.flow.storefront_actions import BUYERS_ADDRESS
from tests.flow.taking_checks import check_takings, check_what_is_left, left_now
from tests.helpers import KEYS
from tests.shops.catalog import goods, set_stock, with_stock
from tests.shops.copies import (
    in_shop,
    keep_copies,
    new_write_key,
    only_copy,
    stock_there,
)
from tests.shops.pages import enter
from tests.shops.support import SHOP, STAFF, Shops, fault, uninstall, work, work_after
from tests.storefront.support import buy, live_shop, run_shops, variant_of


S = MerchantSku("LIN-S")
SHIRT = goods("p-1", S)
SHIRT_S = SHIRT.sizes[0].platform_variant_id
KEYED = OrderCopies(CopyStock.TAKES_STOCK, DuplicateGuard.VENDOR_CONSTRAINT)
LISTED = OrderCopies(CopyStock.TAKES_STOCK, DuplicateGuard.COMPENSABLE)
BLIND = OrderCopies(CopyStock.TAKES_STOCK, DuplicateGuard.NONE)
RECORDS = OrderCopies(CopyStock.RECORDS_ONLY, DuplicateGuard.VENDOR_CONSTRAINT)
A_WHILE = timedelta(hours=1)
each_guard = pytest.mark.parametrize("kind", [KEYED, LISTED, BLIND])


async def _shop_of_three(shops: Shops) -> OrderId:
    """That gets copies, and an order of one."""
    merchant_id = await live_shop(shops, with_stock(SHIRT, 3))
    await keep_copies(shops)
    return await buy(shops, merchant_id)


async def _left(shops: Shops) -> int | None:
    async with await connect(shops.url) as conn:
        await check_takings(conn)
        await check_what_is_left(conn)
        return await left_now(conn, await variant_of(conn, S))


async def _answer(shops: Shops, order_id: OrderId, answer: str) -> None:
    path = f"orders/{order_public_id(order_id)}/answer"
    await enter(shops, path, {"answer": answer})
    await work(shops)


async def _state(shops: Shops, order_id: OrderId) -> OrderCopyState:
    return (await only_copy(shops, order_id)).state


async def _open_in_shop(shops: Shops) -> int:
    return sum(1 for order in await in_shop(shops) if not order.cancelled)


async def _person(
    shops: Shops, order_id: OrderId, how: Retry
) -> AskedAgain | NothingToAsk | None:
    copy = await only_copy(shops, order_id)
    async with await connect(shops.url) as conn, transaction(conn):
        said = await ask_again(conn, copy.id, how, STAFF, shops.clock[0], shops.rng)
    await work(shops)
    return said


@each_guard
def test_a_shop_gets_the_order_once_and_takes_its_goods_off_itself(
    database_url: str, kind: OrderCopies
) -> None:
    async def body(shops: Shops) -> None:
        order_id = await _shop_of_three(shops)
        copy = await only_copy(shops, order_id)
        assert copy.state == OrderCopyState.MADE
        (there,) = await in_shop(shops)
        assert there.reference == str(copy.id) and there.took_stock
        told = msgspec.json.decode(there.body, type=OrderBody)
        assert told.number == order_public_id(order_id)
        assert [line.quantity for line in told.lines] == [1]
        for private in (addresses.EMAIL, addresses.PHONE):
            assert BUYERS_ADDRESS[private] not in there.body
        assert await stock_there(shops, SHIRT_S) == 2
        # The shop's own count says it now: it is not taken off a second time.
        assert await _left(shops) == 2
        await _answer(shops, order_id, "confirm")
        assert await _left(shops) == 2
        assert await _open_in_shop(shops) == 1

    run_shops(database_url, body, kind)


def test_goods_a_copy_took_count_until_the_shops_number_is_read_again(
    database_url: str,
) -> None:
    async def body(shops: Shops) -> None:
        merchant_id = await live_shop(shops, with_stock(SHIRT, 3))
        await keep_copies(shops)
        for _ in range(4):
            await fault(shops, "products", "rate_limited")
        order_id = await buy(shops, merchant_id)
        assert await _state(shops, order_id) == OrderCopyState.MADE
        await _answer(shops, order_id, "confirm")
        # We hold 3 still, and the merchant takes nothing off by hand.
        assert await _left(shops) == 2
        for _ in range(4):
            await work_after(shops, A_WHILE)
        assert await _left(shops) == 2

    run_shops(database_url, body, KEYED)


def test_a_shop_gets_none_while_it_is_off_or_its_platform_takes_none(
    database_url: str,
) -> None:
    async def body(shops: Shops) -> None:
        merchant_id = await live_shop(shops, with_stock(SHIRT, 3))
        await buy(shops, merchant_id)
        await keep_copies(shops)
        await keep_copies(shops, copies=False)
        await buy(shops, merchant_id)
        assert await in_shop(shops) == []

    run_shops(database_url, body, KEYED)


def test_a_platform_that_takes_no_orders_gets_none(database_url: str) -> None:
    async def body(shops: Shops) -> None:
        await _shop_of_three(shops)
        assert await in_shop(shops) == []

    run_shops(database_url, body)


@each_guard
def test_a_lost_answer_leaves_one_order(database_url: str, kind: OrderCopies) -> None:
    async def body(shops: Shops) -> None:
        merchant_id = await live_shop(shops, with_stock(SHIRT, 3))
        await keep_copies(shops)
        await fault(shops, "orders", "timeout_after_work")
        order_id = await buy(shops, merchant_id)
        assert await _state(shops, order_id) == OrderCopyState.ASKED
        # Until we hear, the shop's number and our own both have it: too few, for once.
        assert await _left(shops) == 1
        await work_after(shops, A_WHILE)
        assert await _state(shops, order_id) == OrderCopyState.MADE
        assert await _open_in_shop(shops) == 1
        # Only the shop without any key made a second one, whose goods are back.
        assert len(await in_shop(shops)) == (2 if kind == LISTED else 1)
        assert await stock_there(shops, SHIRT_S) == 2
        assert await _left(shops) == 2

    run_shops(database_url, body, kind)


def test_a_lost_request_nothing_guards_waits_for_a_person(database_url: str) -> None:
    async def body(shops: Shops) -> None:
        merchant_id = await live_shop(shops, with_stock(SHIRT, 3))
        await keep_copies(shops)
        await fault(shops, "orders", "fail_500")
        order_id = await buy(shops, merchant_id)
        await work_after(shops, A_WHILE)
        assert await _state(shops, order_id) == OrderCopyState.NEEDS_PERSON
        assert await in_shop(shops) == []
        assert await _left(shops) == 2
        # Looking finds none again; the person saw that there is none.
        assert await _person(shops, order_id, "look") == AskedAgain()
        assert await _state(shops, order_id) == OrderCopyState.NEEDS_PERSON
        assert await _person(shops, order_id, "make") == AskedAgain()
        assert await _state(shops, order_id) == OrderCopyState.MADE
        assert await _open_in_shop(shops) == 1
        made = NothingToAsk(OrderCopyState.MADE)
        assert await _person(shops, order_id, "make") == made

    run_shops(database_url, body, BLIND)


@each_guard
def test_the_merchants_word_goes_before_its_count(
    database_url: str, kind: OrderCopies
) -> None:
    async def body(shops: Shops) -> None:
        merchant_id = await live_shop(shops, with_stock(SHIRT, 1))
        await keep_copies(shops)
        await set_stock(shops, SHIRT_S, 0, "held")  # we have not heard
        order_id = await buy(shops, merchant_id)
        assert await _state(shops, order_id) == OrderCopyState.NOT_TAKEN
        assert await in_shop(shops) == []
        await _answer(shops, order_id, "confirm")
        copy = await only_copy(shops, order_id)
        assert copy.state == OrderCopyState.MADE and not copy.takes_stock
        (there,) = await in_shop(shops)
        assert not there.took_stock
        assert await stock_there(shops, SHIRT_S) == 0

    run_shops(database_url, body, kind)


@each_guard
@pytest.mark.parametrize("ends", ["out_of_stock", "timed_out"])
def test_an_order_not_sent_is_cancelled_there(
    database_url: str, kind: OrderCopies, ends: str
) -> None:
    async def body(shops: Shops) -> None:
        order_id = await _shop_of_three(shops)
        if ends == "out_of_stock":
            await _answer(shops, order_id, "out_of_stock")
        else:
            await work_after(shops, TIME_TO_CONFIRM)
        assert await _state(shops, order_id) == OrderCopyState.CANCELLED
        (there,) = await in_shop(shops)
        assert there.cancelled
        if ends == "out_of_stock":
            # It is not there, so it does not come back, and what the shop took off for
            # us corrects nothing.
            assert await stock_there(shops, SHIRT_S) == 2
            assert await _left(shops) == 0
            await set_stock(shops, SHIRT_S, 1)
            await work(shops)
            assert await _left(shops) == 1
        else:
            assert await stock_there(shops, SHIRT_S) == 3
            assert await _left(shops) == 3

    run_shops(database_url, body, kind)


def test_a_confirmed_order_cancelled_before_pickup_is_cancelled_there(
    database_url: str,
) -> None:
    async def body(shops: Shops) -> None:
        order_id = await _shop_of_three(shops)
        await _answer(shops, order_id, "confirm")
        await enter(shops, f"orders/{order_public_id(order_id)}/cancel", {})
        await work(shops)
        assert await _state(shops, order_id) == OrderCopyState.CANCELLED
        assert await stock_there(shops, SHIRT_S) == 3
        assert await _left(shops) == 3

    run_shops(database_url, body, KEYED)


def test_an_order_that_ends_before_it_is_asked_for_is_never_there(
    database_url: str,
) -> None:
    async def body(shops: Shops) -> None:
        merchant_id = await live_shop(shops, with_stock(SHIRT, 3))
        await keep_copies(shops)
        await fault(shops, "orders", "rate_limited")
        order_id = await buy(shops, merchant_id)
        await _answer(shops, order_id, "out_of_stock")
        assert await _state(shops, order_id) == OrderCopyState.ASKED
        await work_after(shops, A_WHILE)
        assert await _state(shops, order_id) == OrderCopyState.NOT_WANTED
        assert await in_shop(shops) == []

    run_shops(database_url, body, KEYED)


@each_guard
def test_an_order_that_ends_while_its_answer_is_lost_is_cancelled_there(
    database_url: str, kind: OrderCopies
) -> None:
    async def body(shops: Shops) -> None:
        merchant_id = await live_shop(shops, with_stock(SHIRT, 3))
        await keep_copies(shops)
        await fault(shops, "orders", "timeout_after_work")
        order_id = await buy(shops, merchant_id)
        await work_after(shops, TIME_TO_CONFIRM)
        await work_after(shops, A_WHILE)
        assert await _state(shops, order_id) == OrderCopyState.CANCELLED
        assert await _open_in_shop(shops) == 0
        assert await stock_there(shops, SHIRT_S) == 3
        assert await _left(shops) == 3

    run_shops(database_url, body, kind)


def test_a_shop_that_only_records_leaves_the_stock_to_its_merchant(
    database_url: str,
) -> None:
    async def body(shops: Shops) -> None:
        order_id = await _shop_of_three(shops)
        assert await _state(shops, order_id) == OrderCopyState.MADE
        assert await stock_there(shops, SHIRT_S) == 3
        assert await _left(shops) == 2
        await _answer(shops, order_id, "confirm")
        assert await _left(shops) == 3

    run_shops(database_url, body, RECORDS)


def test_a_refused_key_fails_the_copy_and_not_the_order(database_url: str) -> None:
    async def body(shops: Shops) -> None:
        merchant_id = await live_shop(shops, with_stock(SHIRT, 3))
        await keep_copies(shops)
        await new_write_key(shops)  # which nobody gave us
        order_id = await buy(shops, merchant_id)
        assert await _state(shops, order_id) == OrderCopyState.FAILED
        assert await _left(shops) == 2
        await keep_copies(shops)
        assert await _person(shops, order_id, "make") == AskedAgain()
        assert await _state(shops, order_id) == OrderCopyState.MADE
        assert await _left(shops) == 2

    run_shops(database_url, body, KEYED)


def test_a_shop_that_removed_our_app_keeps_its_orders(database_url: str) -> None:
    async def body(shops: Shops) -> None:
        order_id = await _shop_of_three(shops)
        await uninstall(shops)
        await work(shops)
        await work_after(shops, TIME_TO_CONFIRM)
        # We may not write there any more, so it is the merchant's to cancel.
        assert await _state(shops, order_id) == OrderCopyState.NEEDS_PERSON
        assert await _open_in_shop(shops) == 1

    run_shops(database_url, body, KEYED)


async def _switch(shops: Shops, shop: str, write_key: str, *, copies: bool) -> str:
    """What the command line says to `copies … on|off`."""
    settings = dataclasses.replace(
        load_settings({"DATABASE_URL": shops.url}), secret_keys=KEYS
    )
    async with await connect(shops.url) as conn, transaction(conn):
        return await switch_copies(
            conn,
            settings,
            shops.app.name,
            shop,
            write_key,
            shops.clock[0],
            shops.rng,
            copies=copies,
        )


def test_copies_are_turned_on_with_a_key_and_off_without(database_url: str) -> None:
    async def body(shops: Shops) -> None:
        merchant_id = await live_shop(shops, with_stock(SHIRT, 5))
        assert await _switch(shops, "other.example", "", copies=True) == "no such shop"
        refused = await _switch(shops, SHOP, "", copies=True)
        assert refused == "SHOP_WRITE_KEY is not set, and we hold no key"
        write_key = await new_write_key(shops)
        assert await _switch(shops, SHOP, write_key, copies=True) == "switched"
        await buy(shops, merchant_id)
        assert await _switch(shops, SHOP, "", copies=False) == "switched"
        await buy(shops, merchant_id)
        assert await _switch(shops, SHOP, "", copies=True) == "switched"
        await buy(shops, merchant_id)
        assert len(await in_shop(shops)) == 2
        await uninstall(shops)
        await work(shops)
        gone = await _switch(shops, SHOP, write_key, copies=True)
        assert gone == "the shop does not have our app"

    run_shops(database_url, body, KEYED)


def test_copies_are_not_turned_on_where_the_platform_takes_none(
    database_url: str,
) -> None:
    async def body(shops: Shops) -> None:
        await live_shop(shops, with_stock(SHIRT, 3))
        refused = await _switch(shops, SHOP, "a-key", copies=True)
        assert refused == "its platform takes no orders from us"

    run_shops(database_url, body)

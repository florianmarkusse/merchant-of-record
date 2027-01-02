"""An order of ours kept in its merchant's shop too (docs/design-in-shop.md §4)."""

import dataclasses
import random
from datetime import timedelta

import msgspec
import pytest
from postgresql_kit.connection import transaction
from postgresql_kit.rows import has_row

from mor.audit import ActorKind
from mor.checkout import addresses
from mor.config import load_settings
from mor.db.connect import Connection, connect
from mor.dev_vendors.shop import OrderBody
from mor.ids import MerchantSku, OrderId, ShopDomain
from mor.messaging.guard import DuplicateGuard
from mor.order_copies.flow import (
    AskedAgain,
    Copying,
    NothingToAsk,
    Retry,
    ask_again,
    prepare_copy,
)
from mor.order_copies.records import Keeping, OrderCopyState
from mor.order_copies.store import store_keeping
from mor.orders.confirmations import (
    TIME_TO_CONFIRM,
    Confirmation,
    read_confirmation,
)
from mor.orders.records import ConfirmationState
from mor.public_ids import merchant_public_id, order_public_id
from mor.shipments.store import order_shipment
from mor.shops.__main__ import switch_copies
from mor.shops.records import CopyStock, OrderCopies
from mor.shops.store import keep_write_key, lock_connection
from tests.flow.storefront_actions import BUYERS_ADDRESS
from tests.flow.taking_checks import check_takings, check_what_is_left, left_now
from tests.helpers import KEYS
from tests.races import waits_holding_nothing
from tests.shops.catalog import goods, open_shop, put, set_stock, with_stock
from tests.shops.copies import (
    in_shop,
    keep_copies,
    new_write_key,
    only_copy,
    stock_there,
)
from tests.shops.pages import enter, fetch, send
from tests.shops.support import (
    SHOP,
    STAFF,
    Shops,
    fault,
    install,
    link,
    open_app,
    run_shops,
    the_connection,
    uninstall,
    work,
    work_after,
)
from tests.storefront.support import (
    buy,
    live_shop,
    sell_abroad,
    variant_of,
)


S = MerchantSku("LIN-S")
SHIRT = goods("p-1", S)
SHIRT_S = SHIRT.sizes[0].platform_variant_id
KEYED = OrderCopies(CopyStock.TAKES_STOCK, DuplicateGuard.VENDOR_CONSTRAINT)
LISTED = OrderCopies(CopyStock.TAKES_STOCK, DuplicateGuard.COMPENSABLE)
BLIND = OrderCopies(CopyStock.TAKES_STOCK, DuplicateGuard.NONE)
RECORDS = OrderCopies(CopyStock.RECORDS_ONLY, DuplicateGuard.VENDOR_CONSTRAINT)
SCARF_SKU = MerchantSku("SCARF")
SCARF = goods("p-2", SCARF_SKU)
OTHER_SHOP = ShopDomain("other.example")
SAME_SITE = {"origin": "http://mor"}
WAITS = Keeping.ONCE_CONFIRMED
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
    database_url: str, kind: OrderCopies, rng: random.Random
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

    run_shops(database_url, body, rng, kind)


def test_goods_a_copy_took_count_until_the_shops_number_is_read_again(
    database_url: str,
    rng: random.Random,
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

    run_shops(database_url, body, rng, KEYED)


def test_a_shop_gets_none_while_it_is_off_or_its_platform_takes_none(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(shops: Shops) -> None:
        merchant_id = await live_shop(shops, with_stock(SHIRT, 3))
        await buy(shops, merchant_id)
        await keep_copies(shops)
        await keep_copies(shops, keeping=Keeping.OURS_ALONE)
        await buy(shops, merchant_id)
        assert await in_shop(shops) == []

    run_shops(database_url, body, rng, KEYED)


def test_a_platform_that_takes_no_orders_gets_none(
    database_url: str, rng: random.Random
) -> None:
    async def body(shops: Shops) -> None:
        merchant_id = await live_shop(shops, with_stock(SHIRT, 3))
        shop = await the_connection(shops)
        now, rng = shops.clock[0], shops.rng
        # As if it took them when its merchant chose so.
        async with await connect(shops.url) as conn, transaction(conn):
            connection = await lock_connection(conn, KEYS, shop.id)
            await keep_write_key(conn, KEYS, connection, "a-key", rng)
            await store_keeping(conn, shop.id, WAITS, STAFF, now)
        await buy(shops, merchant_id)
        assert await in_shop(shops) == []

    run_shops(database_url, body, rng)


@each_guard
def test_a_lost_answer_leaves_one_order(
    database_url: str, kind: OrderCopies, rng: random.Random
) -> None:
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

    run_shops(database_url, body, rng, kind)


def test_a_lost_request_nothing_guards_waits_for_a_person(
    database_url: str, rng: random.Random
) -> None:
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

    run_shops(database_url, body, rng, BLIND)


@each_guard
def test_the_merchants_word_goes_before_its_count(
    database_url: str, kind: OrderCopies, rng: random.Random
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

    run_shops(database_url, body, rng, kind)


@each_guard
@pytest.mark.parametrize("ends", ["out_of_stock", "timed_out"])
def test_an_order_not_sent_is_cancelled_there(
    database_url: str, kind: OrderCopies, ends: str, rng: random.Random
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

    run_shops(database_url, body, rng, kind)


def test_a_confirmed_order_cancelled_before_pickup_is_cancelled_there(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(shops: Shops) -> None:
        order_id = await _shop_of_three(shops)
        await _answer(shops, order_id, "confirm")
        await enter(shops, f"orders/{order_public_id(order_id)}/cancel", {})
        await work(shops)
        assert await _state(shops, order_id) == OrderCopyState.CANCELLED
        assert await stock_there(shops, SHIRT_S) == 3
        assert await _left(shops) == 3

    run_shops(database_url, body, rng, KEYED)


def test_an_order_that_ends_before_it_is_asked_for_is_never_there(
    database_url: str,
    rng: random.Random,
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

    run_shops(database_url, body, rng, KEYED)


@each_guard
def test_an_order_that_ends_while_its_answer_is_lost_is_cancelled_there(
    database_url: str, kind: OrderCopies, rng: random.Random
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

    run_shops(database_url, body, rng, kind)


def test_a_shop_that_only_records_leaves_the_stock_to_its_merchant(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(shops: Shops) -> None:
        order_id = await _shop_of_three(shops)
        assert await _state(shops, order_id) == OrderCopyState.MADE
        assert await stock_there(shops, SHIRT_S) == 3
        assert await _left(shops) == 2
        await _answer(shops, order_id, "confirm")
        assert await _left(shops) == 3

    run_shops(database_url, body, rng, RECORDS)


def test_a_refused_key_fails_the_copy_and_not_the_order(
    database_url: str, rng: random.Random
) -> None:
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

    run_shops(database_url, body, rng, KEYED)


def test_a_shop_that_removed_our_app_keeps_its_orders(
    database_url: str, rng: random.Random
) -> None:
    async def body(shops: Shops) -> None:
        order_id = await _shop_of_three(shops)
        await uninstall(shops)
        await work(shops)
        await work_after(shops, TIME_TO_CONFIRM)
        # We may not write there any more, so it is the merchant's to cancel.
        assert await _state(shops, order_id) == OrderCopyState.NEEDS_PERSON
        assert await _open_in_shop(shops) == 1

    run_shops(database_url, body, rng, KEYED)


async def _switch(shops: Shops, shop: str, write_key: str, keeping: Keeping) -> str:
    """What the command line says to `copies`."""
    settings = dataclasses.replace(
        load_settings({"DATABASE_URL": shops.url}), secret_keys=KEYS
    )
    async with await connect(shops.url) as conn, transaction(conn):
        return await switch_copies(
            conn,
            settings,
            shops.app.name,
            shop,
            keeping,
            write_key,
            shops.clock[0],
            shops.rng,
        )


def test_copies_are_turned_on_with_a_key_and_off_without(
    database_url: str, rng: random.Random
) -> None:
    async def body(shops: Shops) -> None:
        merchant_id = await live_shop(shops, with_stock(SHIRT, 5))
        assert await _switch(shops, "other.example", "", WAITS) == "no such shop"
        refused = await _switch(shops, SHOP, "", WAITS)
        assert refused == "SHOP_WRITE_KEY is not set, and we hold no key"
        write_key = await new_write_key(shops)
        assert await _switch(shops, SHOP, write_key, WAITS) == "switched"
        await buy(shops, merchant_id)
        assert await _switch(shops, SHOP, "", Keeping.OURS_ALONE) == "switched"
        await buy(shops, merchant_id)
        assert await _switch(shops, SHOP, "", WAITS) == "switched"
        await buy(shops, merchant_id)
        assert len(await in_shop(shops)) == 2
        await uninstall(shops)
        await work(shops)
        gone = await _switch(shops, SHOP, write_key, WAITS)
        assert gone == "the shop does not have our app"

    run_shops(database_url, body, rng, KEYED)


def test_copies_are_not_turned_on_where_the_platform_takes_none(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(shops: Shops) -> None:
        await live_shop(shops, with_stock(SHIRT, 3))
        refused = await _switch(shops, SHOP, "a-key", WAITS)
        assert refused == "its platform takes no orders from us"

    run_shops(database_url, body, rng)


def test_a_label_waits_for_no_stock_that_the_platform_never_takes(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(shops: Shops) -> None:
        await live_shop(shops, with_stock(SHIRT, 3))
        refused = await _switch(shops, SHOP, "a-key", Keeping.ONCE_TAKEN)
        assert refused == "its platform takes no stock for our orders"

    run_shops(database_url, body, rng, RECORDS)


async def _confirmation(shops: Shops, order_id: OrderId) -> Confirmation | None:
    async with await connect(shops.url) as conn:
        return await read_confirmation(conn, order_id)


async def _shipments(shops: Shops, order_id: OrderId) -> int:
    """Whose label is booked, or tried: there is no carrier here."""
    async with await connect(shops.url) as conn:
        return 0 if await order_shipment(conn, order_id) is None else 1


@each_guard
def test_a_label_is_booked_once_the_shop_took_the_goods(
    database_url: str, kind: OrderCopies, rng: random.Random
) -> None:
    async def body(shops: Shops) -> None:
        merchant_id = await live_shop(shops, with_stock(SHIRT, 3))
        await keep_copies(shops, keeping=Keeping.ONCE_TAKEN)
        order_id = await buy(shops, merchant_id)
        stands = await _confirmation(shops, order_id)
        assert stands is not None and stands.state == ConfirmationState.CONFIRMED
        assert stands.decided_by_kind == ActorKind.SYSTEM
        assert await _shipments(shops, order_id) == 1
        assert await _left(shops) == 2
        page = (await fetch(shops, "orders")).text
        assert "Your shop took these off its stock itself." in page
        assert "No order waits for you" in page
        # What it finds missing it cancels, and its buyer has the money back.
        await enter(shops, f"orders/{order_public_id(order_id)}/cancel", {})
        await work(shops)
        assert await _state(shops, order_id) == OrderCopyState.CANCELLED
        assert await _left(shops) == 3

    run_shops(database_url, body, rng, kind)


@each_guard
def test_where_the_shop_has_too_few_the_order_waits_for_its_merchant(
    database_url: str, kind: OrderCopies, rng: random.Random
) -> None:
    async def body(shops: Shops) -> None:
        merchant_id = await live_shop(shops, with_stock(SHIRT, 1))
        await keep_copies(shops, keeping=Keeping.ONCE_TAKEN)
        await set_stock(shops, SHIRT_S, 0, "held")  # we have not heard
        order_id = await buy(shops, merchant_id)
        stands = await _confirmation(shops, order_id)
        assert stands is not None
        assert stands.state == ConfirmationState.AWAITING_MERCHANT
        assert await _shipments(shops, order_id) == 0
        assert (
            "Your shop counts too few of these." in (await fetch(shops, "orders")).text
        )
        await _answer(shops, order_id, "confirm")
        assert await _shipments(shops, order_id) == 1
        page = (await fetch(shops, "orders")).text
        assert "correct the count in your shop" in page
        stands = await _confirmation(shops, order_id)
        assert stands is not None
        assert stands.decided_by_kind == ActorKind.MERCHANT_SHOP

    run_shops(database_url, body, rng, kind)


@each_guard
def test_goods_taken_while_the_answer_was_lost_book_the_label_once_it_is_known(
    database_url: str, kind: OrderCopies, rng: random.Random
) -> None:
    async def body(shops: Shops) -> None:
        merchant_id = await live_shop(shops, with_stock(SHIRT, 3))
        await keep_copies(shops, keeping=Keeping.ONCE_TAKEN)
        await fault(shops, "orders", "timeout_after_work")
        order_id = await buy(shops, merchant_id)
        assert await _shipments(shops, order_id) == 0
        await work_after(shops, A_WHILE)
        stands = await _confirmation(shops, order_id)
        assert stands is not None and stands.state == ConfirmationState.CONFIRMED
        assert await _shipments(shops, order_id) == 1

    run_shops(database_url, body, rng, kind)


def test_an_order_keeps_to_what_its_shop_had_chosen_as_it_was_made(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(shops: Shops) -> None:
        merchant_id = await live_shop(shops, with_stock(SHIRT, 3))
        await keep_copies(shops)
        await fault(shops, "orders", "rate_limited")
        order_id = await buy(shops, merchant_id)
        await keep_copies(shops, keeping=Keeping.ONCE_TAKEN)
        await work_after(shops, A_WHILE)
        assert await _state(shops, order_id) == OrderCopyState.MADE
        stands = await _confirmation(shops, order_id)
        assert stands is not None
        assert stands.state == ConfirmationState.AWAITING_MERCHANT

    run_shops(database_url, body, rng, KEYED)


def test_an_order_of_two_shops_waits_until_both_took_their_goods(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(shops: Shops) -> None:
        merchant_id = await open_shop(shops, with_stock(SHIRT, 3))
        await link(shops, merchant_id, OTHER_SHOP)
        await install(shops, OTHER_SHOP)
        await put(shops, with_stock(SCARF, 3), "once", OTHER_SHOP)
        assert (await open_app(shops, OTHER_SHOP)).status_code == 200
        await work(shops)
        await sell_abroad(shops, merchant_id)
        await keep_copies(shops, keeping=Keeping.ONCE_TAKEN)
        await keep_copies(shops, OTHER_SHOP)
        both = {S: 1, SCARF_SKU: 1}
        waits = await buy(shops, merchant_id, both)
        stands = await _confirmation(shops, waits)
        assert stands is not None
        assert stands.state == ConfirmationState.AWAITING_MERCHANT
        await keep_copies(shops, OTHER_SHOP, Keeping.ONCE_TAKEN)
        taken = await buy(shops, merchant_id, both)
        stands = await _confirmation(shops, taken)
        assert stands is not None and stands.state == ConfirmationState.CONFIRMED
        assert await _shipments(shops, taken) == 1

    run_shops(database_url, body, rng, KEYED)


def test_a_merchant_chooses_on_its_page_where_its_orders_are(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(shops: Shops) -> None:
        merchant_id = await live_shop(shops, with_stock(SHIRT, 5))
        page = (await fetch(shops, "keeping")).text
        assert "Only here" in page and "Orders in your shop" in page
        chosen = {"keeping": "once_taken"}
        refused = await send(shops, "keeping", chosen)
        assert refused.status_code == 422
        assert "give us a key of your shop" in refused.text
        assert (await send(shops, "keeping", {"keeping": "x"})).status_code == 422
        write_key = await new_write_key(shops)
        saved = await enter(shops, "keeping", chosen | {"write_key": write_key})
        assert "Saved: it holds for each order from now." in saved
        assert "Leave this empty to keep it." in saved and write_key not in saved
        order_id = await buy(shops, merchant_id)
        assert await _shipments(shops, order_id) == 1
        await enter(shops, "keeping", {"keeping": "ours_alone"})
        order_id = await buy(shops, merchant_id)
        assert await _shipments(shops, order_id) == 0
        assert len(await in_shop(shops)) == 1

    run_shops(database_url, body, rng, KEYED)


def test_a_shop_whose_platform_takes_no_orders_has_no_such_page(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(shops: Shops) -> None:
        await live_shop(shops, with_stock(SHIRT, 5))
        assert (await fetch(shops, "keeping")).status_code == 404
        sent = {"keeping": "once_confirmed", "write_key": "a-key"}
        assert (await send(shops, "keeping", sent)).status_code == 404
        assert "Orders in your shop" not in (await fetch(shops, "orders")).text

    run_shops(database_url, body, rng)


def test_a_merchant_that_reconnects_is_asked_for_a_new_key(
    database_url: str, rng: random.Random
) -> None:
    async def body(shops: Shops) -> None:
        await live_shop(shops, with_stock(SHIRT, 5))
        await keep_copies(shops)
        await uninstall(shops)
        await work(shops)
        await install(shops)
        assert (await open_app(shops)).status_code == 200
        assert "we have no key of it" in (await fetch(shops, "keeping")).text

    run_shops(database_url, body, rng, KEYED)


def test_a_merchant_asks_again_for_a_copy_its_shop_refused(
    database_url: str, rng: random.Random
) -> None:
    async def body(shops: Shops) -> None:
        merchant_id = await live_shop(shops, with_stock(SHIRT, 3))
        await keep_copies(shops)
        await new_write_key(shops)  # which nobody gave us
        order_id = await buy(shops, merchant_id)
        copy = await only_copy(shops, order_id)
        assert "our key is refused" in (await fetch(shops, "orders")).text
        write_key = await new_write_key(shops)
        await enter(shops, "keeping", {"keeping": "once_taken", "write_key": write_key})
        path = f"orders/{order_public_id(order_id)}/copy"
        ask = {"copy": str(copy.id), "how": "make"}
        # Of another order, whoever's it is, it is no copy.
        other = await buy(shops, merchant_id)
        wrong = f"orders/{order_public_id(other)}/copy"
        assert (await send(shops, wrong, ask)).status_code == 404
        assert "We are asking your shop" in await enter(shops, path, ask)
        await work(shops)
        assert await _state(shops, order_id) == OrderCopyState.MADE
        assert "that is settled already" in await enter(shops, path, ask)

    run_shops(database_url, body, rng, KEYED)


def test_staff_make_a_copy_that_nobody_knows_of(
    database_url: str, rng: random.Random
) -> None:
    async def body(shops: Shops) -> None:
        merchant_id = await live_shop(shops, with_stock(SHIRT, 3))
        await keep_copies(shops)
        await fault(shops, "orders", "fail_500")
        order_id = await buy(shops, merchant_id)
        await work_after(shops, A_WHILE)
        copy = await only_copy(shops, order_id)
        control = shops.wired.control
        url = f"http://mor/staff/merchants/{merchant_public_id(merchant_id)}"
        assert "Orders its shop may lack" in (await control.get(url)).text
        assert (
            "only if it does not have this order"
            not in (await fetch(shops, "orders")).text
        )  # until it is to be sent
        await _answer(shops, order_id, "confirm")
        assert (
            "only if it does not have this order" in (await fetch(shops, "orders")).text
        )
        form = {"copy": str(copy.id), "how": "make"}
        assert (await control.post(f"{url}/copy", data=form)).status_code == 403
        sent = await control.post(f"{url}/copy", data=form, headers=SAME_SITE)
        assert sent.status_code == 303, sent.text
        await work(shops)
        assert await _state(shops, order_id) == OrderCopyState.MADE
        assert "Orders its shop may lack" not in (await control.get(url)).text

    run_shops(database_url, body, rng, BLIND)


def test_a_copy_locks_the_shops_connection_before_its_order(
    database_url: str, rng: random.Random
) -> None:
    """Pinned: every step that takes both does so in that order."""

    async def body(shops: Shops) -> None:
        order_id = await _shop_of_three(shops)
        copy_id = (await only_copy(shops, order_id)).id
        connection_id = (await the_connection(shops)).id

        async def prepares(conn: Connection) -> None:
            await prepare_copy(conn, Copying(copy_id, KEYS), shops.clock[0], shops.rng)

        async def order_is_free(conn: Connection) -> bool:
            return await has_row(
                conn,
                "SELECT 1 FROM order_ WHERE id = %(id)s FOR UPDATE SKIP LOCKED",
                {"id": order_id},
            )

        await waits_holding_nothing(
            shops.url,
            lambda conn: lock_connection(conn, KEYS, connection_id),
            prepares,
            order_is_free,
        )

    run_shops(database_url, body, rng, KEYED)

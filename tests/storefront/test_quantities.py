"""How many a storefront sells, and what a payment takes of it
(docs/design-storefront.md §7)."""

import uuid
from dataclasses import replace
from datetime import timedelta

import pytest
from postgresql_kit.connection import transaction
from postgresql_kit.rows import all_values, one_value

from mor.catalog.entering import lock_entry_by_hand
from mor.catalog.needs import Need
from mor.catalog.quantities import (
    NoSuchVariant,
    QuantitySet,
    SoldSince,
    set_storefront_quantity,
    shown_quantity,
)
from mor.checkout.records import CheckoutSession
from mor.db.connect import Connection, connect
from mor.ids import CheckoutSessionId, MerchantId, MerchantSku, VariantId
from mor.payments.attempts import TIME_TO_PAY
from mor.payments.flow import NotPayable, Paying, pay
from mor.storefront.selling import BUYER, LinesRefused, NotSellable, TooFew
from tests.flow.entering_actions import MERCHANT
from tests.flow.storefront_actions import (
    CART_URL,
    answer_payments,
    cart_of_one,
    first_option,
    pay_for,
    set_number,
)
from tests.flow.taking_checks import check_takings, left_now
from tests.races import second_waits
from tests.shops.catalog import delete, goods, put, set_stock, sharing, with_stock
from tests.shops.support import (
    Shops,
    ask_redaction,
    the_connection,
    uninstall,
    work,
    work_after,
)
from tests.storefront.support import (
    cart_with,
    check_out,
    live_shop,
    quote,
    run_shops,
    variant_of,
)


S, M = MerchantSku("LIN-S"), MerchantSku("LIN-M")
SHIRT = goods("p-1", S, M)  # five of each
SHIRT_S = SHIRT.sizes[0].platform_variant_id
CAN, SOLD_OUT = "a checkout can be paid", "no payment: sold out"


async def _checkout(
    shops: Shops, merchant_id: MerchantId, quantity: int = 1, sku: MerchantSku = S
) -> CheckoutSessionId:
    started = await check_out(
        shops, await cart_with(shops, merchant_id, {sku: quantity})
    )
    assert isinstance(started, CheckoutSession), started
    await quote(shops, started.id)
    return started.id


async def _pay(shops: Shops, session_id: CheckoutSessionId) -> str:
    async with await connect(shops.url) as conn:
        ended = await pay_for(conn, session_id, shops.clock[0], shops.rng)
        await check_takings(conn)
    return ended


async def _left(shops: Shops, sku: MerchantSku = S) -> int | None:
    async with await connect(shops.url) as conn:
        return await left_now(conn, await variant_of(conn, sku))


async def _say(shops: Shops, sku: MerchantSku | None, quantity: int | None) -> None:
    """How many of it the merchant lets us sell; None: of each of the shop's."""
    connection = await the_connection(shops)
    async with await connect(shops.url) as conn:
        variant_id = None if sku is None else await variant_of(conn, sku)
        await set_number(
            conn, connection.id, variant_id, quantity, shops.clock[0], shops.rng
        )


async def _psp_says(shops: Shops, outcome: str) -> None:
    """Of the one payment that waits for its buyer."""
    await work(shops)
    async with await connect(shops.url) as conn:
        payment_id = await one_value(
            conn,
            "SELECT id FROM fake_vendor.psp_fake_payment"
            " WHERE status = 'requires_action'",
            {},
            str,
        )
    answer = await shops.wired.control.post(
        f"http://mor/_fake/psp/acct/payments/{payment_id}/release",
        json={"outcome": outcome},
    )
    assert answer.status_code == 200, answer.text
    await work(shops)


@pytest.mark.parametrize("by", ["stock", "a number", "pool"])
def test_of_two_buyers_who_pay_at_once_for_the_last_one_the_second_is_refused(
    database_url: str, by: str
) -> None:
    async def body(shops: Shops) -> None:
        shirt = sharing(SHIRT, 1) if by == "pool" else with_stock(SHIRT, 1)
        merchant_id = await live_shop(shops, shirt)
        if by == "a number":
            await _say(shops, S, 1)
        first = await _checkout(shops, merchant_id)
        second = await _checkout(shops, merchant_id, sku=M if by == "pool" else S)
        ended: list[object] = []

        async def pays(conn: Connection, session_id: CheckoutSessionId) -> None:
            option = await first_option(conn, session_id)
            now, rng = shops.clock[0], shops.rng
            ended.append(
                await pay(conn, session_id, option, "card", CART_URL, BUYER, now, rng)
            )

        await second_waits(
            shops.url,
            lambda conn: pays(conn, first),
            lambda conn: pays(conn, second),
        )
        assert isinstance(ended[0], Paying), ended
        assert ended[1] == NotPayable("sold_out")
        assert await _left(shops) == 0

    run_shops(database_url, body)


@pytest.mark.parametrize("outcome", ["declined", "expired"])
def test_a_payment_that_fails_gives_back_what_it_took(
    database_url: str, outcome: str
) -> None:
    async def body(shops: Shops) -> None:
        merchant_id = await live_shop(shops, with_stock(SHIRT, 1))
        first = await _checkout(shops, merchant_id)
        second = await _checkout(shops, merchant_id)
        assert await _pay(shops, first) == CAN
        assert await _pay(shops, second) == SOLD_OUT
        await _psp_says(shops, outcome)
        assert await _pay(shops, second) == CAN
        await _psp_says(shops, "paid")
        assert await _pay(shops, first) == SOLD_OUT

    run_shops(database_url, body)


def test_a_payment_its_buyer_left_open_gives_back_what_it_took_after_half_an_hour(
    database_url: str,
) -> None:
    async def body(shops: Shops) -> None:
        merchant_id = await live_shop(shops, with_stock(SHIRT, 1))
        first = await _checkout(shops, merchant_id)
        assert await _pay(shops, first) == CAN
        await work(shops)
        await work_after(shops, TIME_TO_PAY - timedelta(minutes=1))
        assert await _left(shops) == 0
        await work_after(shops, timedelta(minutes=1))
        assert await _left(shops) == 1
        assert await _pay(shops, await _checkout(shops, merchant_id)) == CAN

    run_shops(database_url, body)


def test_a_sold_out_checkout_says_so_and_leads_back_to_the_cart(
    database_url: str,
) -> None:
    async def body(shops: Shops) -> None:
        merchant_id = await live_shop(shops, with_stock(SHIRT, 1))
        first = await _checkout(shops, merchant_id)
        second = await _checkout(shops, merchant_id)
        assert await _pay(shops, first) == CAN
        page = f"http://mor/c/cs_{second.hex}"
        async with await connect(shops.url) as conn:
            option = await first_option(conn, second)
        sent = await shops.wired.control.post(
            f"{page}/pay",
            data={"option": option, "method": "card"},
            headers={"origin": "http://mor"},
        )
        assert sent.status_code == 303
        shown = await shops.wired.control.get(page)
        assert "enough left of something in this order" in shown.text
        assert f'href="{CART_URL}"' in shown.text

    run_shops(database_url, body)


def test_what_our_buyers_took_of_the_stock_is_no_more_offered(
    database_url: str,
) -> None:
    async def body(shops: Shops) -> None:
        merchant_id = await live_shop(shops, with_stock(SHIRT, 3))
        assert await _pay(shops, await _checkout(shops, merchant_id, 2)) == CAN
        async with await connect(shops.url) as conn:
            small = await variant_of(conn, S)
        two = await cart_with(shops, merchant_id, {S: 2})
        assert await check_out(shops, two) == LinesRefused((TooFew(small, 1),))
        assert await _pay(shops, await _checkout(shops, merchant_id)) == CAN
        one = await cart_with(shops, merchant_id, {S: 1})
        refused = LinesRefused((NotSellable(small, (Need.STOCK,)),))
        assert await check_out(shops, one) == refused

    run_shops(database_url, body)


def test_a_number_holds_whatever_the_shops_stock_says_until_it_is_taken_back(
    database_url: str,
) -> None:
    async def body(shops: Shops) -> None:
        merchant_id = await live_shop(shops, with_stock(SHIRT, 0))
        assert await _left(shops) == 0
        await _say(shops, S, 2)
        assert await _pay(shops, await _checkout(shops, merchant_id)) == CAN
        await set_stock(shops, SHIRT_S, 7)
        await work(shops)
        assert await _left(shops) == 1
        # So many more from now, beside what is paid for.
        await _say(shops, S, 2)
        assert await _left(shops) == 2
        await _say(shops, S, None)
        assert await _left(shops) == 7

    run_shops(database_url, body)


def test_a_variants_own_number_goes_before_its_shops(database_url: str) -> None:
    async def body(shops: Shops) -> None:
        merchant_id = await live_shop(shops, SHIRT)
        await _say(shops, None, 3)
        assert (await _left(shops, S), await _left(shops, M)) == (3, 3)
        assert await _pay(shops, await _checkout(shops, merchant_id, 2)) == CAN
        assert (await _left(shops, S), await _left(shops, M)) == (1, 3)
        await _say(shops, S, 0)
        assert (await _left(shops, S), await _left(shops, M)) == (0, 3)
        await _say(shops, S, None)
        assert await _left(shops, S) == 1

    run_shops(database_url, body)


def test_a_number_is_refused_once_a_buyer_took_some_since_it_was_shown(
    database_url: str,
) -> None:
    async def body(shops: Shops) -> None:
        merchant_id = await live_shop(shops, SHIRT)
        connection = await the_connection(shops)
        now, rng = shops.clock[0], shops.rng
        async with await connect(shops.url) as conn:
            small, medium = await variant_of(conn, S), await variant_of(conn, M)

            async def send(variant_id: VariantId | None, seen: str) -> object:
                async with transaction(conn):
                    entry = await lock_entry_by_hand(conn, merchant_id)
                    return await set_storefront_quantity(
                        conn,
                        entry,
                        connection.id,
                        variant_id,
                        4,
                        seen,
                        MERCHANT,
                        now,
                        rng,
                    )

            of_small = await shown_quantity(conn, connection.id, small)
            of_medium = await shown_quantity(conn, connection.id, medium)
            of_each = await shown_quantity(conn, connection.id, None)
            assert await _pay(shops, await _checkout(shops, merchant_id)) == CAN
            assert await send(small, of_small) == SoldSince()
            assert await send(None, of_each) == SoldSince()
            assert await send(medium, of_medium) == QuantitySet()
            assert await send(medium, of_medium) == SoldSince()  # sent twice
            of_small = await shown_quantity(conn, connection.id, small)
            await delete(shops, SHIRT.platform_product_id)
            await work(shops)
            assert await send(small, of_small) == NoSuchVariant()

    run_shops(database_url, body)


@pytest.mark.parametrize("payment_first", [True, False])
def test_a_number_and_a_payment_wait_for_each_other(
    database_url: str, *, payment_first: bool
) -> None:
    async def body(shops: Shops) -> None:
        merchant_id = await live_shop(shops, SHIRT)
        await _say(shops, S, 3)
        session_id = await _checkout(shops, merchant_id)
        connection = await the_connection(shops)
        now, rng = shops.clock[0], shops.rng
        async with await connect(shops.url) as conn:
            small = await variant_of(conn, S)
            seen = await shown_quantity(conn, connection.id, small)
            option = await first_option(conn, session_id)
        ended: list[object] = []

        async def pays(conn: Connection) -> None:
            ended.append(
                await pay(conn, session_id, option, "card", CART_URL, BUYER, now, rng)
            )

        async def says_none(conn: Connection) -> None:
            entry = await lock_entry_by_hand(conn, merchant_id)
            ended.append(
                await set_storefront_quantity(
                    conn, entry, connection.id, small, 0, seen, MERCHANT, now, rng
                )
            )

        if payment_first:
            await second_waits(shops.url, pays, says_none)
            assert isinstance(ended[0], Paying), ended
            assert ended[1] == SoldSince()
        else:
            await second_waits(shops.url, says_none, pays)
            assert ended == [QuantitySet(), NotPayable("sold_out")]

    run_shops(database_url, body)


def test_a_variant_its_shop_brings_back_is_the_same_one_with_what_was_sold_of_it(
    database_url: str,
) -> None:
    async def body(shops: Shops) -> None:
        merchant_id = await live_shop(shops, SHIRT)
        await _say(shops, S, 2)
        waiting = await _checkout(shops, merchant_id)
        assert await _pay(shops, await _checkout(shops, merchant_id)) == CAN
        await delete(shops, SHIRT.platform_product_id)
        await work(shops)
        assert await _pay(shops, waiting) == SOLD_OUT  # it is not there now
        await put(shops, replace(SHIRT, title="Linen shirt, again"))
        await work(shops)
        assert await _left(shops) == 1
        assert await _pay(shops, waiting) == CAN

    run_shops(database_url, body)


def test_a_deleted_shops_numbers_go_and_what_was_sold_of_them_stays(
    database_url: str,
) -> None:
    async def body(shops: Shops) -> None:
        merchant_id = await live_shop(shops, SHIRT)
        await _say(shops, S, 2)
        await _say(shops, None, 4)
        assert await _pay(shops, await _checkout(shops, merchant_id)) == CAN
        await uninstall(shops)
        await ask_redaction(shops)
        await work(shops)
        async with await connect(shops.url) as conn:
            numbers = await one_value(
                conn, "SELECT count(*) FROM storefront_quantity", {}, int
            )
            variants = await one_value(
                conn, "SELECT count(*) FROM shop_variant", {}, int
            )
            taken = await one_value(
                conn,
                "SELECT count(*) FROM stock_taking WHERE quantity_id IS NOT NULL"
                " AND there_were = 2",
                {},
                int,
            )
            assert (numbers, variants, taken) == (0, 0, 1)
            # Its payment runs to its end all the same.
            await answer_payments(conn, shops.wired.control, shops.rng)
        await work(shops)

    run_shops(database_url, body)


def test_mixed_cart_draws_from_one_pool_except_for_reserved_units(
    database_url: str,
) -> None:
    async def body(shops: Shops) -> None:
        merchant_id = await live_shop(shops, sharing(SHIRT, 2))
        cart = await cart_with(shops, merchant_id, {S: 2, M: 1})
        assert isinstance(await check_out(shops, cart), LinesRefused)
        await _say(shops, S, 2)
        started = await check_out(shops, cart)
        assert isinstance(started, CheckoutSession)
        await quote(shops, started.id)
        assert await _pay(shops, started.id) == CAN
        assert await _left(shops, M) == 1
        assert await _left(shops, S) == 0

    run_shops(database_url, body)


def test_a_variant_that_is_gone_goes_on_counting_against_the_pool_it_drew_on(
    database_url: str,
) -> None:
    async def body(shops: Shops) -> None:
        shirt = sharing(SHIRT, 2)
        merchant_id = await live_shop(shops, shirt)
        assert await _pay(shops, await _checkout(shops, merchant_id)) == CAN
        await put(shops, replace(shirt, sizes=shirt.sizes[1:]))
        await work(shops)
        assert await _left(shops, M) == 1
        assert await _pay(shops, await _checkout(shops, merchant_id, sku=M)) == CAN
        assert await _left(shops, M) == 0

    run_shops(database_url, body)


def test_a_shop_that_counts_otherwise_frees_nothing_still_being_paid_for(
    database_url: str,
) -> None:
    async def body(shops: Shops) -> None:
        alone = with_stock(SHIRT, 1)
        merchant_id = await live_shop(shops, alone)
        waiting = await _checkout(shops, merchant_id)
        assert await _pay(shops, await _checkout(shops, merchant_id)) == CAN
        for counted in (sharing(SHIRT, 1), alone):
            await put(shops, counted)
            await work(shops)
            assert await _left(shops, S) == 0
            assert await _pay(shops, waiting) == SOLD_OUT

    run_shops(database_url, body)


def test_a_variant_that_leaves_a_pool_leaves_what_it_took_to_the_others(
    database_url: str,
) -> None:
    async def body(shops: Shops) -> None:
        shirt = sharing(SHIRT, 3)
        merchant_id = await live_shop(shops, shirt)
        assert await _pay(shops, await _checkout(shops, merchant_id)) == CAN
        alone = replace(shirt.sizes[0], pool=None, stock=5)
        await put(shops, replace(shirt, sizes=(alone, *shirt.sizes[1:])))
        await work(shops)
        assert await _left(shops, S) == 4
        assert await _left(shops, M) == 2

    run_shops(database_url, body)


def test_variants_of_one_product_with_one_sku_are_each_sold(database_url: str) -> None:
    async def body(shops: Shops) -> None:
        small, medium = SHIRT.sizes[0], replace(SHIRT.sizes[1], sku=S)
        merchant_id = await live_shop(shops, replace(SHIRT, sizes=(small, medium)))
        now, rng = shops.clock[0], shops.rng
        names: list[str] = []
        async with await connect(shops.url) as conn:
            for variant_id in await all_values(
                conn,
                "SELECT id FROM variant ORDER BY position, id",
                {},
                uuid.UUID,
            ):
                cart_id = await cart_of_one(
                    conn, merchant_id, VariantId(variant_id), now, rng
                )
                started = await check_out(shops, cart_id)
                assert isinstance(started, CheckoutSession), started
                names.extend(line.name for line in started.lines)
        assert names == ["Linen shirt (0)", "Linen shirt (1)"]

    run_shops(database_url, body)

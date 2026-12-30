"""A checkout session from a cart, and paying it (docs/design-storefront.md §6): what
its lines say, what is refused, and what a shop's changes at that moment do."""

from dataclasses import replace

import pytest
from postgresql_kit.connection import transaction

from mor.catalog.categories import choose_category
from mor.catalog.entering import lock_entry_by_hand
from mor.catalog.needs import Need
from mor.catalog.shop_prices import record_tax_setting
from mor.checkout.records import AfterPayment, CheckoutSession
from mor.checkout.sessions import session_by_id
from mor.db.connect import Connection, connect
from mor.ids import CheckoutSessionId, HsCode, MerchantId, MerchantSku, VariantId
from mor.money.amount import Money
from mor.money.currency import Currency
from mor.payments.flow import NotPayable, pay
from mor.shops.records import ConnectionState
from mor.shops.store import end_access, lock_connection
from mor.storefront.selling import (
    BUYER,
    EmptyCart,
    Gone,
    LinesRefused,
    NotSellable,
    NotSelling,
    TooFew,
    TooHeavy,
)
from mor.storefront.settings import pause
from tests.flow.catalog_actions import STAFF, classify, known_products, shown_now
from tests.flow.storefront_actions import (
    CART_URL,
    cart_of_one,
    first_option,
    pay_for,
    put_in_the_cart,
    variants_of,
)
from tests.helpers import KEYS
from tests.races import second_waits
from tests.shops.catalog import delete, goods, one_listing, put, with_stock
from tests.shops.support import (
    Shops,
    install,
    open_app,
    the_connection,
    uninstall,
    work,
)
from tests.storefront.support import (
    CODE,
    cart_with,
    check_out,
    check_out_on,
    live_shop,
    quote,
    run_shops,
    storefront,
    variant_of,
)


S, M = MerchantSku("LIN-S"), MerchantSku("LIN-M")
SHIRT = goods("p-1", S, M)  # five of each
SCARF = goods("p-2", "SCARF")


async def _payable(shops: Shops, merchant_id: MerchantId) -> CheckoutSession:
    """A checkout from a cart, quoted."""
    started = await check_out(shops, await cart_with(shops, merchant_id, {S: 1}))
    assert isinstance(started, CheckoutSession), started
    await quote(shops, started.id)
    return started


async def _pay(shops: Shops, session_id: CheckoutSessionId) -> str:
    async with await connect(shops.url) as conn:
        return await pay_for(conn, session_id, shops.clock[0], shops.rng)


async def _page(shops: Shops, session_id: CheckoutSessionId) -> str:
    answer = await shops.wired.control.get(f"http://mor/c/cs_{session_id.hex}")
    assert answer.status_code == 200, answer.text
    return answer.text


async def _uninstalls(conn: Connection, shops: Shops) -> None:
    """In the caller's transaction, as a refused renewal ends it."""
    connection = await the_connection(shops)
    held = await lock_connection(conn, KEYS, connection.id)
    await end_access(
        conn, held, ConnectionState.UNINSTALLED, STAFF, shops.clock[0], shops.rng
    )


def test_a_session_from_a_cart_says_what_our_catalog_has(database_url: str) -> None:
    async def body(shops: Shops) -> None:
        merchant_id = await live_shop(shops, SHIRT)
        started = await check_out(
            shops, await cart_with(shops, merchant_id, {M: 1, S: 2})
        )
        assert isinstance(started, CheckoutSession), started
        async with await connect(shops.url) as conn:
            stored = await session_by_id(conn, started.id)
            where = await storefront(conn, merchant_id)
        assert stored == started
        assert started.storefront_id == where.id
        assert started.merchant_id == merchant_id
        assert started.after_payment == AfterPayment.OUR_PAGE
        assert started.return_url == started.cancel_url == CART_URL
        # Three of 210 g in the box of 40 g.
        assert started.parcel.weight_g == 670
        first, second = started.lines
        assert (first.merchant_sku, first.quantity) == (M, 1)
        assert (second.merchant_sku, second.quantity) == (S, 2)
        assert second.name == "Linen shirt (0)"
        assert second.unit_price == Money(890_000, Currency.VND)
        assert second.category == "apparel"
        assert second.maker_id is not None
        assert second.customs.description == "Linen shirt"
        assert second.customs.hs_code == CODE
        assert second.customs.origin_country == "VN"
        assert second.customs.weight_g == 210

    run_shops(database_url, body)


def test_what_cannot_be_sold_is_named_line_by_line_and_starts_nothing(
    database_url: str,
) -> None:
    async def body(shops: Shops) -> None:
        merchant_id = await live_shop(shops, SHIRT, SCARF)
        cart_id = await cart_with(
            shops, merchant_id, {S: 2, M: 1, MerchantSku("SCARF"): 1}
        )
        async with await connect(shops.url) as conn:
            small = await variant_of(conn, S)
            medium = await variant_of(conn, M)
            scarf = await variant_of(conn, "SCARF")
        out_of_medium = replace(
            SHIRT,
            sizes=(
                replace(SHIRT.sizes[0], stock=1),
                replace(SHIRT.sizes[1], stock=0),
            ),
        )
        await put(shops, out_of_medium)
        await delete(shops, SCARF.platform_product_id)
        await work(shops)
        assert await check_out(shops, cart_id) == LinesRefused(
            (TooFew(small, 1), NotSellable(medium, (Need.STOCK,)), Gone(scarf))
        )

    run_shops(database_url, body)


def test_an_empty_cart_and_one_too_heavy_for_every_box_start_nothing(
    database_url: str,
) -> None:
    async def body(shops: Shops) -> None:
        merchant_id = await live_shop(shops, with_stock(SHIRT, None))
        empty = await cart_with(shops, merchant_id, {})
        assert await check_out(shops, empty) == EmptyCart()
        heavy = await cart_with(shops, merchant_id, {S: 5})
        assert await check_out(shops, heavy) == TooHeavy(1050)

    run_shops(database_url, body)


def test_a_paused_storefront_starts_no_checkout_and_open_ones_can_still_be_paid(
    database_url: str,
) -> None:
    async def body(shops: Shops) -> None:
        merchant_id = await live_shop(shops, SHIRT)
        started = await _payable(shops, merchant_id)
        async with await connect(shops.url) as conn, transaction(conn):
            entry = await lock_entry_by_hand(conn, merchant_id)
            await pause(conn, entry, STAFF, shops.clock[0])
        cart_id = await cart_with(shops, merchant_id, {S: 1})
        assert await check_out(shops, cart_id) == NotSelling()
        assert await _pay(shops, started.id) == "a checkout can be paid"

    run_shops(database_url, body)


def test_a_checkout_of_a_shop_that_left_cannot_be_paid_also_once_it_is_back(
    database_url: str,
) -> None:
    async def body(shops: Shops) -> None:
        merchant_id = await live_shop(shops, SHIRT)
        started = await _payable(shops, merchant_id)
        assert "take payments right now" not in await _page(shops, started.id)
        await uninstall(shops)
        await work(shops)
        closed = "no payment: the storefront closed"
        assert await _pay(shops, started.id) == closed
        assert "take payments right now" in await _page(shops, started.id)
        await install(shops)
        assert (await open_app(shops)).status_code == 200
        assert await _pay(shops, started.id) == closed

    run_shops(database_url, body)


@pytest.mark.parametrize("step", ["checkout", "pay"])
def test_a_buyers_step_waits_for_a_shop_that_is_leaving_and_is_refused(
    database_url: str, step: str
) -> None:
    async def body(shops: Shops) -> None:
        merchant_id = await live_shop(shops, SHIRT)
        started = await _payable(shops, merchant_id)
        cart_id = await cart_with(shops, merchant_id, {S: 1})
        ended: list[object] = []

        async def leaves(conn: Connection) -> None:
            await _uninstalls(conn, shops)

        async def buys(conn: Connection) -> None:
            if step == "checkout":
                ended.append(await check_out_on(conn, shops, cart_id))
                return
            option = await first_option(conn, started.id)
            now, rng = shops.clock[0], shops.rng
            ended.append(
                await pay(conn, started.id, option, "card", CART_URL, BUYER, now, rng)
            )

        await second_waits(shops.url, leaves, buys)
        if step == "checkout":
            assert ended == [NotSelling()]
        else:
            assert ended == [NotPayable("storefront_closed")]

    run_shops(database_url, body)


@pytest.mark.parametrize("change", ["its category", "its shop's tax setting"])
def test_what_bears_on_a_sale_waits_for_a_checkout_that_is_being_made(
    database_url: str, change: str
) -> None:
    async def body(shops: Shops) -> None:
        merchant_id = await live_shop(shops, SHIRT)
        cart_id = await cart_with(shops, merchant_id, {S: 1})
        connection = await the_connection(shops)
        async with await connect(shops.url) as conn:
            (product_id,) = await known_products(conn)

        async def buys(conn: Connection) -> None:
            started = await check_out_on(conn, shops, cart_id)
            assert isinstance(started, CheckoutSession), started

        async def changes(conn: Connection) -> None:
            if change == "its category":
                now = shops.clock[0]
                await choose_category(conn, product_id, None, 0, STAFF, now)
            else:
                await record_tax_setting(conn, connection.id, include_tax=True)

        await second_waits(shops.url, buys, changes)

    run_shops(database_url, body)


# --- one good in several listings ----------------------------------------------------


def test_the_last_one_of_a_good_is_sold_once_whichever_listing_a_buyer_took(
    database_url: str,
) -> None:
    async def body(shops: Shops) -> None:
        merchant_id = await live_shop(
            shops,
            one_listing("p-1", "TEE", stock=1),
            one_listing("p-2", "TEE", stock=1),
        )
        now, rng = shops.clock[0], shops.rng
        sessions: list[CheckoutSessionId] = []
        async with await connect(shops.url) as conn:
            listings: list[VariantId] = []
            for product_id in await known_products(conn):
                listings.extend(await variants_of(conn, product_id))
            assert len(listings) == 2
            for variant_id in listings:
                cart_id = await cart_of_one(conn, merchant_id, variant_id, now, rng)
                started = await check_out(shops, cart_id)
                assert isinstance(started, CheckoutSession), started
                await quote(shops, started.id)
                sessions.append(started.id)
            both = await cart_of_one(conn, merchant_id, listings[0], now, rng)
            await put_in_the_cart(conn, both, listings[1], 1, now)
            assert isinstance(await check_out(shops, both), LinesRefused)
            first, second = sessions
            assert await pay_for(conn, first, now, rng) == "a checkout can be paid"
            assert await pay_for(conn, second, now, rng) == "no payment: sold out"

    run_shops(database_url, body)


def test_a_good_is_not_sold_while_its_listings_have_different_codes(
    database_url: str,
) -> None:
    async def body(shops: Shops) -> None:
        merchant_id = await live_shop(
            shops, one_listing("p-1", "TEE"), one_listing("p-2", "TEE")
        )
        now, rng = shops.clock[0], shops.rng
        async with await connect(shops.url) as conn:
            product_id = (await known_products(conn))[0]
            shown = await shown_now(conn, product_id)
            assert shown is not None
            await classify(conn, product_id, HsCode("610910"), shown, now, rng)
            (variant_id,) = await variants_of(conn, product_id)
            cart_id = await cart_of_one(conn, merchant_id, variant_id, now, rng)
        refused = await check_out(shops, cart_id)
        assert isinstance(refused, LinesRefused)
        (line,) = refused.lines
        assert isinstance(line, NotSellable)
        assert line.needs == (Need.CLASSIFICATION,)

    run_shops(database_url, body)

"""A merchant whose shop is synced and classified and whose storefront is live, at the
fake platform (docs/design-storefront.md §6). Every shop and person is made up."""

import asyncio
import uuid
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager

import httpx2
from postgresql_kit.connection import transaction
from postgresql_kit.rows import one_value

from mor.catalog.entering import lock_entry_by_hand
from mor.checkout.addresses import parse_address
from mor.checkout.flow import submit_address
from mor.checkout.records import CheckoutSession
from mor.db.connect import Connection, connect
from mor.ids import (
    CartId,
    CheckoutSessionId,
    CountryCode,
    HsCode,
    MerchantId,
    MerchantSku,
    OrderId,
    StorefrontSlug,
    VariantId,
)
from mor.markets.store import load_market
from mor.merchants.records import KybState
from mor.merchants.store import set_kyb_state
from mor.shops.records import OrderCopies
from mor.storefront.carts import lock_cart, open_cart, set_quantity
from mor.storefront.records import Storefront
from mor.storefront.selling import NoCheckout, start_checkout
from mor.storefront.settings import Moved, go_live
from mor.storefront.store import storefront_of
from tests.flow.catalog_actions import STAFF, classify, known_products, shown_now
from tests.flow.entering_actions import MERCHANT
from tests.flow.forgetting_checks import enter
from tests.flow.storefront_actions import (
    BUYERS_ADDRESS,
    CART_URL,
    open_for_business,
    pay_for,
)
from tests.flow.taking_checks import left_now
from tests.helpers import ENV
from tests.quote.fixtures import quote_market
from tests.shops.catalog import Goods, put
from tests.shops.support import (
    Shops,
    install,
    open_app,
    the_connection,
    with_shops,
    work,
)


CODE = HsCode("620449")
SG = CountryCode("SG")
SMALL = MerchantSku("LIN-S")


def run_shops(
    database_url: str,
    body: Callable[[Shops], Awaitable[None]],
    copies: OrderCopies | None = None,
) -> None:
    asyncio.run(with_shops(database_url, "signed", body, copies))


async def open_shop(shops: Shops, *products: Goods) -> MerchantId:
    """The shop installs our app, and its products are read."""
    await install(shops)
    for product in products:
        await put(shops, product)
    answer = await open_app(shops)
    assert answer.status_code == 200, answer.text
    await work(shops)
    return (await the_connection(shops)).merchant_id


async def load_a_market(shops: Shops) -> None:
    async with await connect(shops.url) as conn, transaction(conn):
        await load_market(
            conn, quote_market(), "test", STAFF, shops.clock[0], shops.rng
        )


async def sell_abroad(shops: Shops, merchant_id: MerchantId) -> None:
    """Whatever its products need, the merchant approved, and its storefront live."""
    now, rng = shops.clock[0], shops.rng
    async with await connect(shops.url) as conn:
        await enter(conn, merchant_id, now, rng)
        await open_for_business(conn, shops.wired.control, [merchant_id], now, rng)
        for product_id in await known_products(conn):
            shown = await shown_now(conn, product_id)
            assert shown is not None
            await classify(conn, product_id, CODE, shown, now, rng)
        async with transaction(conn):
            entry = await lock_entry_by_hand(conn, merchant_id)
            assert await go_live(conn, entry, ENV, MERCHANT, now) == Moved()


async def live_shop(shops: Shops, *products: Goods) -> MerchantId:
    merchant_id = await open_shop(shops, *products)
    await sell_abroad(shops, merchant_id)
    return merchant_id


async def storefront(conn: Connection, merchant_id: MerchantId) -> Storefront:
    found = await storefront_of(conn, merchant_id)
    assert found is not None
    return found


async def variant_of(conn: Connection, sku: str) -> VariantId:
    found = await one_value(
        conn,
        "SELECT id FROM variant WHERE merchant_sku = %(sku)s ORDER BY id",
        {"sku": sku},
        uuid.UUID,
    )
    return VariantId(found)


async def cart_with(
    shops: Shops, merchant_id: MerchantId, quantities: dict[MerchantSku, int]
) -> CartId:
    now, rng = shops.clock[0], shops.rng
    async with await connect(shops.url) as conn, transaction(conn):
        where = await storefront(conn, merchant_id)
        opened = await open_cart(conn, where.id, now, rng)
        for sku, quantity in quantities.items():
            cart = await lock_cart(conn, opened.id, now)
            assert cart is not None
            variant_id = await variant_of(conn, sku)
            await set_quantity(conn, cart, variant_id, quantity, now)
    return opened.id


async def check_out_on(
    conn: Connection, shops: Shops, cart_id: CartId
) -> CheckoutSession | NoCheckout:
    """In the caller's transaction."""
    cart = await lock_cart(conn, cart_id, shops.clock[0])
    assert cart is not None
    return await start_checkout(conn, cart, SG, CART_URL, shops.clock[0], shops.rng)


async def check_out(shops: Shops, cart_id: CartId) -> CheckoutSession | NoCheckout:
    async with await connect(shops.url) as conn, transaction(conn):
        return await check_out_on(conn, shops, cart_id)


async def quote(shops: Shops, session_id: CheckoutSessionId) -> None:
    address = parse_address(BUYERS_ADDRESS, frozenset({CountryCode("SG")}))
    assert not isinstance(address, dict), address
    async with await connect(shops.url) as conn, transaction(conn):
        await submit_address(conn, session_id, address, ENV, shops.clock[0], shops.rng)


async def sell(shops: Shops, merchant_id: MerchantId, sku: MerchantSku) -> None:
    """One of it, into a checkout."""
    started = await check_out(shops, await cart_with(shops, merchant_id, {sku: 1}))
    assert isinstance(started, CheckoutSession), started


async def quoted_checkout(
    shops: Shops,
    merchant_id: MerchantId,
    quantity: int = 1,
    sku: MerchantSku = SMALL,
) -> CheckoutSessionId:
    """A checkout from a cart, its quote given."""
    cart_id = await cart_with(shops, merchant_id, {sku: quantity})
    started = await check_out(shops, cart_id)
    assert isinstance(started, CheckoutSession), started
    await quote(shops, started.id)
    return started.id


async def left(shops: Shops, sku: MerchantSku) -> int | None:
    async with await connect(shops.url) as conn:
        return await left_now(conn, await variant_of(conn, sku))


async def set_kyb(shops: Shops, merchant_id: MerchantId, state: KybState) -> None:
    async with await connect(shops.url) as conn, transaction(conn):
        await set_kyb_state(conn, merchant_id, state, STAFF, shops.clock[0], shops.rng)


async def psp_says(shops: Shops, outcome: str) -> None:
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


async def buy(
    shops: Shops, merchant_id: MerchantId, wanted: dict[MerchantSku, int] | None = None
) -> OrderId:
    """A paid order, its facts handled."""
    cart_id = await cart_with(shops, merchant_id, wanted or {SMALL: 1})
    started = await check_out(shops, cart_id)
    assert isinstance(started, CheckoutSession), started
    return await pay_in_full(shops, started.id)


async def pay_in_full(shops: Shops, session_id: CheckoutSessionId) -> OrderId:
    """The buyer gives its address and pays, and the facts of its order are handled."""
    await quote(shops, session_id)
    async with await connect(shops.url) as conn:
        ended = await pay_for(conn, session_id, shops.clock[0], shops.rng)
        assert ended == "a checkout can be paid"
    await psp_says(shops, "paid")
    async with await connect(shops.url) as conn:
        made = await one_value(
            conn,
            "SELECT id FROM order_ WHERE session_id = %(session)s",
            {"session": session_id},
            uuid.UUID,
        )
    return OrderId(made)


async def count_sessions(shops: Shops) -> int:
    async with await connect(shops.url) as conn:
        return await one_value(conn, "SELECT count(*) FROM checkout_session", {}, int)


async def count(conn: Connection, table: str) -> int:
    match table:
        case "cart":
            return await one_value(conn, "SELECT count(*) FROM cart", {}, int)
        case "cart_line":
            return await one_value(conn, "SELECT count(*) FROM cart_line", {}, int)
        case _:
            raise AssertionError(table)


def host_of(slug: StorefrontSlug) -> str:
    return f"http://{slug}.shops.mor"


@asynccontextmanager
async def visitor_at(
    shops: Shops, slug: StorefrontSlug
) -> AsyncGenerator[httpx2.AsyncClient]:
    """A buyer's browser at a storefront: it keeps its cookies, and its forms name where
    they were sent from."""
    host = host_of(slug)
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=shops.wired.app),
        base_url=host,
        headers={"origin": host},
    ) as visitor:
        yield visitor


async def set_line(
    visitor: httpx2.AsyncClient, variant_id: VariantId, quantity: int, base: str = ""
) -> httpx2.Response:
    sent = await visitor.post(
        f"{base}/en/sg/cart/lines",
        data={"variant": str(variant_id), "quantity": str(quantity)},
    )
    assert sent.status_code == 303, sent.text
    return sent

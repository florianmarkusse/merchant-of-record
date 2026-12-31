"""What every extension of ours does for a buyer in a merchant's shop
(docs/design-in-shop.md §2, §5), each driven as a buyer does."""

from collections.abc import Awaitable, Callable

import pytest
from postgresql_kit.rows import one_value

from mor.checkout.sessions import session_by_id
from mor.db.connect import connect
from mor.ids import CheckoutSessionId, CountryCode, MerchantSku, ShopVariantId
from mor.public_ids import parse_session_id
from tests.extension.support import (
    EXTENSIONS,
    DrivenExtension,
    Extension,
    Pressed,
    new_key,
)
from tests.shops.catalog import goods, put, with_stock
from tests.shops.support import Shops, run_shops, uninstall, work
from tests.storefront.support import (
    count_sessions,
    live_shop,
    pay_in_full,
)


SHIRT = goods("p-1", MerchantSku("LIN-S"), MerchantSku("LIN-M"))  # five of each
SMALL = SHIRT.sizes[0].platform_variant_id
MEDIUM = SHIRT.sizes[1].platform_variant_id
SG, US = CountryCode("SG"), CountryCode("US")

each_extension = pytest.mark.parametrize(
    "extension", EXTENSIONS, ids=[each.name for each in EXTENSIONS]
)


def _checkout_of(pressed: Pressed) -> CheckoutSessionId:
    assert pressed.leads_to is not None, pressed.says
    assert pressed.leads_to.startswith("http://mor/c/"), pressed
    session_id = parse_session_id(pressed.leads_to.removeprefix("http://mor/c/"))
    assert session_id is not None, pressed
    return session_id


def _in_a_selling_shop(
    database_url: str,
    extension: Extension,
    body: Callable[[Shops, DrivenExtension], Awaitable[None]],
) -> None:
    async def with_a_key(shops: Shops) -> None:
        await live_shop(shops, SHIRT)
        async with extension.open(shops) as driven:
            await driven.put_in_key(await new_key(shops))
            await body(shops, driven)

    run_shops(database_url, with_a_key)


@each_extension
def test_a_buyer_goes_from_the_shops_cart_to_our_checkout(
    extension: Extension, database_url: str
) -> None:
    async def body(shops: Shops, driven: DrivenExtension) -> None:
        cart = await driven.fill_cart({SMALL: 2, MEDIUM: 1})
        pressed = await driven.buy_abroad(cart, SG)
        _checkout_of(pressed)
        assert pressed.leads_to is not None
        page = await shops.wired.control.get(pressed.leads_to)
        assert page.status_code == 200, page.text
        assert "Linen shirt (0)" in page.text and "Linen shirt (1)" in page.text
        assert '<option value="SG" selected' in page.text
        async with await connect(shops.url) as conn:
            session = await session_by_id(conn, _checkout_of(pressed))
        assert session.cancel_url == cart, "the way back to the shop's cart"

    _in_a_selling_shop(database_url, extension, body)


@each_extension
def test_the_shop_empties_the_cart_only_of_a_buyer_who_paid(
    extension: Extension, database_url: str
) -> None:
    async def body(shops: Shops, driven: DrivenExtension) -> None:
        cart = await driven.fill_cart({SMALL: 1})
        session_id = _checkout_of(await driven.buy_abroad(cart, SG))
        assert str(SMALL) in await driven.look_at_cart(cart)
        await pay_in_full(shops, session_id)
        assert str(SMALL) not in await driven.look_at_cart(cart)
        assert str(SMALL) not in await driven.look_at_cart(cart)

    _in_a_selling_shop(database_url, extension, body)


@each_extension
def test_a_buyer_reads_our_reason_and_stays_at_the_cart(
    extension: Extension, database_url: str
) -> None:
    async def body(shops: Shops, driven: DrivenExtension) -> None:
        await put(shops, with_stock(SHIRT, 2))
        await work(shops)
        unknown = ShopVariantId("nothing-of-ours")
        cart = await driven.fill_cart({SMALL: 3, unknown: 1})
        pressed = await driven.buy_abroad(cart, SG)
        assert pressed.leads_to is None
        assert "Some of your cart cannot be bought from abroad." in pressed.says
        assert "Only 2 left." in pressed.says
        assert "This is not sold abroad." in pressed.says
        fits = await driven.fill_cart({SMALL: 1})
        elsewhere = await driven.buy_abroad(fits, US)
        assert elsewhere.leads_to is None
        assert "Some of this cannot be sent to that country." in elsewhere.says
        assert await count_sessions(shops) == 0
        _checkout_of(await driven.buy_abroad(fits, SG))

    _in_a_selling_shop(database_url, extension, body)


@each_extension
def test_after_a_lost_answer_the_next_press_gets_the_same_checkout(
    extension: Extension, database_url: str
) -> None:
    async def body(shops: Shops, driven: DrivenExtension) -> None:
        cart = await driven.fill_cart({SMALL: 1})
        shops.wired.from_fakes.lose_next_answer = True
        lost = await driven.buy_abroad(cart, SG)
        assert lost.leads_to is None
        assert "Please try again" in lost.says
        async with await connect(shops.url) as conn:
            made = await one_value(
                conn, "SELECT id::text FROM checkout_session ORDER BY id", {}, str
            )
        again = _checkout_of(await driven.buy_abroad(cart, SG))
        assert str(again) == made
        assert await count_sessions(shops) == 1
        # One that was answered is over: the next press is another request.
        assert _checkout_of(await driven.buy_abroad(cart, SG)) != again

    _in_a_selling_shop(database_url, extension, body)


@each_extension
def test_a_changed_request_after_a_lost_one_is_a_request_of_its_own(
    extension: Extension, database_url: str
) -> None:
    async def body(shops: Shops, driven: DrivenExtension) -> None:
        cart = await driven.fill_cart({SMALL: 1})
        shops.wired.from_fakes.lose_next_answer = True
        assert (await driven.buy_abroad(cart, US)).leads_to is None
        _checkout_of(await driven.buy_abroad(cart, SG))

    _in_a_selling_shop(database_url, extension, body)


@each_extension
def test_a_shop_whose_key_is_no_longer_good_keeps_its_buyer_at_the_cart(
    extension: Extension, database_url: str
) -> None:
    async def body(shops: Shops, driven: DrivenExtension) -> None:
        cart = await driven.fill_cart({SMALL: 1})
        newer = await new_key(shops, 1)
        refused = await driven.buy_abroad(cart, SG)
        assert refused.leads_to is None
        assert "Please try again later" in refused.says
        await driven.put_in_key(newer)
        _checkout_of(await driven.buy_abroad(cart, SG))
        await uninstall(shops)
        await work(shops)
        assert (await driven.buy_abroad(cart, SG)).leads_to is None

    _in_a_selling_shop(database_url, extension, body)

"""What we answer an extension of ours in a merchant's shop, and the key it signs with
(docs/design-in-shop.md §2), whatever the extension is."""

import logging
import random
from collections.abc import Mapping
from datetime import timedelta

import msgspec
import pytest
from postgresql_kit.connection import transaction
from postgresql_kit.rows import all_values

from mor.audit import ActorKind
from mor.catalog.entering import lock_entry_by_hand
from mor.checkout.details import find_details
from mor.checkout.erasure import DETAILS_KEPT_FOR
from mor.checkout.records import SESSION_LIFETIME, CheckoutSession
from mor.checkout.sessions import session_by_id
from mor.config import Environment
from mor.db.connect import Connection, connect
from mor.extension.checkouts import Checkout, ShopLine, ShopRequest, start_in_shop
from mor.extension.keys import share_selling_shop
from mor.ids import (
    CheckoutSessionId,
    CountryCode,
    ExtensionRequestId,
    MerchantSku,
    ShopDomain,
)
from mor.merchants.records import KybState
from mor.public_ids import parse_session_id
from mor.shops.store import lock_connection
from mor.storefront.selling import NotSelling
from mor.storefront.settings import pause
from mor.web.extension import CheckoutOut, CountriesOut, RefusedOut, StandingOut
from tests.extension.support import ask, ask_countries, ask_standing, new_key
from tests.flow.catalog_actions import STAFF
from tests.flow.storefront_actions import CART_URL, pay_for
from tests.helpers import KEYS
from tests.races import second_waits
from tests.shops.catalog import delete, goods, put
from tests.shops.pages import send
from tests.shops.support import (
    Shops,
    install,
    open_app,
    run_shops,
    the_connection,
    uninstall,
    work,
    work_after,
)
from tests.storefront.support import (
    cart_with,
    check_out,
    count_sessions,
    live_shop,
    pay_in_full,
    psp_says,
    quote,
    set_kyb,
)


S, M = MerchantSku("LIN-S"), MerchantSku("LIN-M")
SHIRT = goods("p-1", S, M)  # five of each
SMALL = SHIRT.sizes[0].platform_variant_id
MEDIUM = SHIRT.sizes[1].platform_variant_id
SG = CountryCode("SG")
REQUEST = ExtensionRequestId("request-1")
OTHER_SHOP = ShopDomain("other.example")


def wanted(
    request: str = "request-1", quantity: int = 1, country: str = "SG"
) -> dict[str, object]:
    return {
        "request": request,
        "lines": [{"variant": SMALL, "quantity": quantity}],
        "country": country,
        "cart_url": CART_URL,
    }


async def _started(
    shops: Shops, key: str, body: Mapping[str, object]
) -> CheckoutSessionId:
    answer = await ask(shops, key, body)
    assert answer.status_code == 200, answer.text
    made = msgspec.json.decode(answer.content, type=CheckoutOut)
    session_id = parse_session_id(made.checkout)
    assert session_id is not None
    return session_id


async def _error_of(shops: Shops, key: str, body: Mapping[str, object]) -> RefusedOut:
    answer = await ask(shops, key, body)
    assert 400 <= answer.status_code < 500, answer.text
    return msgspec.json.decode(answer.content, type=RefusedOut)


async def _standing(shops: Shops, key: str, session_id: CheckoutSessionId) -> str:
    answer = await ask_standing(shops, key, f"cs_{session_id.hex}")
    if answer.status_code == 404:
        return "404"
    return msgspec.json.decode(answer.content, type=StandingOut).state


def test_one_request_makes_one_checkout_however_often_it_is_sent(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(shops: Shops) -> None:
        await live_shop(shops, SHIRT)
        key = await new_key(shops)
        started = await _started(shops, key, wanted())
        assert await _started(shops, key, wanted()) == started
        assert await count_sessions(shops) == 1
        reused = await _error_of(shops, key, wanted(quantity=2))
        assert reused.error == "request_reused"
        await _started(shops, key, wanted("request-2"))
        assert await count_sessions(shops) == 2

    run_shops(database_url, body, rng)


def test_a_refused_request_can_be_sent_again_once_it_can_be_sold(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(shops: Shops) -> None:
        await live_shop(shops, SHIRT)
        key = await new_key(shops)
        refused = await _error_of(shops, key, wanted(quantity=6))
        assert refused.error == "lines_refused"
        assert [(line.variant, line.error) for line in refused.lines] == [
            (SMALL, "too_few")
        ]
        await _started(shops, key, wanted(quantity=1))

    run_shops(database_url, body, rng)


@pytest.mark.parametrize(
    ("change", "error"),
    [
        ({"lines": []}, "unreadable"),
        ({"lines": [{"variant": SMALL, "quantity": 0}]}, "unreadable"),
        ({"request": "short"}, "unreadable"),
        ({"cart_url": "javascript:alert(1)"}, "unreadable"),
        ({"country": "Singapore"}, "unreadable"),
        ({"cart_url": "https://a.example;script-src */cart"}, "unreadable"),
        ({"thank_you_url": "javascript:alert(1)"}, "unreadable"),
        ({"details": {"card": "4242"}}, "unreadable"),
        ({"extra": 1}, "unreadable"),
        ({"country": "US"}, "not_sold_there"),
        ({"lines": [{"variant": SMALL, "quantity": 100}]}, "too_many"),
        ({"lines": [{"variant": SMALL, "quantity": 50}] * 2}, "too_many"),
        ({"lines": [{"variant": SMALL, "quantity": 3}] * 2}, "lines_refused"),
        ({"lines": [{"variant": "of-no-shop", "quantity": 1}]}, "lines_refused"),
    ],
)
def test_what_is_not_a_request_or_cannot_be_sold_makes_nothing(
    change: Mapping[str, object], error: str, database_url: str, rng: random.Random
) -> None:
    async def body(shops: Shops) -> None:
        await live_shop(shops, SHIRT)
        key = await new_key(shops)
        refused = await _error_of(shops, key, {**wanted(), **change})
        assert refused.error == error
        assert refused.message
        assert await count_sessions(shops) == 0

    run_shops(database_url, body, rng)


def test_only_the_shop_itself_is_answered(
    database_url: str, rng: random.Random
) -> None:
    async def body(shops: Shops) -> None:
        await live_shop(shops, SHIRT)
        key = await new_key(shops)
        session_id = await _started(shops, key, wanted())
        place, _, secret = key.partition(".")
        others = f"shop_{'0' * 32}.{secret}"
        await install(shops, OTHER_SHOP)
        assert (await open_app(shops, OTHER_SHOP)).status_code == 200
        other = await new_key(shops, shop=OTHER_SHOP)
        for wrong in (f"{place}.wrong", others, f"nothing.{secret}", f".{secret}"):
            answer = await ask(shops, wrong, wanted("request-2"))
            assert answer.status_code == 401, answer.text
        crossed = await ask(shops, key, wanted("request-2"), signed_with=other[38:])
        assert crossed.status_code == 401
        assert await _standing(shops, key, session_id) == "open"
        assert await _standing(shops, other, session_id) == "404"
        assert (await ask_standing(shops, key, "nonsense")).status_code == 404
        assert await count_sessions(shops) == 1

    run_shops(database_url, body, rng)


def test_two_shops_may_name_different_goods_alike(
    database_url: str, rng: random.Random
) -> None:
    async def body(shops: Shops) -> None:
        await live_shop(shops, SHIRT)
        key = await new_key(shops)
        await install(shops, OTHER_SHOP)
        assert (await open_app(shops, OTHER_SHOP)).status_code == 200
        await put(shops, SHIRT, shop=OTHER_SHOP)
        await work(shops)
        other = await new_key(shops, shop=OTHER_SHOP)
        await _started(shops, key, wanted())
        refused = await _error_of(shops, other, wanted())
        assert refused.error == "not_selling", "that merchant is not approved"

    run_shops(database_url, body, rng)


def test_a_buyer_pays_the_same_in_the_shop_as_at_our_storefront(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(shops: Shops) -> None:
        merchant_id = await live_shop(shops, SHIRT)
        ours = await check_out(shops, await cart_with(shops, merchant_id, {S: 2, M: 1}))
        assert isinstance(ours, CheckoutSession), ours
        lines = [
            {"variant": SMALL, "quantity": 1},
            {"variant": MEDIUM, "quantity": 1},
            {"variant": SMALL, "quantity": 1},
        ]
        theirs = await _started(
            shops, await new_key(shops), {**wanted(), "lines": lines}
        )
        async with await connect(shops.url) as conn:
            in_shop = await session_by_id(conn, theirs)
            assert in_shop.lines == ours.lines
            assert in_shop.parcel == ours.parcel
            assert in_shop.storefront_id is None
            assert in_shop.connection_id == (await the_connection(shops)).id
            assert in_shop.cancel_url == CART_URL
            await quote(shops, ours.id)
            await quote(shops, theirs)
            await work(shops)
            totals = await all_values(
                conn,
                "SELECT total_minor FROM quote_option ORDER BY quote_id, option_no",
                {},
                int,
            )
        assert len(totals) >= 2 and sorted(totals)[::2] == sorted(totals)[1::2], totals

    run_shops(database_url, body, rng)


def test_the_storefront_we_host_says_nothing_about_the_shop(
    database_url: str, rng: random.Random
) -> None:
    async def body(shops: Shops) -> None:
        merchant_id = await live_shop(shops, SHIRT)
        key = await new_key(shops)
        async with await connect(shops.url) as conn, transaction(conn):
            entry = await lock_entry_by_hand(conn, merchant_id)
            await pause(conn, entry, STAFF, shops.clock[0])
        session_id = await _started(shops, key, wanted())
        await pay_in_full(shops, session_id)
        assert await _standing(shops, key, session_id) == "paid"

    run_shops(database_url, body, rng)


def test_a_checkout_past_its_time_is_over(
    database_url: str, rng: random.Random
) -> None:
    async def body(shops: Shops) -> None:
        await live_shop(shops, SHIRT)
        key = await new_key(shops)
        session_id = await _started(shops, key, wanted())
        async with await connect(shops.url) as conn:
            shops.clock[0] = (await session_by_id(conn, session_id)).expires_at
        assert await _standing(shops, key, session_id) == "over"
        # The same request still leads there: its page says so, with the way back.
        assert await _started(shops, key, wanted()) == session_id

    run_shops(database_url, body, rng)


def test_a_shop_without_its_key_starts_nothing_and_finishes_what_it_started(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(shops: Shops) -> None:
        await live_shop(shops, SHIRT)
        key = await new_key(shops)
        session_id = await _started(shops, key, wanted())
        stopped = await send(shops, "selling/remove", {"number": "1"})
        assert stopped.status_code == 303, stopped.text
        assert (await ask(shops, key, wanted("request-2"))).status_code == 401
        await pay_in_full(shops, session_id)

    run_shops(database_url, body, rng)


def test_a_checkout_of_a_shop_that_left_is_not_paid(
    database_url: str, rng: random.Random
) -> None:
    async def body(shops: Shops) -> None:
        await live_shop(shops, SHIRT)
        key = await new_key(shops)
        session_id = await _started(shops, key, wanted())
        await quote(shops, session_id)
        await uninstall(shops)
        await work(shops)
        async with await connect(shops.url) as conn:
            ended = await pay_for(conn, session_id, shops.clock[0], shops.rng)
        assert ended == "no payment: its shop left"
        assert (await ask(shops, key, wanted("request-2"))).status_code == 401

    run_shops(database_url, body, rng)


def test_a_shop_cannot_leave_or_lose_its_key_while_it_asks(
    database_url: str, rng: random.Random
) -> None:
    async def body(shops: Shops) -> None:
        await live_shop(shops, SHIRT)
        await new_key(shops)
        connection_id = (await the_connection(shops)).id

        async def asks(conn: Connection) -> None:
            assert await share_selling_shop(conn, KEYS, connection_id) is not None

        async def leaves(conn: Connection) -> None:
            await lock_connection(conn, KEYS, connection_id)

        await second_waits(shops.url, asks, leaves)

    run_shops(database_url, body, rng)


def test_a_request_sent_twice_at_once_waits_and_gets_the_same_checkout(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(shops: Shops) -> None:
        await live_shop(shops, SHIRT)
        await new_key(shops)
        connection_id = (await the_connection(shops)).id
        given: list[object] = []

        async def starts(conn: Connection) -> None:
            shop = await share_selling_shop(conn, KEYS, connection_id)
            assert shop is not None
            given.append(
                await start_in_shop(
                    conn,
                    shop,
                    _request(REQUEST),
                    Environment.DEV,
                    shops.clock[0],
                    shops.rng,
                )
            )

        await second_waits(shops.url, starts, starts)
        assert isinstance(given[0], Checkout) and given[0] == given[1]
        assert await count_sessions(shops) == 1

    run_shops(database_url, body, rng)


def _request(request_id: ExtensionRequestId) -> ShopRequest:
    return ShopRequest(
        id=request_id,
        sha256=bytes(32),
        lines=(ShopLine(SMALL, 1),),
        country=SG,
        cart_url=CART_URL,
        frame_origin="https://linen.shop.example",
        thank_you_url=None,
        details=None,
    )


def test_no_shop_sells_in_prod_until_merchants_are_emailed(
    database_url: str, rng: random.Random
) -> None:
    async def body(shops: Shops) -> None:
        await live_shop(shops, SHIRT)
        await new_key(shops)
        connection_id = (await the_connection(shops)).id
        async with await connect(shops.url) as conn, transaction(conn):
            shop = await share_selling_shop(conn, KEYS, connection_id)
            assert shop is not None
            started = await start_in_shop(
                conn,
                shop,
                _request(REQUEST),
                Environment.PROD,
                shops.clock[0],
                shops.rng,
            )
            assert started == NotSelling()

    run_shops(database_url, body, rng)


def test_a_key_form_sent_twice_makes_one_key(
    database_url: str, rng: random.Random
) -> None:
    async def body(shops: Shops) -> None:
        await live_shop(shops, SHIRT)
        key = await new_key(shops)
        again = await send(shops, "selling/key", {"number": "0"})
        assert "Nothing changed" in again.text
        await _started(shops, key, wanted())
        newer = await new_key(shops, 1)
        assert (await ask(shops, key, wanted("request-2"))).status_code == 401
        await _started(shops, newer, wanted("request-2"))
        gone = await send(shops, "selling/remove", {"number": "1"})
        assert "Nothing changed" in gone.text
        async with await connect(shops.url) as conn:
            who = await all_values(
                conn,
                "SELECT actor_kind FROM shop_extension_change ORDER BY number",
                {},
                ActorKind,
            )
        assert who == [ActorKind.MERCHANT_SHOP, ActorKind.MERCHANT_SHOP]

    run_shops(database_url, body, rng)


def test_goods_the_shop_took_away_are_named_as_the_shop_names_them(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(shops: Shops) -> None:
        await live_shop(shops, SHIRT, goods("p-2", "SCARF"))
        key = await new_key(shops)
        await delete(shops, SHIRT.platform_product_id)
        await work(shops)
        refused = await _error_of(shops, key, wanted())
        assert [(line.variant, line.error) for line in refused.lines] == [
            (SMALL, "not_sold")
        ]

    run_shops(database_url, body, rng)


DETAILS = {
    "name": "Made-up Buyer",
    "email": "buyer@example.com",
    "phone": "+84 912 345 678",
    "line1": "1 Example Street",
    "city": "Ha Noi",
    "postcode": "100000",
}


async def _page(shops: Shops, session_id: CheckoutSessionId, query: str = "") -> str:
    answer = await shops.wired.control.get(f"http://mor/c/cs_{session_id.hex}{query}")
    assert answer.status_code == 200, answer.text
    return answer.text


def test_a_shop_is_told_where_we_sell(database_url: str, rng: random.Random) -> None:
    async def body(shops: Shops) -> None:
        merchant_id = await live_shop(shops, SHIRT)
        key = await new_key(shops)
        answer = await ask_countries(shops, key)
        assert answer.status_code == 200, answer.text
        covered = msgspec.json.decode(answer.content, type=CountriesOut).countries
        assert SG in covered and list(covered) == sorted(covered)
        place, _, _ = key.partition(".")
        assert (await ask_countries(shops, f"{place}.wrong")).status_code == 401
        await set_kyb(shops, merchant_id, KybState.SUSPENDED)
        none = await ask_countries(shops, key)
        assert msgspec.json.decode(none.content, type=CountriesOut).countries == ()

    run_shops(database_url, body, rng)


def test_what_was_typed_in_the_shop_is_filled_in_where_it_fits_the_country(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(shops: Shops) -> None:
        await live_shop(shops, SHIRT)
        key = await new_key(shops)
        # A postcode of six digits is none of Thailand's.
        sent = {**wanted(country="TH"), "details": DETAILS}
        page = await _page(shops, await _started(shops, key, sent))
        for text in ("Made-up Buyer", "buyer@example.com", "+84", "1 Example Street"):
            assert f'value="{text}"' in page, text
        assert 'value="100000"' not in page
        assert page.count('aria-invalid="true"') == 1, "the postcode alone is marked"
        assert "a postcode for that country" in page

    run_shops(database_url, body, rng)


@pytest.mark.parametrize(
    "details",
    [
        {"name": "x" * 5000},
        {"name": "a\x00b", "phone": "none", "email": "@", "postcode": "?"},
        {"region": None},
        {},
    ],
)
def test_no_details_are_a_reason_to_refuse(
    details: Mapping[str, object], database_url: str, rng: random.Random
) -> None:
    async def body(shops: Shops) -> None:
        await live_shop(shops, SHIRT)
        key = await new_key(shops)
        sent = {**wanted(), "details": details}
        session_id = await _started(shops, key, sent)
        assert "xxx" not in await _page(shops, session_id)
        assert await _started(shops, key, sent) == session_id

    run_shops(database_url, body, rng)


def test_the_same_request_with_other_details_is_another_one(
    database_url: str, rng: random.Random
) -> None:
    async def body(shops: Shops) -> None:
        await live_shop(shops, SHIRT)
        key = await new_key(shops)
        await _started(shops, key, {**wanted(), "details": DETAILS})
        other = {**wanted(), "details": {**DETAILS, "city": "Hue"}}
        assert (await _error_of(shops, key, other)).error == "request_reused"

    run_shops(database_url, body, rng)


def test_a_request_is_not_known_again_once_its_details_are_erased(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(shops: Shops) -> None:
        await live_shop(shops, SHIRT)
        key = await new_key(shops)
        sent = {**wanted(), "details": DETAILS}
        session_id = await _started(shops, key, sent)
        await work_after(shops, SESSION_LIFETIME)
        await work_after(shops, DETAILS_KEPT_FOR - timedelta(minutes=1))
        assert await _started(shops, key, sent) == session_id
        await work_after(shops, timedelta(minutes=1))
        assert (await _error_of(shops, key, sent)).error == "request_reused"
        assert await _standing(shops, key, session_id) == "over"
        async with await connect(shops.url) as conn:
            assert await find_details(conn, session_id) is None

    run_shops(database_url, body, rng)


def test_no_details_get_into_a_log(
    database_url: str, caplog: pytest.LogCaptureFixture, rng: random.Random
) -> None:
    async def body(shops: Shops) -> None:
        await live_shop(shops, SHIRT)
        key = await new_key(shops)
        with caplog.at_level(logging.DEBUG):
            made = await _started(shops, key, {**wanted(), "details": DETAILS})
            await _page(shops, made)
            too_many = {**wanted("request-2", 100), "details": DETAILS}
            assert (await _error_of(shops, key, too_many)).error == "too_many"
            unreadable = {**wanted("request-3"), "details": {**DETAILS, "card": "4"}}
            assert (await _error_of(shops, key, unreadable)).error == "unreadable"
        for text in DETAILS.values():
            assert text not in caplog.text

    run_shops(database_url, body, rng)


def test_a_buyer_who_paid_goes_to_the_shops_thank_you_page(
    database_url: str, rng: random.Random
) -> None:
    async def body(shops: Shops) -> None:
        await live_shop(shops, SHIRT)
        key = await new_key(shops)
        there = "https://linen.shop.example/thank-you"
        session_id = await _started(shops, key, {**wanted(), "thank_you_url": there})
        await quote(shops, session_id)
        async with await connect(shops.url) as conn:
            assert (await session_by_id(conn, session_id)).cancel_url == CART_URL
            await pay_for(conn, session_id, shops.clock[0], shops.rng)
        assert await _standing(shops, key, session_id) == "paying"
        await psp_says(shops, "paid")
        assert await _standing(shops, key, session_id) == "paid"
        public = f"cs_{session_id.hex}"
        landed = await shops.wired.control.get(f"http://mor/c/{public}")
        assert landed.status_code == 303
        assert landed.headers["location"] == f"{there}?session_id={public}"

    run_shops(database_url, body, rng)


def test_a_checkout_keeps_the_origin_of_the_shops_page(
    database_url: str, rng: random.Random
) -> None:
    async def body(shops: Shops) -> None:
        merchant_id = await live_shop(shops, SHIRT)
        ours = await check_out(shops, await cart_with(shops, merchant_id, {S: 1}))
        assert isinstance(ours, CheckoutSession) and ours.framed_by is None
        cart = {"cart_url": "https://Linen.Example:443/gi\u1ecf?a=b"}
        made = await _started(shops, await new_key(shops), {**wanted(), **cart})
        async with await connect(shops.url) as conn:
            session = await session_by_id(conn, made)
        assert session.framed_by == "https://linen.example"

    run_shops(database_url, body, rng)


def test_a_country_picked_since_shows_no_price_of_the_one_before(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(shops: Shops) -> None:
        await live_shop(shops, SHIRT)
        session_id = await _started(shops, await new_key(shops), wanted())
        await quote(shops, session_id)
        await work(shops)
        assert "Your price" in await _page(shops, session_id)
        assert "Your price" in await _page(shops, session_id, "?country=SG")
        assert "Your price" in await _page(shops, session_id, "?country=nonsense")
        moved = await _page(shops, session_id, "?country=TH")
        assert "Your price" not in moved
        assert '<option value="TH" selected' in moved
        nowhere = await _page(shops, session_id, "?country=US")
        assert "Your price" not in nowhere
        assert "Please pick a country we deliver to." in nowhere

    run_shops(database_url, body, rng)

"""A storefront as a buyer's browser meets it (docs/design-storefront.md §6): its host,
who may look, what is shown, and the cart up to checkout."""

from datetime import timedelta

import pytest
from postgresql_kit.connection import transaction
from postgresql_kit.rows import one_value

from mor.carriers.accounts import create_carrier_account
from mor.carriers.records import CarrierProvider, PriceExpiry
from mor.catalog.entering import lock_entry_by_hand
from mor.db.connect import connect
from mor.ids import CarrierCode, CountryCode, MerchantId, StorefrontSlug
from mor.markets.store import load_market
from mor.merchants.records import VendorAskSource
from mor.merchants.store import create_merchant
from mor.merchants.vendor_asks import take_vendor_asks
from mor.provider_accounts import ProviderAccountKind
from mor.quote.estimates import DAILY_STOREFRONT_ASKS
from mor.storefront.settings import Moved, NotMoved, go_live, pause
from mor.storefront.store import change_slug, make_example, storefront_of
from tests.flow.catalog_actions import STAFF
from tests.flow.entering_actions import MERCHANT
from tests.helpers import ENV, VENDOR_TIMEOUT, count_rows
from tests.quote.fixtures import live_market
from tests.shops.catalog import goods, put, with_stock
from tests.shops.support import Shops, uninstall, work
from tests.storefront.support import (
    count,
    host_of,
    live_shop,
    load_a_market,
    open_shop,
    run_shops,
    sell_abroad,
    set_line,
    storefront,
    variant_of,
    visitor_at,
)


SLUG = StorefrontSlug("linen-co")
SHIRT = goods("p-1", "LIN-S")


async def _change_slug(shops: Shops, merchant_id: MerchantId, wanted: str) -> bool:
    async with await connect(shops.url) as conn, transaction(conn):
        await lock_entry_by_hand(conn, merchant_id)
        where = await storefront(conn, merchant_id)
        return await change_slug(conn, where, StorefrontSlug(wanted), shops.clock[0])


def test_a_storefronts_host_shows_its_pages_alone_and_ours_none_of_them(
    database_url: str,
) -> None:
    async def body(shops: Shops) -> None:
        await live_shop(shops, SHIRT)
        async with visitor_at(shops, SLUG) as visitor:
            assert "Linen shirt" in (await visitor.get("/en/sg")).text
            for ours in ("/staff/products", "/v1/merchant", "/_fake/", "/c/cs_1"):
                assert (await visitor.get(ours)).status_code == 404, ours
        assert (await shops.wired.control.get("http://mor/en/sg")).status_code == 404
        async with visitor_at(shops, StorefrontSlug("nobody")) as visitor:
            assert (await visitor.get("/")).status_code == 404

    run_shops(database_url, body)


def test_the_policy_lets_the_cart_lead_to_checkout_and_shows_the_shops_pictures(
    database_url: str,
) -> None:
    async def body(shops: Shops) -> None:
        await live_shop(shops, SHIRT)
        async with visitor_at(shops, SLUG) as visitor:
            answer = await visitor.get("/en/sg")
        policy = answer.headers["content-security-policy"]
        assert "form-action 'self' http://mor;" in policy
        assert (
            "img-src 'self' https://cdn.shopify.com https://*.bigcommerce.com;"
            in policy
        )
        assert "frame-ancestors 'none'" in policy
        assert '<meta name="robots" content="noindex"' in answer.text

    run_shops(database_url, body)


def test_a_link_with_a_country_leads_to_the_page_for_it(database_url: str) -> None:
    async def body(shops: Shops) -> None:
        await live_shop(shops, SHIRT)
        async with visitor_at(shops, SLUG) as visitor:
            to_all = await visitor.get("/?country=SG")
            assert to_all.headers["location"] == "/en/sg"
            assert "Singapore" in (await visitor.get("/?country=XX")).text
            for unknown in ("/en/xx", "/fr/sg", "/products/x"):
                assert (await visitor.get(unknown)).status_code == 404, unknown

    run_shops(database_url, body)


def test_a_preview_opens_by_its_private_link_alone_and_sells_nothing(
    database_url: str,
) -> None:
    async def body(shops: Shops) -> None:
        merchant_id = await open_shop(shops, SHIRT)
        await load_a_market(shops)
        async with await connect(shops.url) as conn:
            token = (await storefront(conn, merchant_id)).preview_token
            variant = await variant_of(conn, "LIN-S")
        async with visitor_at(shops, SLUG) as visitor:
            assert (await visitor.get("/en/sg")).status_code == 404
            assert (await visitor.get("/preview/guess/en/sg")).status_code == 404
            base = f"/preview/{token}"
            shown = await visitor.get(f"{base}/en/sg")
            assert "Linen shirt" in shown.text
            assert "Buyers do not see this yet" in shown.text
            await set_line(visitor, variant, 1, base)
            cart = await visitor.get(f"{base}/en/sg/cart")
            assert "Go to checkout" not in cart.text
            forced = await visitor.post(f"{base}/en/sg/cart/checkout")
            assert forced.status_code == 409
            await sell_abroad(shops, merchant_id)
            gone = await visitor.get(f"{base}/en/sg")
            assert gone.status_code == 303 and gone.headers["location"] == "/"
        assert await _sessions(shops) == 0

    run_shops(database_url, body)


async def _sessions(shops: Shops) -> int:
    async with await connect(shops.url) as conn:
        return await one_value(conn, "SELECT count(*) FROM checkout_session", {}, int)


def test_buyers_see_only_what_can_be_sold(database_url: str) -> None:
    async def body(shops: Shops) -> None:
        await live_shop(shops, SHIRT, with_stock(goods("p-2", "OUT-S"), 0))
        async with visitor_at(shops, SLUG) as visitor:
            page = (await visitor.get("/en/sg")).text
            assert page.count("Linen shirt") == 1
            assert "SGD" in page

    run_shops(database_url, body)


def test_a_cart_shows_its_total_and_leads_to_a_checkout_of_what_it_holds(
    database_url: str,
) -> None:
    async def body(shops: Shops) -> None:
        await live_shop(shops, SHIRT)
        async with await connect(shops.url) as conn:
            variant = await variant_of(conn, "LIN-S")
        async with visitor_at(shops, SLUG) as visitor:
            cookie = (await set_line(visitor, variant, 2)).headers["set-cookie"]
            assert "HttpOnly" in cookie and "SameSite=lax" in cookie
            assert "Domain" not in cookie
            await work(shops)
            cart = await visitor.get("/en/sg/cart")
            assert "Estimated total" in cart.text
            sent = await visitor.post("/en/sg/cart/checkout")
            assert sent.status_code == 303
            checkout = sent.headers["location"]
            assert checkout.startswith("http://mor/c/cs_")
            page = await shops.wired.control.get(checkout)
            assert "2 × Linen shirt" in page.text
            # Nothing it held is asked for again: 0 takes the line out.
            await set_line(visitor, variant, 0)
            assert "Your cart is empty" in (await visitor.get("/en/sg/cart")).text

    run_shops(database_url, body)


def test_a_form_from_another_storefront_is_refused(database_url: str) -> None:
    async def body(shops: Shops) -> None:
        await live_shop(shops, SHIRT)
        async with await connect(shops.url) as conn:
            variant = await variant_of(conn, "LIN-S")
        async with visitor_at(shops, SLUG) as visitor:
            for path in ("lines", "total", "checkout"):
                refused = await visitor.post(
                    f"/en/sg/cart/{path}",
                    data={"variant": str(variant), "quantity": "1"},
                    headers={"origin": host_of(StorefrontSlug("other"))},
                )
                assert refused.status_code == 403, path
        async with await connect(shops.url) as conn:
            assert await count(conn, "cart") == 0

    run_shops(database_url, body)


def test_a_line_sold_out_since_is_named_and_no_checkout_starts(
    database_url: str,
) -> None:
    async def body(shops: Shops) -> None:
        await live_shop(shops, SHIRT)
        async with await connect(shops.url) as conn:
            variant = await variant_of(conn, "LIN-S")
        async with visitor_at(shops, SLUG) as visitor:
            await set_line(visitor, variant, 3)
            await put(shops, with_stock(SHIRT, 2))
            await work(shops)
            refused = await visitor.post("/en/sg/cart/checkout")
            assert refused.status_code == 409
            assert "Only 2 left" in refused.text
            assert "Go to checkout" not in refused.text
        assert await _sessions(shops) == 0

    run_shops(database_url, body)


@pytest.mark.parametrize("quantity", ["100", "-1", "x", ""])
def test_a_quantity_out_of_bounds_changes_no_cart(
    database_url: str, quantity: str
) -> None:
    async def body(shops: Shops) -> None:
        await live_shop(shops, SHIRT)
        async with await connect(shops.url) as conn:
            variant = await variant_of(conn, "LIN-S")
        async with visitor_at(shops, SLUG) as visitor:
            refused = await visitor.post(
                "/en/sg/cart/lines",
                data={"variant": str(variant), "quantity": quantity},
            )
            assert refused.status_code == 400
        async with await connect(shops.url) as conn:
            assert await count(conn, "cart") == 0

    run_shops(database_url, body)


def test_a_paused_storefront_shows_its_goods_and_a_closed_one_nothing(
    database_url: str,
) -> None:
    async def body(shops: Shops) -> None:
        merchant_id = await live_shop(shops, SHIRT)
        async with await connect(shops.url) as conn, transaction(conn):
            entry = await lock_entry_by_hand(conn, merchant_id)
            assert await pause(conn, entry, MERCHANT, shops.clock[0]) == Moved()
        async with visitor_at(shops, SLUG) as visitor:
            page = (await visitor.get("/en/sg")).text
            assert "Linen shirt" in page and "takes no new orders" in page
            await uninstall(shops)
            await work(shops)
            assert (await visitor.get("/en/sg")).status_code == 410

    run_shops(database_url, body)


def test_an_address_that_was_live_leads_on_and_is_nobody_elses(
    database_url: str,
) -> None:
    async def body(shops: Shops) -> None:
        merchant_id = await open_shop(shops, SHIRT)
        assert await _change_slug(shops, merchant_id, "linen-house")
        async with visitor_at(shops, SLUG) as visitor:
            # Never live, so it is free again and leads nowhere.
            assert (await visitor.get("/")).status_code == 404
        await sell_abroad(shops, merchant_id)
        assert await _change_slug(shops, merchant_id, "linen")
        async with visitor_at(shops, StorefrontSlug("linen-house")) as visitor:
            led = await visitor.get("/en/sg?country=SG")
            assert led.status_code == 303
            assert led.headers["location"] == (
                "http://linen.shops.mor/en/sg?country=SG"
            )
        assert await _change_slug(shops, merchant_id, "linen-house")
        async with visitor_at(shops, StorefrontSlug("linen")) as visitor:
            back = await visitor.get("/")
            assert back.headers["location"] == "http://linen-house.shops.mor/"

    run_shops(database_url, body)


def test_an_address_given_while_paused_is_kept_too(database_url: str) -> None:
    async def body(shops: Shops) -> None:
        merchant_id = await live_shop(shops, SHIRT)
        async with await connect(shops.url) as conn, transaction(conn):
            entry = await lock_entry_by_hand(conn, merchant_id)
            assert await pause(conn, entry, MERCHANT, shops.clock[0]) == Moved()
        assert await _change_slug(shops, merchant_id, "linen")
        assert await _change_slug(shops, merchant_id, "linen-house")
        async with visitor_at(shops, StorefrontSlug("linen")) as visitor:
            led = await visitor.get("/")
            assert led.headers["location"] == "http://linen-house.shops.mor/"

    run_shops(database_url, body)


def test_a_taken_address_is_refused_also_one_only_used_before(
    database_url: str,
) -> None:
    async def body(shops: Shops) -> None:
        first = await live_shop(shops, SHIRT)
        assert await _change_slug(shops, first, "linen")
        second = await _example(shops)
        for taken in ("linen", SLUG):
            assert not await _change_slug(shops, second, taken), taken
        assert await _change_slug(shops, second, "made-up")

    run_shops(database_url, body)


async def _example(shops: Shops) -> MerchantId:
    from_ours = "Example of ours"
    now, rng = shops.clock[0], shops.rng
    async with await connect(shops.url) as conn, transaction(conn):
        ours = await create_merchant(
            conn, from_ours, "Example Store", CountryCode("VN"), 10, MERCHANT, now, rng
        )
        slug = StorefrontSlug("example")
        await make_example(conn, ours.id, slug, MERCHANT, now, rng)
    return ours.id


def test_our_example_is_open_to_all_says_so_and_never_goes_live(
    database_url: str,
) -> None:
    async def body(shops: Shops) -> None:
        await live_shop(shops, SHIRT)
        ours = await _example(shops)
        async with visitor_at(shops, StorefrontSlug("example")) as visitor:
            page = await visitor.get("/en/sg")
            assert page.status_code == 200
            assert "This is an example shop" in page.text
        now = shops.clock[0]
        async with await connect(shops.url) as conn, transaction(conn):
            entry = await lock_entry_by_hand(conn, ours)
            refused = await go_live(conn, entry, ENV, MERCHANT, now)
            assert refused == NotMoved("example")
            assert await storefront_of(conn, ours) is not None

    run_shops(database_url, body)


async def _price_by_carrier(shops: Shops) -> None:
    """The market's express way is priced by its carrier, whom we have to ask."""
    now, rng = shops.clock[0], shops.rng
    async with await connect(shops.url) as conn, transaction(conn):
        await load_market(conn, live_market(), "carrier-priced", STAFF, now, rng)
        await create_carrier_account(
            conn,
            CarrierCode("carrier"),
            CarrierProvider.FAKE,
            ProviderAccountKind.FAKE,
            "http://mor/_fake/carrier/keyed/acct",
            VENDOR_TIMEOUT,
            timedelta(hours=24),
            PriceExpiry.CARRIER_FIRST,
            now,
            rng,
        )


def test_filling_a_cart_asks_the_carrier_and_looking_at_it_does_not(
    database_url: str,
) -> None:
    lookups = "SELECT count(*) FROM shipping_price_lookup"

    async def body(shops: Shops) -> None:
        await live_shop(shops, SHIRT)
        await _price_by_carrier(shops)
        async with await connect(shops.url) as conn:
            variant = await variant_of(conn, "LIN-S")
        async with visitor_at(shops, SLUG) as visitor:
            await visitor.get("/en/sg")
            assert await count_rows(shops.url, lookups) == 0
            await set_line(visitor, variant, 1)
            assert await count_rows(shops.url, lookups) == 1
            waits = await visitor.get("/en/sg/cart")
            assert "Working out shipping" in waits.text
            assert 'http-equiv="refresh"' in waits.text
            await work(shops)
            total = await visitor.get("/en/sg/cart")
            assert "Estimated total" in total.text
            assert 'http-equiv="refresh"' not in total.text
            # In another country nothing is held: a button asks, not the page.
            there = await visitor.get("/en/th/cart")
            assert "Work out the total" in there.text
            assert await count_rows(shops.url, lookups) == 1
            assert (await visitor.post("/en/th/cart/total")).status_code == 303
            assert await count_rows(shops.url, lookups) == 2

    run_shops(database_url, body)


def test_over_the_days_limit_the_cart_says_so_and_still_checks_out(
    database_url: str,
) -> None:
    async def body(shops: Shops) -> None:
        merchant_id = await live_shop(shops, SHIRT)
        await _price_by_carrier(shops)
        async with await connect(shops.url) as conn, transaction(conn):
            variant = await variant_of(conn, "LIN-S")
            limit = DAILY_STOREFRONT_ASKS
            day = shops.clock[0].date()
            source = VendorAskSource.STOREFRONT
            assert await take_vendor_asks(conn, merchant_id, source, day, limit, limit)
        async with visitor_at(shops, SLUG) as visitor:
            sent = await set_line(visitor, variant, 1)
            page = await visitor.get(sent.headers["location"])
            assert "worked out at checkout" in page.text
            started = await visitor.post("/en/sg/cart/checkout")
            assert started.status_code == 303

    run_shops(database_url, body)

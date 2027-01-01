"""A merchant's own address, from asking for it to its buyers opening it
(docs/design-in-shop.md §3)."""

import asyncio
import dataclasses
import random
from collections.abc import Awaitable, Callable
from datetime import timedelta

import httpx2
from postgresql_kit.rows import one_value

import tests.people.support
from mor.config import Environment
from mor.db.connect import Connection, connect
from mor.hosts.flow import Ended, end_host
from mor.hosts.looking import (
    LeadsElsewhere,
    Look,
    Opens,
    asks_the_network,
    on_this_machine,
)
from mor.hosts.records import HostFinding, HostState, HostUse, MerchantHost
from mor.hosts.store import HeldBy, answered_names, hold, lock_host, note_look
from mor.ids import DnsLabel, HostName, MerchantSku
from mor.public_ids import merchant_public_id
from tests.helpers import NO_HTTP, count_rows, settings_at
from tests.hosts.support import (
    ABROAD,
    OWNER,
    PAY,
    Names,
    ask,
    entering,
    its,
    look_until_quiet,
    looking_at,
    serve,
    states_of,
    target_of,
)
from tests.people.support import give, new_seller, post, sign_in
from tests.races import second_waits
from tests.shops.catalog import goods
from tests.shops.pages import enter, fetch, send
from tests.shops.support import Shops, run_shops, the_connection
from tests.storefront.support import (
    buy,
    live_shop,
    set_line,
    storefront,
    variant_of,
    visitor_at,
)


SHIRT = goods("p-1", "LIN-S")
STOREFRONT, CHECKOUT = HostUse.STOREFRONT, HostUse.CHECKOUT


async def _get(shops: Shops, url: str) -> httpx2.Response:
    shops.wired.control.cookies.clear()
    return await shops.wired.control.get(url)


async def _pass(shops: Shops, names: Names, minutes: int) -> None:
    shops.clock[0] += timedelta(minutes=minutes)
    look = looking_at(shops.url, names, shops.wired)
    await look_until_quiet(shops.url, shops.wired, look, shops.clock[0], shops.rng)


async def _own(shops: Shops, names: Names, host: HostName, used_for: HostUse) -> None:
    seller = (await the_connection(shops)).merchant_id
    await serve(
        shops.url, shops.wired, names, seller, host, used_for, shops.clock, shops.rng
    )


def test_an_address_is_used_once_its_record_leads_to_us_and_it_opens(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(shops: Shops) -> None:
        seller = await live_shop(shops, SHIRT)
        names = Names(gives_certificates=False)
        now, rng = shops.clock[0], shops.rng
        async with await connect(shops.url) as conn:
            host = await ask(conn, seller, ABROAD, STOREFRONT, now, rng)
            slug = (await storefront(conn, seller)).slug
            home = f"http://{slug}.shops.mor/en/sg"

            await _pass(shops, names, 0)
            assert (await _get(shops, f"http://{ABROAD}/en/sg")).status_code == 404
            assert (await _get(shops, f"http://{ABROAD}/sign-in")).status_code == 404

            names.records[ABROAD] = target_of(shops.url, host)
            await _pass(shops, names, 1)
            pointing = await its(conn, seller, STOREFRONT)
            assert pointing.state == HostState.POINTING
            assert pointing.finding == HostFinding.NOT_OPEN
            # Buyers are not sent to an address that a browser would warn of.
            assert (await _get(shops, home)).status_code == 200

            names.gives_certificates = True
            await _pass(shops, names, 1)
            assert (await its(conn, seller, STOREFRONT)).state == HostState.SERVING
            moved = await _get(shops, f"{home}?said=x")
            assert moved.headers["location"] == f"http://{ABROAD}/en/sg?said=x"
            shown = await _get(shops, f"http://{ABROAD}/en/sg")
            assert shown.status_code == 200
            assert (
                "form-action 'self' http://mor;"
                in (shown.headers["content-security-policy"])
            )

            names.gives_certificates = False  # a page that is slow for a moment
            await _pass(shops, names, 60 * 24)
            assert (await its(conn, seller, STOREFRONT)).state == HostState.SERVING
            assert await states_of(conn, host) == ["asked", "pointing", "serving"]

    run_shops(database_url, body, rng)


def test_a_record_taken_away_sends_buyers_to_our_address_until_it_is_back(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(shops: Shops) -> None:
        seller = await live_shop(shops, SHIRT)
        names = Names()
        await _own(shops, names, ABROAD, STOREFRONT)
        async with await connect(shops.url) as conn:
            slug = (await storefront(conn, seller)).slug
            home = f"http://{slug}.shops.mor/en/sg"
            record = names.records.pop(ABROAD)

            names.resolver_is_down = True  # which says nothing of the record
            await _pass(shops, names, 60 * 24)
            assert (await _get(shops, home)).status_code == 303
            names.resolver_is_down = False
            await _pass(shops, names, 60 * 24)
            assert (await _get(shops, home)).status_code == 200
            assert (await _get(shops, f"http://{ABROAD}/en/sg")).status_code == 404

            names.records[ABROAD] = "shops.elsewhere.example"
            await _pass(shops, names, 2)
            assert (await its(conn, seller, STOREFRONT)).found == (
                "shops.elsewhere.example"
            )
            names.records[ABROAD] = record
            await _pass(shops, names, 2)
            await _pass(shops, names, 2)
            assert (await _get(shops, home)).status_code == 303

    run_shops(database_url, body, rng)


def test_a_record_left_behind_gives_the_name_to_nobody_else(
    database_url: str, rng: random.Random
) -> None:
    async def body(shops: Shops) -> None:
        seller = await live_shop(shops, SHIRT)
        names = Names()
        await _own(shops, names, ABROAD, STOREFRONT)
        now, rng = shops.clock[0], shops.rng
        thief = await new_seller(shops.url, "Thief", now, rng)
        async with await connect(shops.url) as conn:
            ended = await entering(
                conn,
                seller,
                lambda entry: end_host(conn, entry, ABROAD, STOREFRONT, OWNER, now),
            )
            assert ended == Ended()
            await ask(conn, thief, ABROAD, CHECKOUT, now, rng)
            await _pass(shops, names, 1)
            assert (await its(conn, thief, CHECKOUT)).state == HostState.ASKED
        assert (await _get(shops, f"http://{ABROAD}/")).status_code == 404

    run_shops(database_url, body, rng)


def test_an_address_taken_away_while_we_look_stays_away(
    database_url: str, rng: random.Random
) -> None:
    async def body(shops: Shops) -> None:
        seller = await live_shop(shops, SHIRT)
        names = Names()
        now, rng = shops.clock[0], shops.rng
        async with await connect(shops.url) as conn:
            host = await ask(conn, seller, ABROAD, CHECKOUT, now, rng)
            names.records[ABROAD] = target_of(shops.url, host)
            look = looking_at(shops.url, names, shops.wired)

            async def taken_away_meanwhile(
                http: httpx2.AsyncClient, name: HostName, dns_label: DnsLabel
            ) -> Look:
                await entering(
                    conn,
                    seller,
                    lambda entry: end_host(conn, entry, name, CHECKOUT, OWNER, now),
                )
                return await look(http, name, dns_label)

            await look_until_quiet(
                shops.url, shops.wired, taken_away_meanwhile, now, rng
            )
            assert await states_of(conn, host) == ["asked", "ended"]

    run_shops(database_url, body, rng)


def test_a_name_goes_to_the_merchant_its_record_names_now(
    database_url: str, rng: random.Random
) -> None:
    async def body(shops: Shops) -> None:
        seller = await live_shop(shops, SHIRT)
        names = Names()
        await _own(shops, names, ABROAD, CHECKOUT)
        now, rng = shops.clock[0], shops.rng
        buyer = await new_seller(shops.url, "Who bought the name", now, rng)
        async with await connect(shops.url) as conn:
            host = await ask(conn, buyer, ABROAD, CHECKOUT, now, rng)
            names.records[ABROAD] = target_of(shops.url, host)
            await _pass(shops, names, 0)
            assert (await its(conn, buyer, CHECKOUT)).finding == HostFinding.ANOTHERS
            assert (await its(conn, seller, CHECKOUT)).state == HostState.ASKED
            await _pass(shops, names, 1)
            await _pass(shops, names, 1)
            assert (await its(conn, buyer, CHECKOUT)).state == HostState.SERVING

    run_shops(database_url, body, rng)


def test_of_two_that_take_a_name_at_once_the_second_waits_and_does_not_have_it(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(shops: Shops) -> None:
        now, rng = shops.clock[0], shops.rng
        hosts: list[MerchantHost] = []
        async with await connect(shops.url) as conn:
            for name in ("One", "Two"):
                seller = await new_seller(shops.url, name, now, rng)
                hosts.append(await ask(conn, seller, PAY, CHECKOUT, now, rng))
        held: list[object] = []

        def takes(number: int) -> Callable[[Connection], Awaitable[object]]:
            async def step(conn: Connection) -> None:
                host = await lock_host(conn, hosts[number].id)
                await note_look(conn, host, HostFinding.OPEN, None, now)
                held.append(await hold(conn, host, HostState.SERVING, OWNER, now))

            return step

        await second_waits(shops.url, takes(0), takes(1))
        assert held[1] == HeldBy(hosts[0].id)

    run_shops(database_url, body, rng)


def test_a_checkout_at_its_merchants_address_and_no_other_merchants(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(shops: Shops) -> None:
        seller = await live_shop(shops, SHIRT)
        before = await buy(shops, seller)
        names = Names()
        await _own(shops, names, PAY, CHECKOUT)
        other = await new_seller(shops.url, "Other", shops.clock[0], shops.rng)
        theirs = HostName("pay.other.example")
        await serve(
            shops.url,
            shops.wired,
            names,
            other,
            theirs,
            CHECKOUT,
            shops.clock,
            shops.rng,
        )
        async with await connect(shops.url) as conn:
            slug = (await storefront(conn, seller)).slug
            shirt = await variant_of(conn, MerchantSku("LIN-S"))
            token = await one_value(
                conn,
                "SELECT buyer_token FROM order_ WHERE id = %(id)s",
                {"id": before},
                str,
            )
        for origin in ("http://mor", f"http://{PAY}"):
            assert (await _get(shops, f"{origin}/o/{token}")).status_code == 200
        assert (await _get(shops, f"http://{theirs}/o/{token}")).status_code == 404
        async with visitor_at(shops, slug) as visitor:
            await set_line(visitor, shirt, 1)
            cart = await visitor.get("/en/sg/cart")
            policy = cart.headers["content-security-policy"]
            assert f"form-action 'self' http://{PAY};" in policy
            leads_to = (await visitor.post("/en/sg/cart/checkout")).headers["location"]
        assert leads_to.startswith(f"http://{PAY}/c/cs_")
        path = leads_to.removeprefix(f"http://{PAY}")
        assert (await _get(shops, leads_to)).status_code == 200
        assert (await _get(shops, f"http://mor{path}")).status_code == 200
        assert (await _get(shops, f"http://{theirs}{path}")).status_code == 404
        for page in ("/", "/sign-in", "/v1/balance", "/c/cs_x", "/o/x", "/staff"):
            assert (await _get(shops, f"http://{PAY}{page}")).status_code == 404

    run_shops(database_url, body, rng)


def test_a_cart_at_its_own_address_leads_back_there(
    database_url: str, rng: random.Random
) -> None:
    async def body(shops: Shops) -> None:
        await live_shop(shops, SHIRT)
        await _own(shops, Names(), ABROAD, STOREFRONT)
        async with await connect(shops.url) as conn:
            shirt = await variant_of(conn, MerchantSku("LIN-S"))
        origin = f"http://{ABROAD}"
        async with httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=shops.wired.app),
            base_url=origin,
            headers={"origin": origin},
        ) as visitor:
            await set_line(visitor, shirt, 1)
            started = await visitor.post("/en/sg/cart/checkout")
        assert started.headers["location"].startswith("http://mor/c/")
        async with await connect(shops.url) as conn:
            back = await one_value(
                conn, "SELECT cancel_url FROM checkout_session", {}, str
            )
        assert back == f"{origin}/en/sg/cart"

    run_shops(database_url, body, rng)


# --- the merchant's page -------------------------------------------------------------


def test_a_merchant_asks_for_an_address_looks_and_takes_it_away(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(shops: Shops) -> None:
        seller = await live_shop(shops, SHIRT)
        names = Names()
        form = {"used_for": "storefront", "host": f"https://{ABROAD}/"}
        page = await enter(shops, "address", form)
        async with await connect(shops.url) as conn:
            host = await its(conn, seller, STOREFRONT)
        assert target_of(shops.url, host) in page
        assert "We have not looked for it yet" in page
        await _pass(shops, names, 0)
        assert "we do not find the record" in (await fetch(shops, "address")).text

        names.records[ABROAD] = target_of(shops.url, host)
        shown = {"used_for": "storefront", "host": ABROAD}
        for _ in range(2):  # it leads to us, then it opens
            assert "We are looking" in await enter(shops, "address/look", shown)
            await _pass(shops, names, 0)
        assert "In use" in (await fetch(shops, "address")).text
        assert f"http://{ABROAD}" in (await fetch(shops, "share")).text
        staff = f"http://mor/staff/merchants/{merchant_public_id(seller)}"
        assert (
            f"{ABROAD}, for its storefront, is in use"
            in (await _get(shops, staff)).text
        )

        assert "Removed" in await enter(shops, "address/remove", shown)
        assert (await _get(shops, f"http://{ABROAD}/en/sg")).status_code == 404
        assert "removed before" in await enter(shops, "address/remove", shown)
        assert "removed before" in await enter(shops, "address/look", shown)

    run_shops(database_url, body, rng)


def test_an_address_that_cannot_be_used_is_refused_with_why(
    database_url: str, rng: random.Random
) -> None:
    async def body(shops: Shops) -> None:
        await live_shop(shops, SHIRT)

        async def refused(host: str, why: str, used_for: str = "storefront") -> None:
            form = {"used_for": used_for, "host": host}
            answer = await send(shops, "address", form)
            assert answer.status_code == 422
            assert why in answer.text

        await refused("fruit.example", "the domain itself")
        await refused("linen.shops.mor", "an address of ours")
        await refused("no name", "that is no address")
        await refused("", "check that each field")
        await enter(shops, "address", {"used_for": "storefront", "host": ABROAD})
        await refused("other.fruit.example", "you have such an address already")
        await refused(ABROAD, "need one each", "checkout")
        assert await count_rows(shops.url, "SELECT count(*) FROM merchant_host") == 1

    run_shops(database_url, body, rng)


def test_a_merchant_without_a_shop_has_an_address_for_its_checkout_alone(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(shops: Shops) -> None:
        seller = await new_seller(shops.url, "By API", shops.clock[0], shops.rng)
        await give(shops.wired, seller, "linh@example.com")
        token = await sign_in(shops.wired, "linh@example.com")
        path = f"/merchant/{merchant_public_id(seller)}/address"
        page = await tests.people.support.fetch(shops.wired, path, token)
        assert "Your checkout" in page.text
        assert "Your storefront" not in page.text
        form = {"used_for": "storefront", "host": ABROAD}
        assert (await post(shops.wired, path, form, token)).status_code == 404
        saved = await post(shops.wired, path, form | {"used_for": "checkout"}, token)
        assert saved.headers["location"] == f"{path}?said=address_asked"

    run_shops(database_url, body, rng)


# --- looking -------------------------------------------------------------------------


def test_a_certificate_is_only_for_a_name_whose_record_leads_to_us(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(shops: Shops) -> None:
        seller = await live_shop(shops, SHIRT)
        await _own(shops, Names(), ABROAD, STOREFRONT)
        async with await connect(shops.url) as conn:
            await ask(conn, seller, PAY, CHECKOUT, shops.clock[0], shops.rng)
            assert await answered_names(conn) == [ABROAD]

    run_shops(database_url, body, rng)


def test_a_server_asks_the_network_and_a_laptop_does_not() -> None:
    for environment, self_url, asks in (
        (Environment.PROD, "https://bordertabby.example", True),
        (Environment.TEST, "https://sandbox.bordertabby.example", True),
        (Environment.TEST, "http://127.0.0.1:8741", False),
        (Environment.DEV, "http://127.0.0.1:8741", False),
    ):
        settings = dataclasses.replace(
            settings_at("postgresql:///none", environment), self_url=self_url
        )
        assert asks_the_network(settings) == asks, (environment, self_url)


def test_on_a_laptop_only_this_machines_names_lead_here() -> None:
    label = DnsLabel("to-x")

    async def body() -> None:
        here = HostName("abroad.fruit.localhost")
        assert await on_this_machine(NO_HTTP, here, label) == Opens()
        assert await on_this_machine(NO_HTTP, ABROAD, label) == LeadsElsewhere(None)

    asyncio.run(body())

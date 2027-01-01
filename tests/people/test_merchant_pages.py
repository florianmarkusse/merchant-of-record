"""A merchant's pages for a person who signed in to us, without a script
(docs/design-sign-in.md §5). What the pages do is tested in a shop's admin
(tests/shops/test_shop_pages.py): here, who may, from where, and what differs."""

import asyncio
import random
import re
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace

import httpx2
import pytest
from postgresql_kit.connection import transaction
from postgresql_kit.rows import fetch_all, one_value

from mor.audit import ActorKind
from mor.db.connect import connect
from mor.ids import (
    MerchantId,
    ShopAppId,
    ShopConnectionId,
    ShopDomain,
    ShopProductId,
    new_uuid7,
)
from mor.markets.store import load_market
from mor.provider_accounts import ProviderAccountKind
from mor.public_ids import (
    merchant_public_id,
    order_public_id,
    shop_public_id,
)
from mor.shops import registry
from mor.shops.apps import create_app
from mor.shops.port import AccessGranted
from mor.shops.records import ShopApp, ShopPlatform, SyncMode, TokenMode
from mor.shops.store import connect_shop
from mor.web.shop_layout import HOME, SIGN_IN
from tests.helpers import KEYS, VENDOR_TIMEOUT, count_rows, empty_tables, wire
from tests.people.support import SITE, fetch, give, home, new_seller, post, sign_in
from tests.quote.fixtures import quote_market
from tests.races import new_race, run_race, second_stops_at
from tests.shops.catalog import goods, put
from tests.shops.support import (
    SHOP,
    STAFF,
    Shops,
    compare_now,
    install,
    open_app,
    set_taxes,
    the_connection,
    uninstall,
    with_shops,
    work,
)
from tests.storefront.support import buy, live_shop


LINH, MINH = "linh@example.com", "minh@example.com"
SHIRT = goods("p-1", "LIN-S")
PAGES = (
    "products",
    "orders",
    "defaults",
    "boxes",
    "quantities",
    "storefront",
    "share",
    "people",
)
SMALL = {
    "name": "Small",
    "length_mm": "200",
    "width_mm": "150",
    "height_mm": "50",
    "weight_g": "40",
    "max_goods_g": "900",
}
BOXES = "SELECT count(*) FROM merchant_box"


@dataclass(frozen=True, kw_only=True)
class Signed:
    """Linh, who has the pages of the shop's merchant."""

    shops: Shops
    merchant_id: MerchantId
    connection_id: ShopConnectionId
    token: str

    # The address of the shop's pages.
    base: str


def _run(
    url: str, body: Callable[[Signed], Awaitable[None]], rng: random.Random
) -> None:
    async def opened(shops: Shops) -> None:
        async with await connect(url) as conn, transaction(conn):
            now, rng = shops.clock[0], shops.rng
            await load_market(conn, quote_market(), "test", STAFF, now, rng)
        await install(shops)
        await put(shops, SHIRT)
        assert (await open_app(shops)).status_code == 200
        await work(shops)
        await body(await _signed(shops))

    asyncio.run(with_shops(url, "signed", opened, rng))


async def _signed(shops: Shops) -> Signed:
    connection = await the_connection(shops)
    await give(shops.wired, connection.merchant_id, LINH)
    return Signed(
        shops=shops,
        merchant_id=connection.merchant_id,
        connection_id=connection.id,
        token=await sign_in(shops.wired, LINH),
        base=f"{HOME}/{shop_public_id(connection.id)}",
    )


async def _see(signed: Signed, path: str) -> str:
    page = await fetch(signed.shops.wired, f"{signed.base}/{path}", signed.token)
    assert page.status_code == 200, (path, page.status_code, page.text)
    return page.text


async def _send(signed: Signed, path: str, form: dict[str, str]) -> httpx2.Response:
    return await post(signed.shops.wired, f"{signed.base}/{path}", form, signed.token)


async def _enter(signed: Signed, path: str, form: dict[str, str]) -> str:
    """The page a form leads to once it did its work."""
    answer = await _send(signed, path, form)
    assert answer.status_code == 303, (answer.status_code, answer.text)
    leads_to = answer.headers["location"]
    page = await fetch(signed.shops.wired, leads_to, signed.token)
    assert page.status_code == 200, page.text
    return page.text


async def _product_path(signed: Signed) -> str:
    async with await connect(signed.shops.url) as conn:
        product_id = await one_value(conn, "SELECT id FROM product", {}, uuid.UUID)
    return f"products/prd_{product_id.hex}"


# --- who may, and from where ---------------------------------------------------------


def test_a_person_enters_what_its_shop_lacks_and_is_named_for_it(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(signed: Signed) -> None:
        start = (await home(signed.shops.wired, signed.token)).text
        assert f'<a href="{signed.base}/products">{SHOP}</a>' in start
        assert "Linen shirt" in await _see(signed, "products")
        for path in PAGES:
            page = await _see(signed, path)
            assert "<script" not in page
            links = re.findall(r'(?:href|action)="(/[^"]*)"', page)
            for link in links:
                known = (f"{signed.base}/", "/static/", HOME)
                assert link.startswith(known), (path, link)
        saved = await _enter(signed, "boxes", SMALL)
        assert "Saved." in saved and "200 × 150 × 50" in saved
        async with await connect(signed.shops.url) as conn:
            who = await one_value(
                conn,
                "SELECT s.actor_kind || ' ' || p.email FROM merchant_box_set s"
                " JOIN person p ON p.id::text = s.actor_id",
                {},
                str,
            )
        assert who == f"{ActorKind.PERSON} {LINH}"

    _run(database_url, body, rng)


def test_nobody_opens_a_merchants_pages_but_its_people(
    database_url: str, rng: random.Random
) -> None:
    async def body(signed: Signed) -> None:
        wired = signed.shops.wired
        other = await new_seller(
            signed.shops.url, "Silk House", signed.shops.clock[0], signed.shops.rng
        )
        await give(wired, other, MINH)
        stranger = await sign_in(wired, MINH)
        product = await _product_path(signed)
        for path in (*PAGES, product):
            address = f"{signed.base}/{path}"
            anyone = await fetch(wired, address, None)
            assert anyone.status_code == 303, path
            assert anyone.headers["location"] == SIGN_IN
            refused = await fetch(wired, address, stranger)
            assert refused.status_code == 404, path
            assert "Linen" not in refused.text
        merchants = f"{HOME}/{merchant_public_id(signed.merchant_id)}/products"
        assert (await fetch(wired, merchants, stranger)).status_code == 404
        for place in ("shop_1", "mer_1", "x", shop_public_id(ShopConnectionId(other))):
            gone = await fetch(wired, f"{HOME}/{place}/products", signed.token)
            assert gone.status_code == 404, place
        for path, form in (
            ("boxes", SMALL),
            (f"{product}/own", {"origin": "TH"}),
            ("people", {"email": MINH}),
            ("storefront/name", {"name": "Mine"}),
        ):
            address = f"{signed.base}/{path}"
            assert (await post(wired, address, form, stranger)).status_code == 404
            assert (await post(wired, address, form)).headers["location"] == SIGN_IN
            elsewhere = await wired.control.post(
                f"{SITE}{address}",
                data=form,
                headers={
                    "origin": "http://evil.example",
                    "cookie": f"session={signed.token}",
                },
            )
            assert elsewhere.status_code == 403, path
        assert await count_rows(signed.shops.url, BOXES) == 0
        assert MINH not in await _see(signed, "people")

    _run(database_url, body, rng)


def test_the_cookie_opens_nothing_in_a_shops_admin(
    database_url: str, rng: random.Random
) -> None:
    async def body(signed: Signed) -> None:
        address = f"/shops/{signed.shops.app.id}/products"
        answer = await fetch(signed.shops.wired, address, signed.token)
        assert answer.status_code == 401

    _run(database_url, body, rng)


def test_a_shop_that_left_is_told_to_write_to_us(
    database_url: str, rng: random.Random
) -> None:
    async def body(signed: Signed) -> None:
        await uninstall(signed.shops)
        await work(signed.shops)
        wired = signed.shops.wired
        shown = await fetch(wired, f"{signed.base}/products", signed.token)
        sent = await _send(signed, "boxes", SMALL)
        for answer in (shown, sent):
            assert answer.status_code == 409
            assert "Write to us" in answer.text
        start = (await home(wired, signed.token)).text
        assert f"{SHOP}: not connected any more" in start
        # Nor from the address of a merchant without a shop: its data is deleted soon.
        merchants = f"{HOME}/{merchant_public_id(signed.merchant_id)}"
        assert (await fetch(wired, f"{merchants}/boxes", signed.token)).headers[
            "location"
        ] == HOME
        late = await post(wired, f"{merchants}/boxes", SMALL, signed.token)
        assert late.headers["location"] == HOME
        assert await count_rows(signed.shops.url, BOXES) == 0

    _run(database_url, body, rng)


# --- a merchant without a shop -------------------------------------------------------


def test_a_merchant_without_a_shop_has_the_pages_that_need_none(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(shops: Shops) -> None:
        wired = shops.wired
        seller = await new_seller(shops.url, "Linen House", shops.clock[0], shops.rng)
        await give(wired, seller, LINH)
        token = await sign_in(wired, LINH)
        base = f"{HOME}/{merchant_public_id(seller)}"
        assert (
            f'<a href="{base}/products">Linen House</a>'
            in (await home(wired, token)).text
        )
        needs_shop = ("quantities", "storefront", "share")
        for path in PAGES:
            page = await fetch(wired, f"{base}/{path}", token)
            assert page.status_code == (404 if path in needs_shop else 200), path
            for missing in needs_shop:
                assert f'href="{base}/{missing}"' not in page.text, path
        for path, form in (
            ("prices", {"setting_number": "1", "reading": "as_listed"}),
            ("quantities", {"quantity": "1", "seen": "0" * 64}),
            ("storefront/state", {"move": "go_live"}),
        ):
            refused = await post(wired, f"{base}/{path}", form, token)
            assert refused.status_code == 404, path
        saved = await post(wired, f"{base}/boxes", SMALL, token)
        assert saved.headers["location"] == f"{base}/boxes?said=saved"
        assert await count_rows(shops.url, BOXES) == 1

    asyncio.run(with_shops(database_url, "signed", body, rng))


# --- a form that is refused ----------------------------------------------------------


WEAVER = {"name": "Weaver & Co.", "line1": "1 Loom Street", "city": "Hue"}


@pytest.mark.parametrize(
    ("path", "form", "kept"),
    [
        (
            "boxes",
            SMALL | {"name": " ", "length_mm": "210"},
            (
                'name="length_mm" pattern="[1-9][0-9]{0,3}" title="A whole number"'
                ' value="210"',
            ),
        ),
        (
            "makers",
            WEAVER | {"country": "ZZ"},
            ('name="name" value="Weaver &amp; Co."', 'value="1 Loom Street"'),
        ),
        (
            "type-weights",
            {"product_type": "Shirts", "weight_g": "0.5"},
            ('title="A whole number" value="0.5"',),
        ),
        ("defaults", {"origin": "TH", "maker": "x"}, ('<option value="TH" selected>',)),
        (
            "PRODUCT/own",
            {"origin": "TH", "weight_g": "heavy"},
            ('<option value="TH" selected>', 'title="A whole number" value="heavy"'),
        ),
        (
            "prices",
            {"setting_number": "2", "reading": "tax_taken_out"},
            ('value="tax_taken_out" required checked',),
        ),
        (
            "quantities",
            {"quantity": "many", "seen": "0" * 64},
            ('required value="many"',),
        ),
        ("storefront/name", {"name": "Li\tnen"}, ('value="Li\tnen"',)),
        ("storefront/email", {"email": "linh"}, ('value="linh"',)),
        ("people", {"email": "a@example.com, b"}, ('value="a@example.com, b"',)),
    ],
)
def test_a_refused_form_comes_back_with_what_was_typed(
    database_url: str,
    path: str,
    form: dict[str, str],
    kept: tuple[str, ...],
    rng: random.Random,
) -> None:
    async def body(signed: Signed) -> None:
        if path == "prices":
            await set_taxes(signed.shops, included=True)
            await compare_now(signed.shops)
        where = path.replace("PRODUCT", await _product_path(signed))
        refused = await _send(signed, where, form)
        assert refused.status_code == 422
        assert refused.text.count('role="alert"') == 1
        assert re.search(r'role="alert">Not (saved|added)', refused.text)
        for words in kept:
            assert refused.text.count(words) == 1, words
        assert f'action="{signed.base}/{where}"' in refused.text
        assert "People</a>" in refused.text, "it is the page itself"

    _run(database_url, body, rng)


# --- its people ----------------------------------------------------------------------


async def _person_id(url: str, email: str) -> str:
    async with await connect(url) as conn:
        return await one_value(
            conn,
            "SELECT id::text FROM person WHERE email = %(email)s",
            {"email": email},
            str,
        )


def test_a_person_adds_and_removes_colleagues_and_never_itself(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(signed: Signed) -> None:
        wired, url = signed.shops.wired, signed.shops.url
        mails = len(wired.mailbox)
        added = await _enter(signed, "people", {"email": " Minh@Example.com"})
        assert "Added. We sent no email" in added and MINH in added
        assert "http://mor/sign-in" in added
        assert len(wired.mailbox) == mails
        again = await _enter(signed, "people", {"email": MINH})
        assert "can sign in already" in again
        colleague = await sign_in(wired, MINH)
        page = await fetch(wired, f"{signed.base}/people", colleague)
        assert page.status_code == 200
        minh, linh = await _person_id(url, MINH), await _person_id(url, LINH)
        assert f'value="{minh}"' not in page.text, "no button for itself"
        for person, said in ((minh, "Removed: that"), (minh, "was removed before")):
            assert said in await _enter(signed, "people/end", {"person": person})
        gone = await fetch(wired, f"{signed.base}/people", colleague)
        assert gone.status_code == 404
        itself = await _send(signed, "people/end", {"person": linh})
        assert itself.status_code == 422
        assert "you cannot remove yourself" in itself.text
        assert LINH in await _see(signed, "people")

    _run(database_url, body, rng)


@dataclass(frozen=True)
class _Given:
    email: str


async def _people_now(url: str) -> list[str]:
    async with await connect(url) as conn:
        rows = await fetch_all(
            conn,
            """
            SELECT p.email FROM person p WHERE (
              SELECT a.state FROM merchant_access a WHERE a.person_id = p.id
              ORDER BY a.merchant_id, a.number DESC LIMIT 1
            ) = 'given'
            ORDER BY p.email
            """,
            {},
            _Given,
        )
    return [row.email for row in rows]


def test_of_two_who_remove_each_other_at_once_one_stays(
    database_url: str, rng: random.Random
) -> None:
    """The second stops after each number of statements until the first is done."""

    async def at_once(signed: Signed, stop: int) -> None:
        shops = signed.shops
        await _enter(signed, "people", {"email": MINH})
        colleague = await sign_in(shops.wired, MINH)
        race = new_race(second_stops_at(stop))
        racing = wire(
            shops.url,
            lambda: shops.clock[0],
            lambda: shops.rng,
            open_connection=race.open_connection,
        )
        statuses: list[int] = []

        async def remove(email: str, token: str) -> None:
            person = await _person_id(shops.url, email)
            answer = await racing.control.post(
                f"{SITE}{signed.base}/people/end",
                data={"person": person},
                headers={"origin": SITE, "cookie": f"session={token}"},
            )
            statuses.append(answer.status_code)

        await run_race(
            shops.url, race, [remove(MINH, signed.token), remove(LINH, colleague)]
        )
        await racing.http.aclose()
        await racing.control.aclose()
        assert sorted(statuses) == [303, 404], (stop, statuses)
        assert len(await _people_now(shops.url)) == 1, stop

    for stop in range(12):
        asyncio.run(empty_tables(database_url))

        async def body(signed: Signed, stop: int = stop) -> None:
            await at_once(signed, stop)

        _run(database_url, body, rng)


# --- what differs by platform --------------------------------------------------------


def test_an_order_is_confirmed_by_a_person_who_signed_in(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(shops: Shops) -> None:
        merchant_id = await live_shop(shops, SHIRT)
        order_id = await buy(shops, merchant_id)
        signed = await _signed(shops)
        order = f"orders/{order_public_id(order_id)}"
        assert "Answer before" in await _see(signed, "orders")
        said = await _enter(signed, f"{order}/answer", {"answer": "confirm"})
        assert "Confirmed: its label" in said
        await work(shops)
        # A label itself is fetched in tests_browser/test_storefront_smoke.py.
        label = f"{signed.base}/{order}/label"
        assert (await fetch(shops.wired, label, signed.token)).status_code == 404
        nobody = await fetch(shops.wired, label, None)
        assert nobody.headers["location"] == SIGN_IN

    asyncio.run(with_shops(database_url, "signed", body, rng))


@pytest.mark.parametrize(
    ("platform", "in_shopify"),
    [(ShopPlatform.WOOCOMMERCE, False), (ShopPlatform.SHOPIFY, True)],
)
def test_a_page_speaks_of_the_platform_its_shop_is_on(
    database_url: str, platform: ShopPlatform, *, in_shopify: bool, rng: random.Random
) -> None:
    async def body(shops: Shops) -> None:
        now, rng, url = shops.clock[0], shops.rng, shops.url
        seller = await new_seller(url, "Linen House", now, rng)
        async with await connect(url) as conn, transaction(conn):
            app_id = ShopAppId(new_uuid7(now, rng))
            await create_app(
                conn,
                KEYS,
                ShopApp(
                    id=app_id,
                    platform=platform,
                    kind=ProviderAccountKind.FAKE,
                    name="test-real",
                    base_url="https://shop.example",
                    timeout=VENDOR_TIMEOUT,
                    token_mode=TokenMode.STATIC_CREDENTIAL,
                    sync_mode=SyncMode.POLLING,
                    client_id=None,
                    client_secret=None,
                    signing_key=None,
                    copies=None,
                ),
                now,
                rng,
            )
            connection_id = await connect_shop(
                conn,
                KEYS,
                app_id,
                seller,
                ShopDomain("linen.example"),
                AccessGranted(token="made-up", lasts=None, refresh_token=None),
                False,
                STAFF,
                now,
                rng,
            )
        await give(shops.wired, seller, LINH)
        token = await sign_in(shops.wired, LINH)
        base = f"{HOME}/{shop_public_id(connection_id)}"
        share = (await fetch(shops.wired, f"{base}/share", token)).text
        assert ("In your Shopify admin" in share) == in_shopify
        assert ("A menu or a notice in your shop" in share) != in_shopify
        where = (await fetch(shops.wired, f"{base}/storefront", token)).text
        assert ("the brand settings of your shop" in where) == in_shopify

    asyncio.run(with_shops(database_url, "signed", body, rng))


def test_a_product_in_the_shop_is_linked_to_where_a_browser_can_go(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(signed: Signed) -> None:
        page = await _see(signed, await _product_path(signed))
        link = f"{signed.shops.app.base_url}/{SHOP}/admin/products/p-1"
        assert f'<a href="{link}">See it in your shop</a>' in page

    _run(database_url, body, rng)


def test_shopifys_address_of_a_product_opens_in_its_admin_alone(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(shops: Shops) -> None:
        app = replace(shops.app, platform=ShopPlatform.SHOPIFY)
        product = ShopProductId("gid://shopify/Product/7")
        inside = registry.product_address(app, SHOP, product, in_admin=True)
        assert inside == "shopify://admin/products/7"
        assert registry.product_address(app, SHOP, product, in_admin=False) is None

    asyncio.run(with_shops(database_url, "signed", body, rng))

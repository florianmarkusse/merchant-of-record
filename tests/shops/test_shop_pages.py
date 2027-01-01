"""Our pages in a shop's admin (docs/design-storefront.md §9): who may see and frame
them, and what a merchant enters there."""

import asyncio
import random
import re
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import timedelta
from fractions import Fraction

import httpx2
import pytest
from postgresql_kit.connection import transaction
from postgresql_kit.rows import one_value

from mor.catalog.boxes import Box, boxes_in_force
from mor.catalog.defaults import catalog_defaults, makers_of
from mor.catalog.shop_prices import AsListed, TaxTakenOut, shop_prices_of
from mor.catalog.store import products_of
from mor.db.connect import connect
from mor.ids import CountryCode, ProductId, ShopDomain, ShopProductId
from mor.markets.store import load_market
from mor.public_ids import product_public_id
from mor.shops import registry, shopify
from mor.web.csp import embedded_policy
from tests.helpers import count_rows, empty_tables, wire
from tests.quote.fixtures import quote_market
from tests.races import new_race, run_race, second_stops_at, work_until_idle
from tests.shops.catalog import goods, put, sharing, size
from tests.shops.pages import address, enter, fetch, send
from tests.shops.support import (
    SHOP,
    STAFF,
    Shops,
    compare_now,
    install,
    open_app,
    session_token,
    set_taxes,
    the_connection,
    uninstall,
    with_shops,
    work,
)


OTHER_SHOP = ShopDomain("silk.example")
SHIRT = goods("p-1", "LIN-S")
PAGES = ("products", "defaults", "boxes")
SMALL = {
    "name": "Small",
    "length_mm": "200",
    "width_mm": "150",
    "height_mm": "50",
    "weight_g": "40",
    "max_goods_g": "900",
}
WEAVER = {
    "name": "Weaver Co.",
    "line1": "1 Loom Street",
    "city": "Hue",
    "country": "VN",
}


def _run(
    url: str, body: Callable[[Shops], Awaitable[None]], rng: random.Random
) -> None:
    """In a shop that opened our app and whose one product we have read."""

    async def opened(shops: Shops) -> None:
        async with await connect(url) as conn, transaction(conn):
            now, rng = shops.clock[0], shops.rng
            await load_market(conn, quote_market(), "test", STAFF, now, rng)
        await install(shops)
        await put(shops, SHIRT)
        assert (await open_app(shops)).status_code == 200
        await work(shops)
        await body(shops)

    asyncio.run(with_shops(url, "signed", opened, rng))


async def _product_path(shops: Shops) -> str:
    async with await connect(shops.url) as conn:
        connection = await the_connection(shops)
        (product,) = await products_of(conn, connection.merchant_id)
    return f"products/{product_public_id(product.id)}"


def _directive(answer: httpx2.Response, name: str) -> str:
    (policy,) = answer.headers.get_list("content-security-policy")
    for directive in policy.split("; "):
        if directive.startswith(f"{name} "):
            return directive.removeprefix(f"{name} ")
    raise AssertionError(f"no {name} in {policy}")


# --- who sees and frames them --------------------------------------------------------


def test_only_the_shell_may_be_framed_and_it_holds_nothing_of_the_merchant(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(shops: Shops) -> None:
        shell = await shops.wired.control.get(
            f"http://mor/shops/{shops.app.id}?shop={SHOP}"
        )
        assert shell.status_code == 200
        assert _directive(shell, "frame-ancestors") == "http://mor"
        assert _directive(shell, "script-src") == "'self' http://mor"
        assert "Linen" not in shell.text
        scripts = re.findall(r'<script src="([^"?]+)', shell.text)
        assert scripts == [
            "http://mor/_fake/shop/js/bridge.js",
            "/static/js/shop_app.js",
        ]
        page = await fetch(shops, "products")
        assert "Linen shirt" in page.text
        assert _directive(page, "frame-ancestors") == "'none'"
        assert page.headers["cache-control"] == "no-store"

    _run(database_url, body, rng)


@pytest.mark.parametrize("query", ["", "?shop=", "?shop=a.example%20*", "?shop=%2A"])
def test_an_address_that_names_no_shop_gives_no_page_to_frame(
    database_url: str, query: str, rng: random.Random
) -> None:
    async def body(shops: Shops) -> None:
        shell = await shops.wired.control.get(f"http://mor/shops/{shops.app.id}{query}")
        assert shell.status_code == 400
        assert _directive(shell, "frame-ancestors") == "'none'"

    asyncio.run(with_shops(database_url, "signed", body, rng))


def test_shopifys_admin_and_that_shop_alone_may_frame_us() -> None:
    frame = shopify.admin_frame("linen.myshopify.com")
    assert frame is not None
    policy = embedded_policy(frame.script_url, frame.framed_by)
    assert (
        "frame-ancestors https://linen.myshopify.com https://admin.shopify.com;"
        in policy
    )
    assert "script-src 'self' https://cdn.shopify.com;" in policy
    for shop in (
        "linen.example",
        "*.myshopify.com",
        "myshopify.com",
        "a.b.myshopify.com",
        "linen.myshopify.com evil.example",
        "linen.myshopify.com\n",
        "linen.myshopify.com.evil.example",
    ):
        assert shopify.admin_frame(shop) is None, shop
    product = ShopProductId("gid://shopify/Product/7")
    assert shopify.product_address(product) == "shopify://admin/products/7"


def test_a_request_without_a_session_in_force_is_refused_and_may_ask_again(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(shops: Shops) -> None:
        old = await session_token(shops)
        shops.clock[0] += timedelta(minutes=2)
        retry = registry.retry_header(shops.app)
        for headers in ({}, {"authorization": f"Bearer {old}"}):
            for path in PAGES:
                page = await shops.wired.control.get(
                    address(shops, path), headers=headers
                )
                assert page.status_code == 401
                assert page.headers[retry.name] == retry.value
                assert "Linen shirt" not in page.text
            form = await shops.wired.control.post(
                address(shops, "boxes"), data=SMALL, headers=headers
            )
            assert form.status_code == 401
        opening = await shops.wired.control.post(
            address(shops, "open"), headers={"authorization": f"Bearer {old}"}
        )
        assert opening.status_code == 401
        assert opening.headers[retry.name] == retry.value
        assert await count_rows(shops.url, "SELECT count(*) FROM merchant_box") == 0

    _run(database_url, body, rng)


def test_a_shop_that_is_not_connected_is_told_to_open_the_app_again(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(shops: Shops) -> None:
        await install(shops, OTHER_SHOP)
        never = await fetch(shops, "products", OTHER_SHOP)
        token = await session_token(shops)
        await uninstall(shops)
        await work(shops)
        headers = {"authorization": f"Bearer {token}"}
        gone = await shops.wired.control.get(
            address(shops, "products"), headers=headers
        )
        form = await shops.wired.control.post(
            address(shops, "boxes"), data=SMALL, headers=headers
        )
        for answer in (never, gone, form):
            assert answer.status_code == 409
            assert "Open the app again" in answer.text
        assert await count_rows(shops.url, "SELECT count(*) FROM merchant_box") == 0

    _run(database_url, body, rng)


def test_a_form_sent_as_the_shop_removes_our_app_is_saved_or_refused(
    database_url: str,
    rng: random.Random,
) -> None:
    """It stops after each number of statements until the shop counts as uninstalled, or
    waits for it."""
    boxes = "SELECT count(*) FROM merchant_box"

    async def at_once(shops: Shops, stop: int) -> int:
        token = await session_token(shops)
        await uninstall(shops)
        race = new_race(second_stops_at(stop))
        racing = wire(
            shops.url,
            lambda: shops.clock[0],
            lambda: shops.rng,
            open_connection=race.open_connection,
        )
        statuses: list[int] = []

        async def send_box() -> None:
            answer = await racing.control.post(
                address(shops, "boxes"),
                data=SMALL,
                headers={"authorization": f"Bearer {token}"},
            )
            statuses.append(answer.status_code)

        async def removal() -> None:
            async with await connect(
                shops.url, open_connection=race.open_connection
            ) as conn:
                now, rng = shops.clock[0], shops.rng
                await work_until_idle(conn, shops.wired.http, now, rng, [])

        await run_race(shops.url, race, [removal(), send_box()])
        await racing.http.aclose()
        await racing.control.aclose()
        return statuses[0]

    seen: list[int] = []
    for stop in range(20):
        asyncio.run(empty_tables(database_url))

        async def body(shops: Shops, stop: int = stop) -> None:
            status = await at_once(shops, stop)
            seen.append(status)
            assert await count_rows(shops.url, boxes) == (1 if status == 303 else 0)

        _run(database_url, body, rng)
    assert set(seen) == {303, 409}, seen


def test_a_merchant_neither_sees_nor_changes_anothers_product(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(shops: Shops) -> None:
        path = await _product_path(shops)
        maker = await enter(shops, "makers", WEAVER | {"as_default": "yes"})
        assert "Weaver Co." in maker
        await install(shops, OTHER_SHOP)
        token = await session_token(shops, OTHER_SHOP)
        opened = await shops.wired.control.post(
            address(shops, "open"), headers={"authorization": f"Bearer {token}"}
        )
        assert opened.status_code == 200
        assert "Linen shirt" not in (await fetch(shops, "products", OTHER_SHOP)).text
        assert "Weaver Co." not in (await fetch(shops, "defaults", OTHER_SHOP)).text
        assert (await fetch(shops, path, OTHER_SHOP)).status_code == 404
        own = {"origin": "TH", "weight_g": "300"}
        answer = await send(shops, f"{path}/own", own, OTHER_SHOP)
        assert answer.status_code == 404
        async with await connect(shops.url) as conn:
            touched = await one_value(
                conn, "SELECT count(own_changed_at) FROM product", {}, int
            )
            maker_id = await one_value(conn, "SELECT id FROM maker", {}, uuid.UUID)
        assert touched == 0
        # Nor names another's maker.
        page = await enter(shops, "defaults", {"maker": str(maker_id)}, OTHER_SHOP)
        assert "that maker is not there any more" in page

    _run(database_url, body, rng)


# --- what is entered -----------------------------------------------------------------


def test_what_the_merchant_enters_is_no_longer_asked_of_it(
    database_url: str, rng: random.Random
) -> None:
    async def body(shops: Shops) -> None:
        before = (await fetch(shops, "products")).text
        assert "a box that takes it, who makes it" in before
        saved = await enter(shops, "boxes", SMALL)
        assert "Saved." in saved and "200 × 150 × 50" in saved
        await enter(shops, "makers", WEAVER | {"as_default": "yes"})
        after = (await fetch(shops, "products")).text
        assert "a box that takes it" not in after and "who makes it" not in after
        assert "our customs code" in after
        connection = await the_connection(shops)
        async with await connect(shops.url) as conn:
            actor = await one_value(
                conn, "SELECT actor_id FROM merchant_box_set", {}, str
            )
            (maker,) = await makers_of(conn, connection.merchant_id)
            defaults = await catalog_defaults(conn, connection.merchant_id)
        assert actor == f"{SHOP}/person-1"
        assert defaults.maker_id == maker

    _run(database_url, body, rng)


def test_a_box_is_changed_and_removed_by_its_name(
    database_url: str, rng: random.Random
) -> None:
    async def in_force(shops: Shops) -> list[Box]:
        connection = await the_connection(shops)
        async with await connect(shops.url) as conn:
            return list(await boxes_in_force(conn, connection.merchant_id))

    async def body(shops: Shops) -> None:
        await enter(shops, "boxes", SMALL)
        await enter(shops, "boxes", SMALL | {"name": "Large", "length_mm": "500"})
        await enter(shops, "boxes", SMALL | {"name": " Small ", "weight_g": "0"})
        boxes = await in_force(shops)
        assert [box.name for box in boxes] == ["Small", "Large"]
        assert boxes[0].weight_g == 0
        assert "Removed." in await enter(shops, "boxes/remove", {"name": "Small"})
        assert [box.name for box in await in_force(shops)] == ["Large"]
        for number in range(19):
            await enter(shops, "boxes", SMALL | {"name": f"Box {number}"})
        refused = await send(shops, "boxes", SMALL)
        assert refused.status_code == 422
        assert "20 boxes at most" in refused.text

    _run(database_url, body, rng)


def test_a_form_without_a_value_goes_back_to_the_default(
    database_url: str, rng: random.Random
) -> None:
    async def body(shops: Shops) -> None:
        path = await _product_path(shops)
        await enter(shops, "defaults", {"origin": "TH"})
        await enter(
            shops, "type-weights", {"product_type": "Shirts", "weight_g": "250"}
        )
        page = (await fetch(shops, path)).text
        assert "As the shop's default: Thailand" in page
        assert "250 g" in page
        await enter(shops, f"{path}/own", {"origin": "VN", "weight_g": "300"})
        await enter(shops, f"{path}/own", {"origin": "", "weight_g": ""})
        said = await enter(
            shops, "type-weights", {"product_type": "Shirts", "weight_g": ""}
        )
        assert "Removed." in said
        connection = await the_connection(shops)
        async with await connect(shops.url) as conn:
            (product,) = await products_of(conn, connection.merchant_id)
            defaults = await catalog_defaults(conn, connection.merchant_id)
        assert product.details.origin_country is None
        assert product.details.weight_g is None
        assert defaults.origin_country == CountryCode("TH")
        assert defaults.type_weights == {}

    _run(database_url, body, rng)


@pytest.mark.parametrize(
    ("path", "form"),
    [
        ("boxes", SMALL | {"length_mm": "0"}),
        ("boxes", SMALL | {"length_mm": "10001"}),
        ("boxes", SMALL | {"max_goods_g": "1.5"}),
        ("boxes", SMALL | {"name": "  "}),
        ("boxes", SMALL | {"name": "a\x00b"}),
        ("boxes", {"name": "Small"}),
        ("makers", WEAVER | {"country": "ZZ"}),
        ("makers", WEAVER | {"name": ""}),
        ("defaults", {"origin": "ZZ"}),
        ("defaults", {"maker": "no uuid"}),
        ("type-weights", {"product_type": "Shirts", "weight_g": "-1"}),
        ("prices", {"setting_number": "1", "reading": "tax_taken_out"}),
        ("prices", {"setting_number": "1", "reading": "tax_taken_out", "rate": "0"}),
        ("prices", {"setting_number": "1", "reading": "tax_taken_out", "rate": "100"}),
        ("prices", {"setting_number": "1", "reading": "guess"}),
    ],
)
def test_a_form_we_cannot_read_writes_nothing(
    database_url: str, path: str, form: dict[str, str], rng: random.Random
) -> None:
    async def body(shops: Shops) -> None:
        refused = await send(shops, path, form)
        assert refused.status_code == 422
        assert 'role="alert">Not saved' in refused.text
        async with await connect(shops.url) as conn:
            written = await one_value(
                conn,
                """
                SELECT (SELECT count(*) FROM merchant_box)
                     + (SELECT count(*) FROM maker)
                     + (SELECT count(*) FROM catalog_defaults)
                     + (SELECT count(*) FROM product_type_weight)
                     + (SELECT count(*) FROM shop_price_answer)
                """,
                {},
                int,
            )
        assert written == 0

    _run(database_url, body, rng)


# --- prices --------------------------------------------------------------------------


def test_every_page_asks_how_to_read_prices_with_tax_until_it_is_answered(
    database_url: str,
    rng: random.Random,
) -> None:
    asks = "How should we read your prices?"

    async def answer_in_force(shops: Shops) -> AsListed | TaxTakenOut | None:
        connection = await the_connection(shops)
        async with await connect(shops.url) as conn:
            prices = await shop_prices_of(conn, connection.merchant_id)
        return prices[connection.id].answer

    async def body(shops: Shops) -> None:
        paths = (*PAGES, await _product_path(shops))
        for path in paths:
            assert asks not in (await fetch(shops, path)).text
        await set_taxes(shops, included=True)
        await compare_now(shops)
        for path in paths:
            assert asks in (await fetch(shops, path)).text, path
        shown = re.search(
            r'name="setting_number" value="(\d+)"', (await fetch(shops, "boxes")).text
        )
        assert shown is not None
        form = {
            "setting_number": shown[1],
            "reading": "tax_taken_out",
            "rate": "7,5",
        }
        after = await enter(shops, "prices", form)
        assert asks not in after
        assert await answer_in_force(shops) == TaxTakenOut(Fraction(75, 1000))
        assert 'value="7.5"' in (await fetch(shops, "defaults")).text
        # The shop changes it to and fro: a form shown before is refused.
        for included in (False, True):
            await set_taxes(shops, included=included)
            await compare_now(shops)
        late = await enter(shops, "prices", form | {"reading": "as_listed"})
        assert "your shop changed whether its prices include tax" in late
        assert asks in late
        assert await answer_in_force(shops) is None

    _run(database_url, body, rng)


def test_asking_for_a_price_abroad_needs_what_a_price_needs(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(shops: Shops) -> None:
        path = await _product_path(shops)
        assert "No price yet" in (await fetch(shops, path)).text
        async with await connect(shops.url) as conn:
            variant = await one_value(conn, "SELECT id FROM variant", {}, uuid.UUID)
        form = {"variant": str(variant), "country": "SG"}
        said = await enter(shops, f"{path}/ask", form)
        assert "the product still lacks what a price needs" in said
        nowhere = await send(shops, f"{path}/ask", form | {"country": "VN"})
        assert nowhere.status_code == 404
        asks = "SELECT count(*) FROM merchant_vendor_asks"
        assert await count_rows(shops.url, asks) == 0

    _run(database_url, body, rng)


# --- in the shop ---------------------------------------------------------------------


def test_a_sku_given_twice_leads_to_each_product_in_the_shop(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(shops: Shops) -> None:
        await put(shops, goods("p-2", "LIN-S"))
        await work(shops)
        page = (await fetch(shops, "products")).text
        assert "SKUs given twice" in page
        for product in ("p-1", "p-2"):
            link = f"{shops.app.base_url}/{SHOP}/admin/products/{product}"
            assert f'<a href="{link}" target="_top">' in page
            there = await shops.wired.control.get(link)
            assert there.status_code == 200
            assert "Linen shirt" in there.text

    _run(database_url, body, rng)


def test_a_product_page_shows_the_stock_its_variants_share(
    database_url: str, rng: random.Random
) -> None:
    async def body(shops: Shops) -> None:
        mugs = replace(sharing(goods("p-3", "MUG-A", "MUG-B"), 7), title="Mugs")
        await put(shops, mugs)
        await work(shops)
        async with await connect(shops.url) as conn:
            product_id = ProductId(
                await one_value(
                    conn,
                    "SELECT product_id FROM product_text WHERE title = 'Mugs'",
                    {},
                    uuid.UUID,
                )
            )
        path = f"products/{product_public_id(product_id)}"
        ours = await shops.wired.control.get(f"http://mor/staff/{path}")
        for page in (await fetch(shops, path), ours):
            assert page.status_code == 200
            assert page.text.count("7, shared by all variants") == 2
        alone = size("p-3", "2", "MUG-C")
        await put(shops, replace(mugs, sizes=(*mugs.sizes, alone)))
        await work(shops)
        ours = await shops.wired.control.get(f"http://mor/staff/{path}")
        for page in (await fetch(shops, path), ours):
            assert "7, shared with 1" in page.text
            assert "7, shared with 0" in page.text
            assert "shared by all" not in page.text
        numbers = (await fetch(shops, "quantities")).text
        assert "stock: 7, shared with 1" in numbers

    _run(database_url, body, rng)


def test_the_fakes_admin_frames_our_shell_while_the_app_is_installed(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(shops: Shops) -> None:
        admin = f"{shops.app.base_url}/{SHOP}/admin"
        page = await shops.wired.control.get(admin)
        framed = re.search(r'src="(http://mor/shops/[^"]+)"', page.text)
        assert framed is not None
        assert (await shops.wired.control.get(framed[1])).status_code == 200
        await uninstall(shops)
        assert (await shops.wired.control.get(admin)).status_code == 409

    _run(database_url, body, rng)

"""A storefront looks as its merchant's shop does (docs/design-storefront.md §6)."""

import random
from dataclasses import dataclass
from datetime import timedelta

import pytest
from messaging_kit.outcome import Done, Stale, StepResult
from postgresql_kit.connection import transaction
from postgresql_kit.rows import has_row, one_row

from mor.db.connect import connect
from mor.ids import BrandColor, CatalogRunId, MerchantId, ShopDomain
from mor.messaging.facts import CatalogPageDueV1
from mor.shops.branding import BrandWanted, complete_brand, prepare_brand
from mor.shops.comparing import next_night
from mor.shops.port import ShopBrand
from mor.shops.syncing import HeldShop
from mor.storefront.brands import NO_BRAND, brand_of
from tests.helpers import KEYS
from tests.shops.catalog import goods, open_shop
from tests.shops.support import (
    SHOP,
    Shops,
    ask_redaction,
    compare_now,
    fault,
    install,
    link,
    new_merchant,
    open_app,
    open_with,
    run_shops,
    session_token,
    set_brand,
    uninstall,
    work,
    work_after,
)
from tests.storefront.support import (
    live_shop,
    load_a_market,
    storefront,
    visitor_at,
)


LOGO = "https://cdn.shopify.com/logo.png"
OTHER = ShopDomain("silk.example")
SHIRT = goods("p-1", "LIN-S")
BLUE = BrandColor("#1d5fd1")
YELLOW = BrandColor("#ffcc00")


async def _look(shops: Shops, merchant_id: MerchantId) -> ShopBrand:
    async with await connect(shops.url) as conn:
        return await brand_of(conn, merchant_id)


def test_a_storefront_shows_the_shops_logo_and_color(
    database_url: str, rng: random.Random
) -> None:
    async def body(shops: Shops) -> None:
        await install(shops)
        await set_brand(shops, ShopBrand(LOGO, BrandColor("#1D5FD1")))
        await load_a_market(shops)
        merchant_id = await live_shop(shops, SHIRT)
        async with await connect(shops.url) as conn:
            slug = (await storefront(conn, merchant_id)).slug
        async with visitor_at(shops, slug) as visitor:
            for path in ("/", "/en/sg"):
                page = (await visitor.get(path)).text
                assert f'src="{LOGO}"' in page
                assert 'alt="Linen &amp; Co"' in page
                assert 'href="/brand/1d5fd1.css"' in page
            styled = await visitor.get("/brand/1d5fd1.css")
            assert styled.headers["content-type"].startswith("text/css")
            assert "--accent: #1d5fd1;" in styled.text
            for wrong in ("red", "1d5fd1;", "12345"):
                assert (await visitor.get(f"/brand/{wrong}.css")).status_code == 404

    run_shops(database_url, body, rng)


def test_without_a_brand_the_name_stands_as_text(
    database_url: str, rng: random.Random
) -> None:
    async def body(shops: Shops) -> None:
        await load_a_market(shops)
        merchant_id = await live_shop(shops, SHIRT)
        async with await connect(shops.url) as conn:
            slug = (await storefront(conn, merchant_id)).slug
        async with visitor_at(shops, slug) as visitor:
            page = (await visitor.get("/en/sg")).text
        assert 'class="name">Linen &amp; Co</a>' in page
        assert "/brand/" not in page

    run_shops(database_url, body, rng)


def test_a_changed_brand_is_read_the_next_night_or_when_a_person_asks(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(shops: Shops) -> None:
        merchant_id = await open_shop(shops, SHIRT)
        assert await _look(shops, merchant_id) == NO_BRAND
        await set_brand(shops, ShopBrand(LOGO, None))
        await work_after(shops, next_night(shops.clock[0]) - shops.clock[0])
        assert await _look(shops, merchant_id) == ShopBrand(LOGO, None)
        await set_brand(shops, ShopBrand(None, BLUE))
        await compare_now(shops)
        assert await _look(shops, merchant_id) == ShopBrand(None, BLUE)

    run_shops(database_url, body, rng)


def test_a_failed_read_of_the_brand_holds_up_no_product(
    database_url: str, rng: random.Random
) -> None:
    async def body(shops: Shops) -> None:
        await install(shops)
        await set_brand(shops, ShopBrand(LOGO, None))
        await fault(shops, "brand", "fail_500")
        merchant_id = await open_shop(shops, SHIRT)
        async with await connect(shops.url) as conn:
            assert await has_row(conn, "SELECT 1 FROM variant", {})
        assert await _look(shops, merchant_id) == NO_BRAND
        await work_after(shops, timedelta(minutes=10))
        assert await _look(shops, merchant_id) == ShopBrand(LOGO, None)

    run_shops(database_url, body, rng)


@pytest.mark.parametrize("redacted", [False, True])
def test_a_shop_that_left_lends_its_brand_no_more_and_it_goes_with_its_data(
    database_url: str, redacted: bool, rng: random.Random
) -> None:
    async def body(shops: Shops) -> None:
        await install(shops)
        await set_brand(shops, ShopBrand(LOGO, BLUE))
        merchant_id = await open_shop(shops, SHIRT)
        await uninstall(shops)
        if redacted:
            await ask_redaction(shops)
        await work(shops)
        assert await _look(shops, merchant_id) == NO_BRAND
        async with await connect(shops.url) as conn:
            kept = await has_row(
                conn,
                "SELECT 1 FROM shop_connection WHERE brand_logo_url IS NOT NULL"
                " OR brand_color IS NOT NULL",
                {},
            )
        assert kept != redacted

    run_shops(database_url, body, rng)


def test_of_two_shops_the_first_gives_the_whole_look(
    database_url: str, rng: random.Random
) -> None:
    async def body(shops: Shops) -> None:
        merchant_id = await new_merchant(shops)
        for shop in (SHOP, OTHER):
            await link(shops, merchant_id, shop)
            await install(shops, shop)
        await set_brand(shops, ShopBrand(None, BLUE))
        await set_brand(shops, ShopBrand(LOGO, YELLOW), OTHER)
        assert (await open_app(shops)).status_code == 200
        await work_after(shops, timedelta(minutes=1))
        token = await session_token(shops, OTHER)
        assert (await open_with(shops, token)).status_code == 200
        await work(shops)
        assert await _look(shops, merchant_id) == ShopBrand(None, BLUE)
        await uninstall(shops)
        await work(shops)
        assert await _look(shops, merchant_id) == ShopBrand(LOGO, BrandColor("#ffcc00"))

    run_shops(database_url, body, rng)


@dataclass(frozen=True)
class _RunRow:
    id: CatalogRunId


@dataclass(frozen=True)
class _Asked:
    wanted: BrandWanted
    shop: HeldShop


async def _asked(shops: Shops) -> _Asked:
    """The newest run's read of the brand, as it waits for the shop's answer."""
    async with await connect(shops.url) as conn, transaction(conn):
        run = await one_row(
            conn,
            "SELECT id FROM catalog_run ORDER BY number DESC, id LIMIT 1",
            {},
            _RunRow,
        )
        wanted = BrandWanted(CatalogPageDueV1(catalog_run_id=run.id, page=1), KEYS)
        shop = await prepare_brand(conn, wanted, shops.clock[0], shops.rng)
        assert isinstance(shop, HeldShop), shop
    return _Asked(wanted, shop)


async def _answered(shops: Shops, asked: _Asked, brand: ShopBrand) -> StepResult:
    async with await connect(shops.url) as conn, transaction(conn):
        return await complete_brand(
            conn, asked.wanted, asked.shop, brand, shops.clock[0], shops.rng
        )


def test_an_answer_after_the_shop_was_deleted_brings_nothing_back(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(shops: Shops) -> None:
        merchant_id = await open_shop(shops, SHIRT)
        asked = await _asked(shops)
        await uninstall(shops)
        await ask_redaction(shops)
        await work(shops)
        late = await _answered(shops, asked, ShopBrand(LOGO, BLUE))
        assert late == Done(Stale())
        assert await _look(shops, merchant_id) == NO_BRAND

    run_shops(database_url, body, rng)


def test_an_older_comparisons_answer_does_not_replace_a_newer_ones(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(shops: Shops) -> None:
        merchant_id = await open_shop(shops, SHIRT)
        asked = await _asked(shops)
        await set_brand(shops, ShopBrand(LOGO, BLUE))
        await compare_now(shops)
        late = await _answered(shops, asked, ShopBrand(None, YELLOW))
        assert late == Done(Stale())
        assert await _look(shops, merchant_id) == ShopBrand(LOGO, BLUE)

    run_shops(database_url, body, rng)

"""A shop's products as we hold them (docs/design-storefront.md §5): read after each
webhook, whatever it says, and compared as a whole for what no webhook told."""

import random
from dataclasses import replace
from datetime import timedelta

import pytest
from postgresql_kit.rows import maybe_value, one_value

from mor.audit import Actor, ActorKind
from mor.catalog.classifying import (
    Classified,
)
from mor.db.connect import connect
from mor.dev_vendors.shop import RETRY_AFTER
from mor.ids import ActorId, HsCode, ShopProductId, ShopVariantId
from mor.shops.comparing import next_night
from tests.flow.catalog_actions import classify, product_in, shown_now
from tests.helpers import count_rows
from tests.shops.catalog import (
    Goods,
    code_of,
    delete,
    goods,
    is_synced,
    name_of,
    open_installed,
    open_shop,
    put,
    set_stock,
    sharing,
    size,
    with_stock,
)
from tests.shops.pages import fetch
from tests.shops.support import (
    NOW,
    SHOP,
    Shops,
    fault,
    install,
    open_app,
    release_webhooks,
    run_shops,
    the_connection,
    uninstall,
    work,
    work_after,
)


SHIRT = goods("p-1", "LIN-S", "LIN-M")
SCARF = goods("p-2", "SCARF")
BAG = goods("p-3", "BAG")
STAFF = Actor(ActorKind.STAFF, ActorId("test"))
READS = "SELECT count(*) FROM outbox WHERE message_type = 'product_doubted'"


async def _classify(shops: Shops, product: Goods, hs_code: str) -> None:
    """As a person at the staff page does."""
    async with await connect(shops.url) as conn:
        product_id = await product_in(conn, SHOP, product.platform_product_id)
        assert product_id is not None
        shown = await shown_now(conn, product_id)
        assert shown is not None
        done = await classify(
            conn, product_id, HsCode(hs_code), shown, shops.clock[0], shops.rng
        )
    assert isinstance(done, Classified)


async def _run_states(shops: Shops) -> str:
    async with await connect(shops.url) as conn:
        return await one_value(
            conn,
            "SELECT string_agg(state::text, ' ' ORDER BY number, id) AS states"
            " FROM catalog_run",
            {},
            str,
        )


def test_connecting_a_shop_reads_every_page_of_its_catalog(
    database_url: str, rng: random.Random
) -> None:
    async def body(shops: Shops) -> None:
        await open_shop(shops, SHIRT, SCARF, BAG)
        assert await is_synced(shops)
        assert await _run_states(shops) == "finished"
        assert await count_rows(shops.url, "SELECT max(pages) FROM catalog_run") == 2

    run_shops(database_url, body, rng)


def test_a_change_a_deletion_and_new_stock_are_read_after_their_webhooks(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(shops: Shops) -> None:
        await open_shop(shops, SHIRT, SCARF)
        await put(shops, replace(SHIRT, title="Shirt", sizes=SHIRT.sizes[1:]))
        await delete(shops, SCARF.platform_product_id)
        await put(shops, BAG)
        await work(shops)
        assert await is_synced(shops)
        await set_stock(shops, ShopVariantId("p-3-0"), 0)
        await work(shops)
        assert await is_synced(shops)
        await put(shops, SCARF)  # brought back, under the id it had
        await work(shops)
        assert await is_synced(shops)

    run_shops(database_url, body, rng)


def test_stock_that_the_shop_counts_no_more_is_told_of_too(
    database_url: str, rng: random.Random
) -> None:
    async def body(shops: Shops) -> None:
        await open_shop(shops, SHIRT)
        uncounted = "SELECT count(*) FROM stock_pool WHERE quantity IS NULL"
        for stock, how_many in ((None, 1), (4, 0)):
            await set_stock(shops, ShopVariantId("p-1-0"), stock)
            await work(shops)
            assert await count_rows(shops.url, uncounted) == how_many
            assert await is_synced(shops)

    run_shops(database_url, body, rng)


def test_a_repeated_webhook_reads_again_and_changes_nothing(
    database_url: str, rng: random.Random
) -> None:
    async def body(shops: Shops) -> None:
        await open_shop(shops, SHIRT)
        suggested = "SELECT count(*) FROM classification_suggestion"
        assert await count_rows(shops.url, suggested) == 1
        await put(shops, SHIRT, "twice")
        await put(shops, SHIRT, "held")
        await release_webhooks(shops)
        await work(shops)
        assert await is_synced(shops)
        assert await count_rows(shops.url, suggested) == 1

    run_shops(database_url, body, rng)


def test_the_next_night_finds_what_no_webhook_told(
    database_url: str, rng: random.Random
) -> None:
    async def body(shops: Shops) -> None:
        await open_shop(shops, SHIRT, SCARF)
        await set_stock(shops, ShopVariantId("p-1-0"), 1, "held")
        await delete(shops, SCARF.platform_product_id, "held")
        await put(shops, BAG, "held")
        await work(shops)
        assert not await is_synced(shops)
        await work_after(shops, next_night(shops.clock[0]) - shops.clock[0])
        assert await is_synced(shops)
        assert await _run_states(shops) == "finished finished"
        differing = "SELECT differing FROM catalog_run WHERE number = 2"
        assert await count_rows(shops.url, differing) == 2
        assert (
            await count_rows(
                shops.url, "SELECT missing FROM catalog_run WHERE number = 2"
            )
            == 1
        )

    run_shops(database_url, body, rng)


def test_a_shop_that_connects_again_is_compared_with_what_changed_meanwhile(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(shops: Shops) -> None:
        await open_shop(shops, SHIRT, SCARF)
        await uninstall(shops)
        await work(shops)
        await put(shops, with_stock(SHIRT, 0))
        await delete(shops, SCARF.platform_product_id)
        await install(shops)
        assert (await open_app(shops)).status_code == 200
        await work(shops)
        assert await is_synced(shops)

    run_shops(database_url, body, rng)


@pytest.mark.parametrize("kind", ["fail_500", "timeout_after_work"])
def test_a_read_without_an_answer_is_made_again(
    database_url: str, kind: str, rng: random.Random
) -> None:
    async def body(shops: Shops) -> None:
        await open_shop(shops)
        await put(shops, SHIRT)
        await fault(shops, "products", kind)
        await work(shops)
        assert not await is_synced(shops)
        await work_after(shops, timedelta(minutes=1))
        assert await is_synced(shops)

    run_shops(database_url, body, rng)


def test_a_platform_that_is_asked_too_often_is_asked_again_when_it_says(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(shops: Shops) -> None:
        await install(shops)
        await put(shops, SHIRT, "held")
        await fault(shops, "products", "rate_limited")
        await open_installed(shops)
        assert await _run_states(shops) == "running"
        await work_after(shops, RETRY_AFTER - timedelta(seconds=1))
        assert await _run_states(shops) == "running"
        await fault(shops, "products", "rate_limited")
        await work_after(shops, timedelta(seconds=1))
        await work_after(shops, RETRY_AFTER)
        await fault(shops, "products", "rate_limited")
        await put(shops, with_stock(SHIRT, 0))
        await work(shops)
        assert not await is_synced(shops)
        await work_after(shops, RETRY_AFTER)
        assert await is_synced(shops)

    run_shops(database_url, body, rng)


def test_a_shop_installed_anew_refuses_the_old_token_and_is_read_with_a_new_one(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(shops: Shops) -> None:
        await open_shop(shops, SHIRT)
        await uninstall(shops, "held")
        await install(shops)
        await put(shops, with_stock(SHIRT, 0))
        await work(shops)
        await work_after(shops, timedelta(minutes=1))
        assert await is_synced(shops)

    run_shops(database_url, body, rng)


def test_news_of_the_stock_of_an_unknown_item_waits_for_its_variant(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(shops: Shops) -> None:
        await open_shop(shops)
        await put(shops, SHIRT, "held")
        await set_stock(shops, ShopVariantId("p-1-0"), 2)
        await work(shops)
        kept = "SELECT count(*) FROM shop_stock_unmatched"
        assert await count_rows(shops.url, kept) == 1
        assert await count_rows(shops.url, READS) == 0
        await release_webhooks(shops)
        await work(shops)
        # Once for its own webhook, and once for the news that was kept.
        assert await count_rows(shops.url, READS) == 2
        assert await is_synced(shops)

    run_shops(database_url, body, rng)


def test_news_of_a_pool_that_the_variants_we_hold_draw_on_only_later_waits_for_it(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(shops: Shops) -> None:
        await open_shop(shops, SHIRT)
        before = await count_rows(shops.url, READS)
        await put(shops, sharing(SHIRT, 4), "held")
        await set_stock(shops, ShopVariantId("p-1-0"), 2)
        await work(shops)
        kept = "SELECT count(*) FROM shop_stock_unmatched"
        assert await count_rows(shops.url, kept) == 1
        await release_webhooks(shops)
        await work(shops)
        assert await count_rows(shops.url, READS) == before + 2
        assert await is_synced(shops)

    run_shops(database_url, body, rng)


# --- our codes, as SKUs move ---------------------------------------------------------


def test_a_sku_that_joins_a_classified_product_gets_its_code(
    database_url: str, rng: random.Random
) -> None:
    async def body(shops: Shops) -> None:
        await open_shop(shops, SHIRT)
        await _classify(shops, SHIRT, "620449")
        larger = replace(SHIRT, sizes=(*SHIRT.sizes, size("p-1", "2", "LIN-L")))
        await put(shops, larger)
        await work(shops)
        assert await code_of(shops, "LIN-L") == "620449"

    run_shops(database_url, body, rng)


def test_a_sku_given_twice_gets_the_code_of_the_product_that_keeps_it(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(shops: Shops) -> None:
        dress = replace(goods("p-2", "LIN-S"), title="Linen dress")
        await open_shop(shops, SHIRT, dress)
        await _classify(shops, SHIRT, "620520")
        await _classify(shops, dress, "620449")
        assert await code_of(shops, "LIN-S") is None
        await delete(shops, SHIRT.platform_product_id)
        await work(shops)
        assert await code_of(shops, "LIN-S") == "620449"

    run_shops(database_url, body, rng)


def test_a_sku_that_moves_to_a_product_without_a_code_has_none_any_more(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(shops: Shops) -> None:
        await open_shop(shops, SHIRT)
        await _classify(shops, SHIRT, "620520")
        await put(shops, replace(SHIRT, sizes=SHIRT.sizes[1:]))
        await work(shops)
        assert await code_of(shops, "LIN-S") == "620520"  # nobody carries it now
        await put(shops, replace(goods("p-2", "LIN-S"), title="Linen dress"))
        await work(shops)
        assert await code_of(shops, "LIN-S") is None
        assert await code_of(shops, "LIN-M") == "620520"
        await delete(shops, ShopProductId("p-2"))
        await put(shops, SHIRT)
        await work(shops)
        assert await code_of(shops, "LIN-S") == "620520"

    run_shops(database_url, body, rng)


# --- the staff page ------------------------------------------------------------------


def test_a_person_sees_skus_given_twice_and_asks_for_a_comparison(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(shops: Shops) -> None:
        dress = replace(goods("p-2", "LIN-S"), title="Linen dress")
        await open_shop(shops, SHIRT, dress)
        page = await shops.wired.control.get("http://mor/staff/products")
        assert "SKUs given twice" in page.text
        assert "not as we held them" in page.text
        await delete(shops, dress.platform_product_id, "held")
        connection = await the_connection(shops)
        for said in ("comparing", "under way"):
            asked = await shops.wired.control.post(
                "http://mor/staff/products/compare",
                data={"connection": str(connection.id)},
                headers={"origin": "http://mor"},
            )
            assert asked.status_code == 303
            assert said in asked.headers["location"].replace("+", " ")
        await work(shops)
        assert await is_synced(shops)
        page = await shops.wired.control.get("http://mor/staff/products")
        assert "SKUs given twice" not in page.text
        async with await connect(shops.url) as conn:
            gone = await maybe_value(
                conn,
                "SELECT replace(id::text, '-', '') AS id FROM product"
                " WHERE state = 'removed'",
                {},
                str,
            )
        page = await shops.wired.control.get(f"http://mor/staff/products/prd_{gone}")
        assert page.status_code == 404

    run_shops(database_url, body, rng)


def test_a_person_sees_that_two_variants_of_a_product_are_the_same_choice(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(shops: Shops) -> None:
        first, second, third = goods("p-1", "LIN-S", "LIN-M", "LIN-L").sizes
        alike = replace(second, called=name_of(first))
        await open_shop(shops, replace(SHIRT, sizes=(first, alike, third)))
        assert await is_synced(shops)  # both are kept
        page = await shops.wired.control.get("http://mor/staff/products")
        assert "options no other variant of it has" in page.text
        merchants = await fetch(shops, "products")
        assert "options no other variant of it has, in your shop" in merchants.text
        await put(shops, replace(SHIRT, sizes=(first, second, third)))
        await work(shops)
        page = await shops.wired.control.get("http://mor/staff/products")
        assert "options no other variant of it has" not in page.text

    run_shops(database_url, body, rng)


def test_a_comparison_is_not_made_of_a_shop_that_is_not_connected(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(shops: Shops) -> None:
        await open_shop(shops, SHIRT)
        await uninstall(shops)
        await work(shops)
        connection = await the_connection(shops)
        asked = await shops.wired.control.post(
            "http://mor/staff/products/compare",
            data={"connection": str(connection.id)},
            headers={"origin": "http://mor"},
        )
        assert "not+compared" in asked.headers["location"]
        assert await _run_states(shops) == "finished"

    run_shops(database_url, body, rng)


def test_the_next_night_is_one_in_the_morning_in_hanoi() -> None:
    evening = NOW.replace(hour=18)
    assert next_night(NOW) == evening
    assert next_night(evening) == evening + timedelta(days=1)

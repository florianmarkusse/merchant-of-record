"""One good that a shop lists several times (docs/design-storefront.md §4, §5, §7): each
listing is a product of ours, all draw on the good's one stock pool, and its SKU has a
code once each of them was classified with the same."""

import asyncio
import random
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace

import pytest
from postgresql_kit.connection import transaction
from postgresql_kit.rows import one_value

from mor.catalog.classifying import Classified
from mor.db.connect import connect
from mor.ids import HsCode, MerchantSku, ShopItemId
from mor.shops.port import ProductResult
from mor.shops.syncing import (
    ReadCall,
    Reading,
    ask_product,
    complete_read,
    name_product,
    prepare_read,
    products_with_item,
)
from tests.flow.catalog_actions import classify, product_in, shown_now
from tests.helpers import ENV, KEYS
from tests.shops.catalog import (
    Goods,
    code_of,
    delete,
    is_synced,
    one_listing,
    put,
    set_stock,
    with_stock,
)
from tests.shops.support import (
    SHOP,
    Shops,
    compare_now,
    install,
    open_app,
    the_connection,
    with_shops,
    work,
)


ALONE = one_listing("p-1", "TEE")
IN_A_SET = one_listing("p-2", "TEE")
CODE, OTHER = "620449", "610910"


def _run(
    database_url: str, body: Callable[[Shops], Awaitable[None]], rng: random.Random
) -> None:
    async def connected(shops: Shops) -> None:
        await install(shops)
        await body(shops)

    asyncio.run(with_shops(database_url, "signed", connected, rng))


async def _connect(shops: Shops, *products: Goods) -> None:
    for product in products:
        await put(shops, product)
    assert (await open_app(shops)).status_code == 200
    await work(shops)


async def _classify(shops: Shops, product: Goods, code: str) -> Classified:
    async with await connect(shops.url) as conn:
        product_id = await product_in(conn, SHOP, product.platform_product_id)
        assert product_id is not None
        shown = await shown_now(conn, product_id)
        assert shown is not None
        done = await classify(
            conn, product_id, HsCode(code), shown, shops.clock[0], shops.rng
        )
    assert isinstance(done, Classified)
    return done


async def _count(shops: Shops) -> int:
    """How many of the good we hold: one pool, whoever lists it."""
    async with await connect(shops.url) as conn:
        return await one_value(
            conn,
            "SELECT quantity FROM stock_pool WHERE platform_item_id = 'pool-TEE'",
            {},
            int,
        )


# --- its code ------------------------------------------------------------------------


def test_a_good_has_a_code_once_each_listing_was_classified_with_it(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(shops: Shops) -> None:
        tee = MerchantSku("TEE")
        await _connect(shops, ALONE, IN_A_SET)
        assert await is_synced(shops)
        first = await _classify(shops, ALONE, CODE)
        assert (first.skus, first.waiting) == ((), (tee,))
        assert await code_of(shops, "TEE") is None
        await _classify(shops, IN_A_SET, OTHER)
        assert await code_of(shops, "TEE") is None
        same = await _classify(shops, IN_A_SET, CODE)
        assert (same.skus, same.waiting) == ((tee,), ())
        assert await code_of(shops, "TEE") == CODE
        await _classify(shops, ALONE, OTHER)
        assert await code_of(shops, "TEE") is None

    _run(database_url, body, rng)


def test_a_new_listing_takes_a_goods_code_until_it_is_classified_too(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(shops: Shops) -> None:
        await _connect(shops, ALONE)
        await _classify(shops, ALONE, CODE)
        assert await code_of(shops, "TEE") == CODE
        await put(shops, IN_A_SET)
        await work(shops)
        assert await code_of(shops, "TEE") is None
        await delete(shops, IN_A_SET.platform_product_id)
        await work(shops)
        assert await code_of(shops, "TEE") == CODE

    _run(database_url, body, rng)


def test_a_sku_that_its_shop_counts_apart_from_now_is_given_twice(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(shops: Shops) -> None:
        await _connect(shops, ALONE, IN_A_SET)
        await _classify(shops, ALONE, CODE)
        await _classify(shops, IN_A_SET, CODE)
        staff = "http://mor/staff/products"
        assert "SKUs given twice" not in (await shops.wired.control.get(staff)).text
        apart = replace(IN_A_SET, sizes=(replace(IN_A_SET.sizes[0], pool=None),))
        await put(shops, apart)
        await work(shops)
        assert "SKUs given twice" in (await shops.wired.control.get(staff)).text
        await _classify(shops, IN_A_SET, OTHER)
        await put(shops, IN_A_SET)
        await work(shops)
        page = (await shops.wired.control.get(staff)).text
        assert "SKUs given twice" not in page
        assert "One good, not one HS code" in page  # why neither is sold
        assert await code_of(shops, "TEE") is None

    _run(database_url, body, rng)


# --- its stock -----------------------------------------------------------------------


def test_news_of_a_goods_stock_reads_each_of_its_listings(
    database_url: str, rng: random.Random
) -> None:
    async def body(shops: Shops) -> None:
        await _connect(shops, ALONE, IN_A_SET)
        # Both, as an older read of either may be under way and be written last.
        connection = await the_connection(shops)
        async with await connect(shops.url) as conn:
            found = await products_with_item(
                conn, connection.id, ShopItemId("pool-TEE")
            )
        assert len(found) == 2
        await set_stock(shops, IN_A_SET.sizes[0].platform_variant_id, 2)
        await work(shops)
        assert await _count(shops) == 2
        assert await is_synced(shops)
        await put(shops, with_stock(ALONE, 1))  # its merchant saves the other listing
        await work(shops)
        assert await _count(shops) == 1
        assert await is_synced(shops)

    _run(database_url, body, rng)


@pytest.mark.parametrize("told", [True, False])
def test_a_count_that_a_listing_left_behind_is_mended(
    database_url: str, told: bool, rng: random.Random
) -> None:
    """What was read last of the other listing has the count that there is again by
    now, and so says nothing of the pool. `told`: by a webhook, else by a comparison."""

    async def body(shops: Shops) -> None:
        await _connect(shops, ALONE, IN_A_SET)
        await put(shops, with_stock(ALONE, 9), "held")
        await _write(shops, await _ask(shops, ALONE))
        assert await _count(shops) == 9
        apart = replace(ALONE, sizes=(replace(ALONE.sizes[0], pool=None),))
        await put(shops, apart, "held")
        variant = IN_A_SET.sizes[0].platform_variant_id
        await set_stock(shops, variant, 5, "once" if told else "held")
        if told:
            await work(shops)
        else:
            await compare_now(shops)
        assert await _count(shops) == 5
        assert await is_synced(shops)

    _run(database_url, body, rng)


def test_an_old_answer_of_a_new_listing_does_not_count_its_good_anew(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(shops: Shops) -> None:
        await _connect(shops, ALONE)
        await put(shops, IN_A_SET, "held")
        answered = await _ask(shops, IN_A_SET)
        # Sold meanwhile: only the listing that we know is read for it.
        await set_stock(shops, ALONE.sizes[0].platform_variant_id, 2)
        await work(shops)
        await _write(shops, answered)
        assert await _count(shops) == 2
        await work(shops)
        assert await _count(shops) == 2
        assert await is_synced(shops)

    _run(database_url, body, rng)


@dataclass(frozen=True)
class _Answered:
    """The shop's answer to a read, which our code has not written yet."""

    reading: Reading
    call: ReadCall
    result: ProductResult


async def _ask(shops: Shops, product: Goods) -> _Answered:
    connection = await the_connection(shops)
    now, rng = shops.clock[0], shops.rng
    async with await connect(shops.url) as conn, transaction(conn):
        product_id = await name_product(
            conn, connection.id, product.platform_product_id, now, rng
        )
        reading = Reading(product_id, KEYS)
        call = await prepare_read(conn, reading, now, rng)
    assert isinstance(call, ReadCall)
    return _Answered(reading, call, await ask_product(shops.wired.http, ENV, call))


async def _write(shops: Shops, answered: _Answered) -> None:
    async with await connect(shops.url) as conn, transaction(conn):
        await complete_read(
            conn,
            answered.reading,
            answered.call,
            answered.result,
            shops.clock[0],
            shops.rng,
        )

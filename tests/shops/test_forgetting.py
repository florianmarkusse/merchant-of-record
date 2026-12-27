"""Deleting what we hold of a shop that asks for it (docs/design-storefront.md §9)."""

import asyncio
import random
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import timedelta
from typing import LiteralString

import psycopg
import pytest
from fuzz_check import scheduler
from messaging_kit.outcome import Applied, Done, NoCall, Stale
from postgresql_kit.connection import transaction
from postgresql_kit.rows import has_row, one_value

from mor.audit import Actor, ActorKind
from mor.catalog.boxes import Box, set_boxes
from mor.catalog.categories import ChosenSince, choose_category
from mor.catalog.classifying import (
    ChangedSince,
    Classified,
    classify_product,
    product_codes_in_force,
    shown_as,
)
from mor.catalog.defaults import (
    MakerDetails,
    add_maker,
    set_shop_defaults,
    set_type_weight,
)
from mor.catalog.entering import ShopLeft, lock_entry, lock_entry_by_hand
from mor.catalog.shop_prices import Answered, AsListed, answer_prices
from mor.catalog.store import products_of
from mor.catalog.suggestions import suggestions_in_force
from mor.db.connect import Connection, connect
from mor.db.locks import advisory_lock
from mor.dev_vendors.shop import FLAVOURS, Flavour
from mor.ids import (
    ActorId,
    CountryCode,
    HsCode,
    MakerId,
    MerchantId,
    MerchantSku,
    ProductId,
    ShopDomain,
)
from mor.merchants.classifications import classify
from mor.messaging.facts import ShopAccessDueV1
from mor.messaging.worker import drain_once
from mor.shops.port import ShopProduct
from mor.shops.records import ConnectionState
from mor.shops.renewing import (
    Renewal,
    RenewCall,
    ask_renew,
    complete_renew,
    prepare_renew,
)
from mor.shops.store import connection_lock
from mor.shops.syncing import (
    ReadCall,
    Reading,
    ask_product,
    complete_read,
    prepare_read,
)
from tests.flow.forgetting_checks import check_forgotten
from tests.helpers import ENV, KEYS, count_rows, empty_tables
from tests.races import (
    new_race,
    run_race,
    second_stops_at,
    turns_from,
    waited_at_a_lock,
    work_until_idle,
)
from tests.shops.catalog import code_of, goods, is_synced, put, set_stock
from tests.shops.support import (
    SHOP,
    Shops,
    ask_redaction,
    install,
    link,
    new_merchant,
    open_with,
    release_webhooks,
    sellers,
    session_token,
    set_taxes,
    tell_of_a_customer,
    the_connection,
    uninstall,
    with_shops,
    work,
)


SHIRT = goods("p-1", "LIN-S", "LIN-M")
SCARF = goods("p-2", "SCARF")
OTHER_SHOP = ShopDomain("silk.example")
STAFF = Actor(ActorKind.STAFF, ActorId("test"))
CODE = HsCode("620449")
PRODUCTS = "SELECT count(*) FROM product"
INBOX = "SELECT count(*) FROM shop_inbox"
CODES_OF_M = "SELECT count(*) FROM sku_classification WHERE merchant_sku = 'LIN-M'"
OF_THE_SHOP = (
    PRODUCTS,
    "SELECT count(*) FROM product_text",
    "SELECT count(*) FROM variant",
    "SELECT count(*) FROM shop_product",
    "SELECT count(*) FROM classification_suggestion",
    "SELECT count(*) FROM product_classification",
    "SELECT count(*) FROM product_classification_suggestion",
    "SELECT count(*) FROM sku_classification",
)
REFUSED: tuple[LiteralString, ...] = (
    "DELETE FROM classification_suggestion",
    "DELETE FROM product_classification_suggestion",
    "DELETE FROM product_classification",
    "DELETE FROM sku_classification",
    "UPDATE sku_classification SET product_classification_id = NULL",
    "DELETE FROM merchant_box",
    "DELETE FROM merchant_box_set",
    "DELETE FROM maker",
    "UPDATE shop_inbox SET body = NULL",
    "DELETE FROM shop_inbox",
    "DELETE FROM shop_price_answer",
    "UPDATE shop_price_answer SET reading = 'as_listed'",
)
BODIES = "SELECT count(*) FROM shop_inbox WHERE body IS NOT NULL"


def _run(
    database_url: str,
    body: Callable[[Shops], Awaitable[None]],
    flavour: Flavour = "signed",
) -> None:
    async def installed(shops: Shops) -> None:
        await install(shops)
        await body(shops)

    asyncio.run(with_shops(database_url, flavour, installed))


async def _open(shops: Shops, shop: ShopDomain = SHOP) -> None:
    answer = await open_with(shops, await session_token(shops, shop))
    assert answer.status_code == 200, answer.text
    await work(shops)


async def _enter(shops: Shops, merchant_id: MerchantId) -> MakerId:
    """What a merchant enters in our app."""
    now, rng = shops.clock[0], shops.rng
    async with await connect(shops.url) as conn, transaction(conn):
        entry = await lock_entry_by_hand(conn, merchant_id)
        maker_id = await add_maker(
            conn,
            entry,
            MakerDetails(
                name="Weaver Co.",
                line1="1 Loom Street",
                line2=None,
                city="Hue",
                region=None,
                postcode=None,
                country=CountryCode("VN"),
            ),
            STAFF,
            now,
            rng,
        )
        await set_shop_defaults(conn, entry, CountryCode("VN"), maker_id, STAFF, now)
        await set_type_weight(conn, entry, "Shirts", 200, STAFF, now)
        box = Box(
            name="Small",
            length_mm=200,
            width_mm=150,
            height_mm=50,
            weight_g=40,
            max_goods_g=900,
        )
        await set_boxes(conn, entry, (box,), STAFF, now, rng)
    return maker_id


ENTERED = (
    "SELECT count(*) FROM maker",
    "SELECT count(*) FROM catalog_defaults",
    "SELECT count(*) FROM product_type_weight",
    "SELECT count(*) FROM merchant_box_set",
    "SELECT count(*) FROM merchant_box",
)


async def _entered(shops: Shops) -> list[int]:
    return [await count_rows(shops.url, counted) for counted in ENTERED]


async def _shown(conn: Connection, merchant_id: MerchantId, id_: ProductId) -> str:
    for product in await products_of(conn, merchant_id):
        if product.id == id_:
            suggested = await suggestions_in_force(conn, merchant_id)
            codes = await product_codes_in_force(conn, merchant_id)
            return shown_as(product, suggested.get(id_, []), codes.get(id_))
    raise AssertionError(id_)


async def _classify_all(
    shops: Shops, merchant_id: MerchantId, code: HsCode = CODE
) -> list[ProductId]:
    found: list[ProductId] = []
    async with await connect(shops.url) as conn:
        for product in await products_of(conn, merchant_id):
            async with transaction(conn):
                shown = await _shown(conn, merchant_id, product.id)
                now, rng = shops.clock[0], shops.rng
                outcome = await classify_product(
                    conn, merchant_id, product.id, code, shown, STAFF, now, rng
                )
            assert isinstance(outcome, Classified)
            found.append(product.id)
    return found


async def _sell(
    shops: Shops, merchant_id: MerchantId, sku: str, maker_id: MakerId
) -> None:
    """A checkout line of a storefront, as step 6 of the plan will write it."""
    async with await connect(shops.url) as conn, transaction(conn):
        named = {
            "session": uuid.UUID(int=1),
            "merchant": merchant_id,
            "sku": sku,
            "maker": maker_id,
            "now": shops.clock[0],
            "later": shops.clock[0] + timedelta(hours=1),
        }
        await conn.execute(
            """
            INSERT INTO checkout_session
              (id, merchant_id, state, return_url, cancel_url, weight_g, length_mm,
               width_mm, height_mm, created_at, expires_at, actor_kind, actor_id,
               after_payment)
            VALUES (%(session)s, %(merchant)s, 'open', 'https://a.example',
               'https://a.example', 200, 1, 1, 1, %(now)s, %(later)s, 'staff', 'test',
               'our_page')
            """,
            named,
        )
        await conn.execute(
            """
            INSERT INTO checkout_session_line
              (session_id, line_no, name, quantity, unit_price_minor, currency,
               category, merchant_sku, customs_description, origin_country, weight_g,
               classification_id, hs_code, maker_id)
            SELECT %(session)s, 0, 'Shirt', 1, 100, 'VND', 'apparel', k.merchant_sku,
                   'Shirt', 'VN', 200, k.id, k.hs_code, %(maker)s
            FROM sku_classification k
            WHERE k.merchant_id = %(merchant)s AND k.merchant_sku = %(sku)s
            """,
            named,
        )


@pytest.mark.parametrize("flavour", FLAVOURS)
def test_an_uninstalled_shop_that_asks_is_deleted_whole_and_reads_anew_if_it_returns(
    database_url: str, flavour: Flavour
) -> None:
    async def body(shops: Shops) -> None:
        await put(shops, SHIRT)
        await put(shops, SCARF)
        await _open(shops)
        merchant_id = (await the_connection(shops)).merchant_id
        await _enter(shops, merchant_id)
        await _classify_all(shops, merchant_id)
        await uninstall(shops)
        await work(shops)
        assert await count_rows(shops.url, PRODUCTS) == 2, "nobody asked yet"
        await ask_redaction(shops)
        await work(shops)
        for counted in OF_THE_SHOP:
            assert await count_rows(shops.url, counted) == 0, counted
        assert await _entered(shops) == [0] * len(ENTERED)
        async with await connect(shops.url) as conn:
            assert await count_rows(shops.url, BODIES) == 0
            await check_forgotten(conn)

        await install(shops)
        await _open(shops)
        assert (await the_connection(shops)).merchant_id == merchant_id
        assert len(await sellers(shops)) == 1
        assert await is_synced(shops)

    _run(database_url, body, flavour)


@pytest.mark.parametrize("flavour", FLAVOURS)
def test_a_shop_we_think_connected_is_asked_before_it_is_deleted(
    database_url: str, flavour: Flavour
) -> None:
    async def body(shops: Shops) -> None:
        await put(shops, SHIRT)
        await _open(shops)
        await uninstall(shops, "held")
        await ask_redaction(shops)
        await work(shops)
        async with await connect(shops.url) as conn:
            assert await count_rows(shops.url, PRODUCTS) == 0
            await check_forgotten(conn)

    _run(database_url, body, flavour)


def test_a_late_ask_deletes_nothing_of_a_shop_that_came_back_nor_at_its_next_uninstall(
    database_url: str,
) -> None:
    async def body(shops: Shops) -> None:
        await put(shops, SHIRT)
        await _open(shops)
        await uninstall(shops)
        await ask_redaction(shops, "held")
        await work(shops)
        await install(shops)
        await _open(shops)
        await release_webhooks(shops)
        await work(shops)
        assert await is_synced(shops)
        await uninstall(shops)
        await work(shops)
        assert await count_rows(shops.url, PRODUCTS) == 1
        async with await connect(shops.url) as conn:
            ended = await one_value(
                conn, "SELECT ended::text FROM shop_redaction", {}, str
            )
        assert ended == "still_installed"

    _run(database_url, body)


def test_a_shop_that_never_opened_our_app_leaves_no_body_of_its_webhooks(
    database_url: str,
) -> None:
    async def body(shops: Shops) -> None:
        await put(shops, SHIRT)
        await put(shops, SCARF, "held")
        await uninstall(shops)
        await work(shops)
        await ask_redaction(shops)
        await work(shops)
        assert await count_rows(shops.url, INBOX) == 3
        assert await count_rows(shops.url, BODIES) == 0
        assert await count_rows(shops.url, "SELECT count(*) FROM shop_connection") == 0
        await release_webhooks(shops)
        await work(shops)
        assert await count_rows(shops.url, INBOX) == 4
        assert await count_rows(shops.url, BODIES) == 0

    _run(database_url, body)


def test_a_webhook_that_comes_after_the_deletion_brings_nothing_back(
    database_url: str,
) -> None:
    async def body(shops: Shops) -> None:
        await put(shops, SHIRT)
        await _open(shops)
        await put(shops, SCARF, "held")
        await set_stock(shops, SHIRT.sizes[0].platform_variant_id, 1, "held")
        await uninstall(shops)
        await ask_redaction(shops)
        await work(shops)
        await release_webhooks(shops)
        await work(shops)
        async with await connect(shops.url) as conn:
            assert await count_rows(shops.url, BODIES) == 0
            await check_forgotten(conn)

    _run(database_url, body)


def test_a_read_under_way_does_not_write_a_product_of_a_deleted_shop_back(
    database_url: str,
) -> None:
    async def body(shops: Shops) -> None:
        await put(shops, SHIRT)
        await _open(shops)
        async with await connect(shops.url) as conn:
            product_id = await one_value(
                conn, "SELECT id FROM shop_product", {}, uuid.UUID
            )
            reading = Reading(ProductId(product_id), KEYS)
            now, rng = shops.clock[0], shops.rng
            await put(shops, replace(SHIRT, title="Shirt"), "held")
            async with transaction(conn):
                call = await prepare_read(conn, reading, now, rng)
            assert isinstance(call, ReadCall)
            answer = await ask_product(shops.wired.http, ENV, call)
            assert isinstance(answer, ShopProduct)
            await uninstall(shops)
            await ask_redaction(shops)
            await work(shops)
            async with transaction(conn):
                done = await complete_read(conn, reading, call, answer, now, rng)
            assert done == Done(Stale())
            async with transaction(conn):
                assert await prepare_read(conn, reading, now, rng) == NoCall(Stale())
            await check_forgotten(conn)
        assert await count_rows(shops.url, PRODUCTS) == 0

    _run(database_url, body)


@pytest.mark.parametrize("flavour", FLAVOURS)
@pytest.mark.parametrize("installed", [False, True])
def test_a_token_asked_for_before_the_shop_asked_settles_nothing_but_is_kept(
    database_url: str, flavour: Flavour, installed: bool
) -> None:
    """A platform may take a refresh token once: one thrown away here would have the
    next request refused, and a shop that has our app deleted."""

    async def body(shops: Shops) -> None:
        await put(shops, SHIRT)
        await _open(shops)
        if installed:  # what comes late is of the time before
            await uninstall(shops)
            await ask_redaction(shops, "held")
            await work(shops)
            await install(shops)
            await _open(shops)
        before = await the_connection(shops)
        renewal = Renewal(ShopAccessDueV1(before.id, before.access_number), KEYS)
        now, rng = shops.clock[0], shops.rng
        async with (
            await connect(shops.url) as conn,
            advisory_lock(conn, connection_lock(before.id)),
        ):
            async with transaction(conn):
                call = await prepare_renew(conn, renewal, now, rng)
            assert isinstance(call, RenewCall)
            granted = await ask_renew(shops.wired.http, ENV, call)
            if not installed:
                await uninstall(shops, "held")
                await ask_redaction(shops, "held")
            await release_webhooks(shops)
            async with await connect(shops.url) as worker:
                # Its rounds never end: what waits for the lock stays due.
                await drain_once(worker, shops.wired.http, ENV, KEYS, now, rng)
            async with transaction(conn):
                done = await complete_renew(conn, renewal, call, granted, now, rng)
            assert done == Done(Applied())
            assert await has_row(
                conn, "SELECT 1 FROM shop_redaction WHERE ended IS NULL", {}
            )
        await work(shops)
        assert await count_rows(shops.url, PRODUCTS) == (1 if installed else 0)
        async with await connect(shops.url) as conn:
            ended = await one_value(
                conn, "SELECT ended::text FROM shop_redaction", {}, str
            )
        assert ended == ("still_installed" if installed else "deleted")

    _run(database_url, body, flavour)


async def _read_beside_the_deletion(shops: Shops, rng: random.Random) -> bool:
    """True if one waited for the other."""
    await install(shops)
    await put(shops, SHIRT)
    await _open(shops)
    now = shops.clock[0]
    async with await connect(shops.url) as conn:
        named = await one_value(conn, "SELECT id FROM shop_product", {}, uuid.UUID)
        reading = Reading(ProductId(named), KEYS)
        await put(shops, replace(SHIRT, title="Shirt"), "held")
        async with transaction(conn):
            call = await prepare_read(conn, reading, now, rng)
        assert isinstance(call, ReadCall)
        answer = await ask_product(shops.wired.http, ENV, call)
        await uninstall(shops)
        await work(shops)
        await ask_redaction(shops)
        await drain_once(conn, shops.wired.http, ENV, KEYS, now, rng)  # it is read
    race = new_race(turns_from(rng))

    async def read() -> None:
        async with (
            await connect(shops.url, open_connection=race.open_connection) as conn,
            transaction(conn),
        ):
            await complete_read(conn, reading, call, answer, now, rng)

    async def deletion() -> None:
        async with await connect(
            shops.url, open_connection=race.open_connection
        ) as conn:
            await work_until_idle(conn, shops.wired.http, now, rng, [])

    await run_race(shops.url, race, [read(), deletion()])
    await work(shops)
    assert await count_rows(shops.url, PRODUCTS) == 0
    async with await connect(shops.url) as conn:
        await check_forgotten(conn)
    return waited_at_a_lock(race)


def test_a_read_that_ends_as_its_shop_is_deleted_comes_before_it_or_not_at_all(
    database_url: str, rng: random.Random
) -> None:
    waited = 0
    for _ in range(25):
        asyncio.run(empty_tables(database_url))

        async def body(shops: Shops) -> None:
            nonlocal waited
            waited += await _read_beside_the_deletion(shops, rng)

        asyncio.run(with_shops(database_url, "signed", body))
    assert waited > 0, "they never met"


async def _enter_beside_the_deletion(
    shops: Shops, rng: random.Random, pick: scheduler.Pick, later: int
) -> bool:
    """The entry comes `later` statements late. True if one waited for the other."""
    await install(shops)
    await set_taxes(shops, included=True)
    await _open(shops)
    connection = await the_connection(shops)
    now = shops.clock[0]
    await uninstall(shops)
    await ask_redaction(shops)
    async with await connect(shops.url) as conn:
        await drain_once(conn, shops.wired.http, ENV, KEYS, now, rng)  # both are read
    race = new_race(pick)

    async def enters() -> None:
        async with (
            await connect(shops.url, open_connection=race.open_connection) as conn,
            transaction(conn),
        ):
            for _ in range(later):
                await conn.execute("SELECT 1")
            entry = await lock_entry(conn, connection.id)
            if isinstance(entry, ShopLeft):
                return
            await set_type_weight(conn, entry, "Shirts", 200, STAFF, now)
            answered = await answer_prices(
                conn, entry, connection.id, 1, AsListed(), STAFF, now
            )
            assert answered == Answered()

    async def deletion() -> None:
        async with await connect(
            shops.url, open_connection=race.open_connection
        ) as conn:
            await work_until_idle(conn, shops.wired.http, now, rng, [])

    await run_race(shops.url, race, [deletion(), enters()])
    await work(shops)
    async with await connect(shops.url) as conn:
        assert (await the_connection(shops)).state == ConnectionState.UNINSTALLED
        await check_forgotten(conn)
    return waited_at_a_lock(race)


def test_what_is_entered_as_its_shop_is_deleted_goes_with_it_or_is_refused(
    database_url: str, rng: random.Random
) -> None:
    waited = 0
    for _ in range(25):
        asyncio.run(empty_tables(database_url))

        async def body(shops: Shops) -> None:
            nonlocal waited
            # Late, so that it also comes as the token is asked for, and after.
            waited += await _enter_beside_the_deletion(
                shops, rng, turns_from(rng), rng.randrange(40)
            )

        asyncio.run(with_shops(database_url, "signed", body))
    assert waited > 0, "they never met"


def test_an_entry_that_stops_anywhere_holds_its_shop_until_it_ends(
    database_url: str, rng: random.Random
) -> None:
    """The entry goes first and stops after each number of turns, until the uninstall
    and the deletion are done or wait for it."""
    waited: list[int] = []
    for stop in range(16):
        asyncio.run(empty_tables(database_url))

        async def body(shops: Shops, stop: int = stop) -> None:
            if await _enter_beside_the_deletion(shops, rng, second_stops_at(stop), 0):
                waited.append(stop)

        asyncio.run(with_shops(database_url, "signed", body))
    assert waited != [], "they never met"


def test_the_maker_and_the_code_of_what_was_sold_stay_and_the_code_holds_no_longer(
    database_url: str,
) -> None:
    async def body(shops: Shops) -> None:
        await put(shops, SHIRT)
        await _open(shops)
        merchant_id = (await the_connection(shops)).merchant_id
        sold = await _enter(shops, merchant_id)
        await _enter(shops, merchant_id)  # another maker, whose goods nobody bought
        await _classify_all(shops, merchant_id)
        await _sell(shops, merchant_id, "LIN-S", sold)
        await uninstall(shops)
        await ask_redaction(shops)
        await work(shops)
        assert await _entered(shops) == [1, 0, 0, 0, 0]
        async with await connect(shops.url) as conn:
            maker = await one_value(conn, "SELECT id FROM maker", {}, uuid.UUID)
            assert maker == sold
            named = await one_value(
                conn,
                """
                SELECT k.hs_code FROM checkout_session_line l
                JOIN sku_classification k ON k.id = l.classification_id
                WHERE k.product_classification_id IS NULL
                ORDER BY l.session_id, l.line_no, k.id
                """,
                {},
                str,
            )
            assert named == CODE
        assert await code_of(shops, "LIN-S") is None
        assert await count_rows(shops.url, CODES_OF_M) == 0

    _run(database_url, body)


def test_what_another_shop_of_the_merchant_uses_stays_until_that_goes_too(
    database_url: str,
) -> None:
    """The two carry one SKU, which gets the code of the product that is left."""

    async def body(shops: Shops) -> None:
        merchant_id = await new_merchant(shops)
        for shop in (SHOP, OTHER_SHOP):
            await link(shops, merchant_id, shop)
        await install(shops, OTHER_SHOP)
        await put(shops, SHIRT)
        await _open(shops)
        await _enter(shops, merchant_id)
        await _classify_all(shops, merchant_id)
        await put(shops, goods("q-1", "LIN-S"), "once", OTHER_SHOP)
        await _open(shops, OTHER_SHOP)
        await uninstall(shops)
        await ask_redaction(shops)
        await work(shops)
        assert await _entered(shops) == [1, 1, 1, 1, 1]
        assert await is_synced(shops, OTHER_SHOP)
        assert await code_of(shops, "LIN-S") is None, "set for the shop that went"
        other = HsCode("610910")
        await _classify_all(shops, merchant_id, other)
        assert await code_of(shops, "LIN-S") == other
        await uninstall(shops, "once", OTHER_SHOP)
        await ask_redaction(shops, "once", OTHER_SHOP)
        await work(shops)
        assert await _entered(shops) == [0, 0, 0, 0, 0]
        async with await connect(shops.url) as conn:
            await check_forgotten(conn)

    _run(database_url, body)


def test_a_code_set_for_a_sku_by_itself_stays_but_an_older_one_does_not_hold_again(
    database_url: str,
) -> None:
    async def body(shops: Shops) -> None:
        await put(shops, SHIRT)
        await _open(shops)
        merchant_id = (await the_connection(shops)).merchant_id
        own = HsCode("420222")
        async with await connect(shops.url) as conn, transaction(conn):
            for sku in (MerchantSku("LIN-S"), MerchantSku("API-ONLY")):
                now, rng = shops.clock[0], shops.rng
                await classify(conn, merchant_id, sku, own, STAFF, now, rng)
        await _classify_all(shops, merchant_id)
        await uninstall(shops)
        await ask_redaction(shops)
        await work(shops)
        assert await code_of(shops, "API-ONLY") == own
        assert await code_of(shops, "LIN-S") is None

    _run(database_url, body)


def test_a_person_who_decides_on_a_product_deleted_since_is_told_to_look_again(
    database_url: str,
) -> None:
    async def body(shops: Shops) -> None:
        await put(shops, SHIRT)
        await _open(shops)
        merchant_id = (await the_connection(shops)).merchant_id
        (product_id,) = await _classify_all(shops, merchant_id)
        await uninstall(shops)
        await ask_redaction(shops)
        await work(shops)
        now, rng = shops.clock[0], shops.rng
        async with await connect(shops.url) as conn, transaction(conn):
            classified = await classify_product(
                conn, merchant_id, product_id, CODE, "", STAFF, now, rng
            )
            assert classified == ChangedSince()
            chosen = await choose_category(conn, product_id, None, 0, STAFF, now)
            assert chosen == ChosenSince()

    _run(database_url, body)


@pytest.mark.parametrize("asked", [False, True])
def test_the_database_lets_nothing_go_of_a_shop_that_is_connected_or_did_not_ask(
    database_url: str, asked: bool
) -> None:
    """`asked`: it did, and has our app all the same."""

    async def body(shops: Shops) -> None:
        await put(shops, SHIRT)
        await set_taxes(shops, included=True)
        await _open(shops)
        connection = await the_connection(shops)
        merchant_id = connection.merchant_id
        await _enter(shops, merchant_id)
        async with await connect(shops.url) as conn, transaction(conn):
            entry = await lock_entry_by_hand(conn, merchant_id)
            await answer_prices(
                conn, entry, connection.id, 1, AsListed(), STAFF, shops.clock[0]
            )
        await _classify_all(shops, merchant_id)
        await uninstall(shops, "held")
        if asked:
            await ask_redaction(shops, "held")
            await install(shops)
            await release_webhooks(shops)
        else:
            await release_webhooks(shops)
        await work(shops)
        async with await connect(shops.url) as conn:
            for statement in REFUSED:
                with pytest.raises(psycopg.errors.RaiseException, match="append-only"):
                    async with transaction(conn):
                        await conn.execute(statement)

    _run(database_url, body)


@pytest.mark.parametrize("about", ["customers/data_request", "customers/redact"])
def test_a_webhook_about_a_customer_is_answered_and_kept_without_its_body(
    database_url: str, about: str
) -> None:
    async def body(shops: Shops) -> None:
        await _open(shops)
        await tell_of_a_customer(shops, about)
        await work(shops)
        async with await connect(shops.url) as conn:
            topic = await one_value(
                conn, "SELECT topic FROM shop_inbox WHERE body IS NULL", {}, str
            )
            assert topic == about
            # A copy in the clear anywhere else would be as bad.
            assert not await has_row(
                conn,
                "SELECT 1 FROM outbox WHERE payload::text LIKE '%%customer.ex%%'",
                {},
            )

    _run(database_url, body)


@pytest.mark.parametrize(
    "about", ["customers/data_request", "customers/redact", "shop/redact"]
)
def test_a_badly_signed_privacy_webhook_is_refused(
    database_url: str, about: str
) -> None:
    async def body(shops: Shops) -> None:
        answer = await shops.wired.control.post(
            f"http://mor/webhooks/shop/{shops.app.id}",
            content=b"{}",
            headers={
                "Shop-Signature": "0" * 64,
                "Shop-Domain": SHOP,
                "Shop-Topic": about,
                "Shop-Delivery-Id": "dlv_1",
            },
        )
        assert answer.status_code == 401
        assert await count_rows(shops.url, INBOX) == 0

    _run(database_url, body)

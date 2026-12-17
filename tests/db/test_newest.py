"""What is newest is decided by a unique number, never by the order of ids:
here a later row is given an id that sorts first. And of two writers at
once the second waits for the first to commit."""

import asyncio
import random
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta

from postgresql_kit.connection import transaction
from postgresql_kit.rows import one_value

from mor.audit import Actor, ActorKind
from mor.carriers.accounts import create_carrier_account
from mor.carriers.prices import NoCarrierAccount, read_price, request_shipping_price
from mor.carriers.records import CarrierProvider, Parcel, PriceExpiry, PriceQuestion
from mor.db.connect import Connection, connect
from mor.ids import CarrierCode, CountryCode, HsCode, MerchantSku, ServiceCode
from mor.markets.store import Loaded, latest_load, load_market
from mor.merchants.classifications import (
    classifications_in_force,
    classifications_of,
    classify,
)
from mor.merchants.records import KeyEnv, Merchant
from mor.merchants.ship_from import set_ship_from, ship_from_in_force
from mor.merchants.store import create_api_key, create_merchant
from mor.messaging.facts import PaymentDeclinedV1
from mor.messaging.guard import DuplicateGuard
from mor.messaging.store import append_fact
from mor.provider_accounts import ProviderAccountKind
from mor.psp.accounts import add_route, create_psp_account, route_for
from mor.psp.port import (
    CaptureMode,
    PaymentMethod,
    PspAccount,
    PspProvider,
    SettlementMode,
    StatusMode,
)
from tests.payments.support import (
    FAT_SALE_KEYED,
    Setup,
    attempts_of,
    drain,
    pay_on_page,
    release,
    session_state,
    with_setup,
)
from tests.quote.fixtures import WAREHOUSE, quote_market


NOW = datetime(2026, 12, 1, 9, 30, tzinfo=UTC)
ACTOR = Actor(ActorKind.SYSTEM, "test")
SKU = MerchantSku("LIN-01")
OLD_CODE = HsCode("610910")
NEW_CODE = HsCode("620520")
SG = CountryCode("SG")
# Sorts before any id made from a clock.
FIRST_ID = uuid.UUID("00000000-0000-7000-8000-000000000001")
QUESTION = PriceQuestion(
    carrier=CarrierCode("carrier"),
    service=ServiceCode("exp"),
    origin=CountryCode("VN"),
    destination=SG,
    parcel=Parcel(weight_g=1000, length_mm=200, width_mm=150, height_mm=100),
)


async def _merchant(conn: Connection, rng: random.Random) -> Merchant:
    return await create_merchant(
        conn, "Test Shop Co.", "Test Shop", CountryCode("VN"), 100, ACTOR, NOW, rng
    )


async def _carrier(conn: Connection, rng: random.Random) -> None:
    await create_carrier_account(
        conn,
        CarrierCode("carrier"),
        CarrierProvider.FAKE,
        ProviderAccountKind.FAKE,
        "http://mor/_fake/carrier/keyed/acct",
        timedelta(seconds=2),
        timedelta(hours=24),
        PriceExpiry.CARRIER_FIRST,
        NOW,
        rng,
    )


async def _psp(conn: Connection, name: str, rng: random.Random) -> PspAccount:
    return await create_psp_account(
        conn,
        name,
        PspProvider.FAKE,
        ProviderAccountKind.FAKE,
        f"http://mor/_fake/psp/{name}",
        timedelta(seconds=2),
        StatusMode.POLL,
        CaptureMode.SALE,
        DuplicateGuard.VENDOR_CONSTRAINT,
        (PaymentMethod.CARD,),
        "whsec-test",
        SettlementMode.FILE,
        NOW,
        rng,
    )


def test_the_code_in_force_is_the_last_one_set_whatever_its_id(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body() -> None:
        async with await connect(database_url) as conn:
            async with transaction(conn):
                seller = await _merchant(conn, rng)
                await classify(conn, seller.id, SKU, OLD_CODE, ACTOR, NOW, rng)
                await conn.execute(
                    """
                    INSERT INTO sku_classification
                      (id, merchant_id, merchant_sku, number, hs_code, created_at,
                       actor_kind, actor_id)
                    SELECT %(id)s, merchant_id, merchant_sku, number + 1,
                           %(code)s, created_at, actor_kind, actor_id
                    FROM sku_classification
                    """,
                    {"id": FIRST_ID, "code": NEW_CODE},
                )
            listed = await classifications_in_force(conn, seller.id)
            asked = await classifications_of(conn, seller.id, [SKU])
        assert listed[SKU].hs_code == NEW_CODE
        assert asked[SKU].hs_code == NEW_CODE

    asyncio.run(body())


def test_the_ship_from_in_force_is_the_last_one_set_whatever_its_id(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body() -> None:
        async with await connect(database_url) as conn:
            async with transaction(conn):
                seller = await _merchant(conn, rng)
                await set_ship_from(conn, seller.id, WAREHOUSE, ACTOR, NOW, rng)
                await conn.execute(
                    """
                    INSERT INTO merchant_ship_from
                      (id, merchant_id, number, name, email, phone_dial_code,
                       phone_number, line1, city, country, created_at,
                       actor_kind, actor_id)
                    SELECT %(id)s, merchant_id, number + 1, name, email,
                           phone_dial_code, phone_number, line1, 'Moved',
                           country, created_at, actor_kind, actor_id
                    FROM merchant_ship_from
                    """,
                    {"id": FIRST_ID},
                )
            in_force = await ship_from_in_force(conn, seller.id)
        assert in_force is not None
        assert in_force.city == "Moved"

    asyncio.run(body())


def test_the_load_in_force_is_the_last_one_whatever_its_id(
    database_url: str, rng: random.Random
) -> None:
    async def body() -> None:
        async with await connect(database_url) as conn:
            async with transaction(conn):
                first = await load_market(conn, quote_market(), "one", ACTOR, NOW, rng)
                assert isinstance(first, Loaded)
                await conn.execute(
                    """
                    INSERT INTO market_load
                      (id, number, content_sha256, git_commit, loaded_at,
                       actor_kind, actor_id)
                    SELECT %(id)s, number + 1, 'other', 'two', loaded_at,
                           actor_kind, actor_id
                    FROM market_load
                    """,
                    {"id": FIRST_ID},
                )
            in_force = await latest_load(conn)
        assert in_force is not None
        assert in_force.git_commit == "two"

    asyncio.run(body())


def test_of_two_routes_from_one_moment_the_last_one_added_takes_the_payment(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body() -> None:
        async with await connect(database_url) as conn:
            async with transaction(conn):
                seller = await _merchant(conn, rng)
                old = await _psp(conn, "old", rng)
                new = await _psp(conn, "new", rng)
                await add_route(conn, old.id, None, None, NOW, ACTOR, NOW, rng)
                await conn.execute(
                    """
                    INSERT INTO psp_route
                      (id, number, psp_account_id, effective_from, created_at,
                       actor_kind, actor_id)
                    SELECT %(id)s, number + 1, %(account)s, effective_from,
                           created_at, actor_kind, actor_id
                    FROM psp_route
                    """,
                    {"id": FIRST_ID, "account": new.id},
                )
            routed = await route_for(conn, seller.id, SG, NOW)
        assert routed is not None
        assert routed.account.id == new.id

    asyncio.run(body())


def test_the_price_held_is_the_last_one_asked_whatever_its_id(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body() -> None:
        async with await connect(database_url) as conn:
            async with transaction(conn):
                await _carrier(conn, rng)
                await request_shipping_price(conn, QUESTION, ACTOR, NOW, rng)
                await conn.execute(
                    "UPDATE shipping_price_lookup"
                    " SET state = 'not_served', finished_at = %(now)s",
                    {"now": NOW},
                )
                await conn.execute(
                    """
                    INSERT INTO shipping_price_lookup
                      (id, number, carrier, service, origin, destination,
                       weight_g, length_mm, width_mm, height_mm, state,
                       finished_at, created_at, updated_at)
                    SELECT %(id)s, number + 1, carrier, service, origin,
                           destination, weight_g, length_mm, width_mm,
                           height_mm, state, finished_at, created_at, updated_at
                    FROM shipping_price_lookup
                    """,
                    {"id": FIRST_ID},
                )
            held = await read_price(conn, QUESTION)
        assert held.latest is not None
        assert held.latest.id == FIRST_ID

    asyncio.run(body())


def test_a_session_ends_its_payment_by_the_last_attempt_whatever_its_id(
    database_url: str,
) -> None:
    """The second attempt's id sorts before the first's, and the first one's
    end is met again: the payment open now goes on."""

    async def body(setup: Setup) -> None:
        await pay_on_page(setup)
        await drain(setup)
        (first,) = await attempts_of(setup)
        await release(setup, first, "declined")
        await drain(setup)
        async with await connect(setup.url) as conn, transaction(conn):
            await conn.execute(
                """
                INSERT INTO payment_attempt
                  (id, session_id, number, quote_id, option_no, psp_account_id,
                   route_id, method, amount_minor, currency, return_url, state,
                   created_at, updated_at, actor_kind, actor_id)
                SELECT %(id)s, session_id, number + 1, quote_id, option_no,
                       psp_account_id, route_id, method, amount_minor, currency,
                       return_url, 'requested', created_at, updated_at,
                       actor_kind, actor_id
                FROM payment_attempt
                """,
                {"id": FIRST_ID},
            )
            await conn.execute("UPDATE checkout_session SET state = 'paying'")
            await append_fact(
                conn,
                PaymentDeclinedV1(
                    payment_attempt_id=first.id,
                    checkout_session_id=setup.session_id,
                    reason="declined",
                ),
                ACTOR,
                setup.clock[0],
                setup.rng,
            )
        await drain(setup)
        assert await session_state(setup) == "paying"
        assert [attempt.id for attempt in await attempts_of(setup)] == [
            first.id,
            FIRST_ID,
        ]

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body))


async def _until_blocked(observer: Connection, waiting: Connection) -> None:
    """Until `waiting`'s statement waits on a lock. The count only ends a
    test whose statement never waits."""
    for _ in range(1000):
        blocked = await one_value(
            observer,
            "SELECT cardinality(pg_blocking_pids(%(pid)s)) > 0",
            {"pid": waiting.info.backend_pid},
            bool,
        )
        if blocked:
            return
        await asyncio.sleep(0.01)
    raise AssertionError("the second writer never waited for the first")


async def _second_waits(
    url: str,
    first: Callable[[Connection], Awaitable[object]],
    second: Callable[[Connection], Awaitable[object]],
) -> None:
    """Both steps at once: the second waits until the first commits."""
    async with (
        await connect(url) as one,
        await connect(url) as two,
        await connect(url) as observer,
    ):

        async def second_step() -> None:
            async with transaction(two):
                await second(two)

        async with transaction(one):
            await first(one)
            waiting = asyncio.create_task(second_step())
            await _until_blocked(observer, two)
        await waiting


def test_of_two_codes_set_at_once_the_second_is_in_force(
    database_url: str, rng: random.Random
) -> None:
    async def body() -> None:
        async with await connect(database_url) as conn:
            async with transaction(conn):
                seller = await _merchant(conn, rng)
            await _second_waits(
                database_url,
                lambda one: classify(one, seller.id, SKU, OLD_CODE, ACTOR, NOW, rng),
                lambda two: classify(two, seller.id, SKU, NEW_CODE, ACTOR, NOW, rng),
            )
            in_force = await classifications_in_force(conn, seller.id)
        assert in_force[SKU].hs_code == NEW_CODE

    asyncio.run(body())


def test_of_two_ship_froms_set_at_once_the_second_is_in_force(
    database_url: str,
    rng: random.Random,
) -> None:
    moved = replace(WAREHOUSE, city="Moved")

    async def body() -> None:
        async with await connect(database_url) as conn:
            async with transaction(conn):
                seller = await _merchant(conn, rng)
            await _second_waits(
                database_url,
                lambda one: set_ship_from(one, seller.id, WAREHOUSE, ACTOR, NOW, rng),
                lambda two: set_ship_from(two, seller.id, moved, ACTOR, NOW, rng),
            )
            in_force = await ship_from_in_force(conn, seller.id)
        assert in_force is not None
        assert in_force.city == "Moved"

    asyncio.run(body())


def test_of_two_routes_added_at_once_the_second_takes_the_payment(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body() -> None:
        async with await connect(database_url) as conn:
            async with transaction(conn):
                seller = await _merchant(conn, rng)
                old = await _psp(conn, "old", rng)
                new = await _psp(conn, "new", rng)
            await _second_waits(
                database_url,
                lambda one: add_route(one, old.id, None, None, NOW, ACTOR, NOW, rng),
                lambda two: add_route(two, new.id, None, None, NOW, ACTOR, NOW, rng),
            )
            routed = await route_for(conn, seller.id, SG, NOW)
        assert routed is not None
        assert routed.account.id == new.id

    asyncio.run(body())


def test_a_price_asked_and_finished_meanwhile_is_the_second_askers_answer(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body() -> None:
        async with await connect(database_url) as conn:
            async with transaction(conn):
                await _carrier(conn, rng)
            answers: list[object] = []

            async def ask_and_finish(one: Connection) -> None:
                answers.append(
                    await request_shipping_price(one, QUESTION, ACTOR, NOW, rng)
                )
                await one.execute(
                    "UPDATE shipping_price_lookup"
                    " SET state = 'not_served', finished_at = %(now)s",
                    {"now": NOW},
                )

            async def ask(two: Connection) -> None:
                answers.append(
                    await request_shipping_price(two, QUESTION, ACTOR, NOW, rng)
                )

            await _second_waits(database_url, ask_and_finish, ask)
            held = await read_price(conn, QUESTION)
        assert held.open_id is None
        assert not isinstance(answers[0], NoCarrierAccount)
        assert answers[0] == answers[1]

    asyncio.run(body())


def test_a_code_being_set_does_not_hold_up_what_references_the_merchant(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body() -> None:
        async with (
            await connect(database_url) as one,
            await connect(database_url) as two,
        ):
            async with transaction(one):
                seller = await _merchant(one, rng)
            async with transaction(one):
                await classify(one, seller.id, SKU, OLD_CODE, ACTOR, NOW, rng)
                async with transaction(two):
                    await two.execute("SET LOCAL lock_timeout = '5s'")
                    await create_api_key(two, seller.id, KeyEnv.TEST, NOW, rng)

    asyncio.run(body())

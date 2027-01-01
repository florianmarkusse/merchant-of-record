"""A buyer's details go 7 days after its checkout ended (docs/design-in-shop.md §2)."""

import asyncio
import random
from dataclasses import replace
from datetime import timedelta

import psycopg
import pytest
from postgresql_kit.connection import transaction
from postgresql_kit.rows import all_values

from mor.checkout.details import NO_DETAILS, store_details
from mor.checkout.erasure import erase_details, schedule_erasure
from mor.checkout.records import SESSION_LIFETIME
from mor.checkout.sessions import lock_session
from mor.db.connect import connect
from tests.flow.erasure_checks import check_details_go_when_due
from tests.helpers import count_rows
from tests.payments.support import (
    FAT_SALE_KEYED,
    SG_ADDRESS,
    Setup,
    approve_at_the_psp,
    attempts_of,
    drain,
    merchant_auth,
    order_url,
    pay_on_page,
    release,
    session_state,
    with_setup,
)


KEPT = timedelta(days=7)


async def _typed_in_the_shop(setup: Setup) -> None:
    """And a second address given since, which the session now has."""
    async with await connect(setup.url) as conn, transaction(conn):
        typed = replace(NO_DETAILS, name="Typed Buyer")
        await store_details(conn, setup.session_id, typed, setup.clock[0])
    again = await setup.wired.control.post(
        f"{setup.page}/address",
        data={**SG_ADDRESS, "name": "Second Name"},
        headers={"origin": "http://mor"},
    )
    assert again.status_code == 303, again.text


async def _names(setup: Setup) -> list[str]:
    async with await connect(setup.url) as conn:
        await check_details_go_when_due(conn)
        return await all_values(
            conn,
            """
            SELECT name FROM checkout_address WHERE name IS NOT NULL
            UNION ALL SELECT name FROM checkout_details ORDER BY name
            """,
            {},
            str,
        )


ALL = ["Second Name", "Tan Mei Ling", "Typed Buyer"]


def test_details_go_seven_days_after_an_unpaid_checkout_ended(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(setup: Setup) -> None:
        await _typed_in_the_shop(setup)
        setup.clock[0] += SESSION_LIFETIME
        ended = setup.clock[0]
        await drain(setup)
        assert await session_state(setup) == "expired"
        setup.clock[0] = ended + KEPT - timedelta(minutes=5)
        await drain(setup)
        assert await _names(setup) == ALL
        setup.clock[0] = ended + KEPT
        await drain(setup)
        assert await _names(setup) == []
        kept = "SELECT count(*) FROM checkout_address WHERE country = 'SG'"
        assert await count_rows(setup.url, kept) == 2
        assert await count_rows(setup.url, "SELECT count(*) FROM quote") == 2
        # Who asks about it since is answered without the person.
        page = await setup.wired.control.get(setup.page)
        assert page.status_code == 303
        seen = await setup.wired.control.get(
            f"http://mor/v1/checkout_sessions/cs_{setup.session_id.hex}",
            headers=await merchant_auth(setup),
        )
        assert seen.status_code == 200 and '"SG"' in seen.text, seen.text

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body, rng))


def test_an_orders_address_is_kept_and_the_others_go(
    database_url: str, rng: random.Random
) -> None:
    async def body(setup: Setup) -> None:
        await _typed_in_the_shop(setup)
        await approve_at_the_psp(setup)
        await drain(setup)
        assert await session_state(setup) == "completed"
        assert await _names(setup) == ALL
        setup.clock[0] += KEPT
        await drain(setup)
        assert await _names(setup) == ["Second Name"]
        order = await setup.wired.control.get(await order_url(setup))
        assert order.status_code == 200 and "Second Name" in order.text
        assert (await setup.wired.control.get(setup.page)).status_code == 200

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body, rng))


def test_details_stay_while_a_payment_is_not_final(
    database_url: str, rng: random.Random
) -> None:
    """Its session has not ended, and a fact that says it is time changes nothing."""

    async def body(setup: Setup) -> None:
        await _typed_in_the_shop(setup)
        await pay_on_page(setup)
        async with await connect(setup.url) as conn, transaction(conn):
            session = await lock_session(conn, setup.session_id)
            assert session is not None and session.state.value == "paying"
            await erase_details(conn, session, setup.clock[0] + KEPT * 2)
        assert await _names(setup) == ALL

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body, rng))


def test_a_checkout_that_ended_as_its_payment_did_keeps_its_details_from_then(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(setup: Setup) -> None:
        await pay_on_page(setup)
        await drain(setup, rounds=1)
        setup.clock[0] += SESSION_LIFETIME - timedelta(minutes=5)
        (attempt,) = await attempts_of(setup)
        setup.clock[0] += timedelta(minutes=10)
        await release(setup, attempt, "declined")
        await drain(setup)
        assert await session_state(setup) == "expired"
        assert await _names(setup) == ["Tan Mei Ling"]
        setup.clock[0] += KEPT
        await drain(setup)
        assert await _names(setup) == []

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body, rng))


def test_the_fact_twice_and_late_erases_once(
    database_url: str, rng: random.Random
) -> None:
    async def body(setup: Setup) -> None:
        setup.clock[0] += SESSION_LIFETIME
        await drain(setup)
        setup.clock[0] += KEPT * 3
        await drain(setup)
        erased = "SELECT count(DISTINCT erased_at) FROM checkout_address"
        assert await count_rows(setup.url, erased) == 1
        async with await connect(setup.url) as conn, transaction(conn):
            session = await lock_session(conn, setup.session_id)
            assert session is not None
            await schedule_erasure(conn, session, setup.clock[0], setup.rng)
        setup.clock[0] += KEPT
        before = (
            "SELECT extract(epoch FROM max(erased_at))::bigint FROM checkout_address"
        )
        at = await count_rows(setup.url, before)
        await drain(setup)
        assert await count_rows(setup.url, before) == at
        waiting = "SELECT count(*) FROM outbox_delivery WHERE handled_at IS NULL"
        assert await count_rows(setup.url, waiting) == 0

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body, rng))


@pytest.mark.parametrize(
    "change",
    [
        "UPDATE checkout_address SET name = 'Another'",
        "UPDATE checkout_address SET name = NULL",
        "UPDATE checkout_address SET erased_at = created_at",
        "UPDATE checkout_address SET country = 'TH', erased_at = created_at",
        "DELETE FROM checkout_address",
    ],
)
def test_the_database_allows_no_other_change(
    change: str, database_url: str, rng: random.Random
) -> None:
    async def body(setup: Setup) -> None:
        async with await connect(setup.url) as conn:
            with pytest.raises(psycopg.Error, match="checkout_address"):
                async with transaction(conn):
                    await conn.execute(change.encode())

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body, rng))


def test_the_database_keeps_an_orders_address(
    database_url: str, rng: random.Random
) -> None:
    async def body(setup: Setup) -> None:
        await approve_at_the_psp(setup)
        await drain(setup)
        async with await connect(setup.url) as conn:
            with pytest.raises(psycopg.Error, match="that of an order"):
                async with transaction(conn):
                    await conn.execute(
                        """
                        UPDATE checkout_address SET name = NULL, email = NULL,
                            phone_dial_code = NULL, phone_number = NULL, line1 = NULL,
                            line2 = NULL, city = NULL, region = NULL, postcode = NULL,
                            erased_at = created_at
                        """
                    )

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body, rng))

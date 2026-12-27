"""The monthly run beside the refund of a return (docs/design-payouts.md §2): until its
refund a return holds the order, so what the run pays for the order has the refund taken
off, wherever between the run's statements the refund commits."""

import asyncio
from dataclasses import dataclass

from messaging_kit.outcome import Ran
from postgresql_kit.connection import transaction
from postgresql_kit.rows import fetch_all

from mor.db.connect import Connection, connect
from mor.merchants.return_settings import KeepIt
from mor.messaging.routing import ConsumerName
from mor.messaging.worker import find_candidates, run_one
from mor.payouts.run import run_month
from mor.payouts.settings import lock_payee
from mor.refunds.records import RefundReason
from mor.returns.requests import ClaimDecided, ReturnAsked, approve_claim
from tests.helpers import ENV, KEYS, empty_tables
from tests.payments.support import Setup
from tests.payouts.support import PRICE, next_first, set_up, sgd
from tests.races import Race, new_race, run_race, second_stops_at
from tests.returns.support import STAFF, Sold, ask, with_sold


@dataclass(frozen=True)
class _Paid:
    amount_minor: int


async def _run_due(conn: Connection, setup: Setup, only: ConsumerName) -> int:
    """Those due of one consumer."""
    ran = 0
    for candidate in await find_candidates(conn, setup.clock[0], 100):
        if candidate.consumer == only:
            result = await run_one(
                conn,
                setup.wired.http,
                ENV,
                KEYS,
                candidate,
                setup.clock[0],
                setup.rng,
            )
            assert isinstance(result, Ran), result
            ran += 1
    return ran


async def _refund_waits(setup: Setup, sold: Sold) -> None:
    """On the 1st, the run is due and so is the refund of an approved claim."""
    asked = await ask(
        setup, sold, reason=RefundReason.DEFECTIVE, explanation="a seam is open"
    )
    assert isinstance(asked, ReturnAsked), asked
    await set_up(setup, sgd(1000))
    setup.clock[0] = next_first(setup.clock[0])
    async with await connect(setup.url) as conn:
        async with transaction(conn):
            decided = await approve_claim(
                conn, asked.return_id, STAFF, setup.clock[0], setup.rng
            )
        assert decided == ClaimDecided()
        await _run_due(conn, setup, ConsumerName.RETURN_LABEL_CREATE)


async def _race(setup: Setup, sold: Sold, turn: int) -> list[int]:
    """The run stops after `turn` statements until the refund is booked; what it then
    paid for the order."""
    await _refund_waits(setup, sold)
    race: Race = new_race(second_stops_at(turn))

    async def refunds() -> None:
        async with await connect(
            setup.url, open_connection=race.open_connection
        ) as conn:
            assert await _run_due(conn, setup, ConsumerName.RETURN_REFUND) == 1

    async def runs() -> None:
        async with (
            await connect(setup.url, open_connection=race.open_connection) as conn,
            transaction(conn),
        ):
            payee = await lock_payee(conn, setup.shop.merchant_id)
            assert payee is not None
            await run_month(
                conn,
                payee,
                setup.clock[0].date(),
                setup.clock[0],
                setup.rng,
            )

    await run_race(setup.url, race, [refunds(), runs()])
    async with await connect(setup.url) as conn:
        paid = await fetch_all(
            conn,
            "SELECT amount_minor FROM merchant_payout_order_amount"
            " ORDER BY order_id, currency",
            {},
            _Paid,
        )
    return [each.amount_minor for each in paid]


def test_a_run_never_pays_for_an_order_without_the_refund_that_released_it(
    database_url: str,
) -> None:
    """Whole before the run or whole after it, as if one had waited for the other."""
    found: list[list[int]] = []
    for turn in range(16):
        asyncio.run(empty_tables(database_url))

        async def body(setup: Setup, sold: Sold, turn: int = turn) -> None:
            found.append(await _race(setup, sold, turn))

        with_sold(database_url, KeepIt(), body)
    refunded_first = found[0]
    assert len(refunded_first) == 1
    assert 0 < refunded_first[0] < PRICE
    held = found.index([])  # from here the run read the order before its refund
    assert found == [refunded_first] * held + [[]] * (len(found) - held)

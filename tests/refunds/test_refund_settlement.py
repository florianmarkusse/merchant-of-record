"""Refunds in the PSP's settlement (docs/design-refunds.md §5): the fake cuts them with
its captures, and each line books only its fee, once the try stands as it says."""

import asyncio
from collections.abc import Sequence
from dataclasses import dataclass, replace

import pytest
from messaging_kit.outcome import Failed
from postgresql_kit.connection import transaction
from postgresql_kit.rows import fetch_all

from mor.db.connect import connect
from mor.messaging.guard import DuplicateGuard
from mor.messaging.routing import ConsumerName
from mor.messaging.worker import find_candidates, run_one
from mor.payments.inbound import store_inbox
from mor.psp.dev_client import CSV_HEADER
from mor.psp.port import InboundMode, SettlementMode, StatusMode
from mor.refunds.records import RefundState
from mor.refunds.requests import RefundMade, TriedAgain
from mor.settlement.fetch import start_settlement_reading
from tests.helpers import ENV, KEYS
from tests.payments.support import (
    ACTOR,
    FAT_SALE_KEYED,
    NOW,
    SGD_PRICE,
    Setup,
    approve_at_the_psp,
    attempts_of,
    drain,
    pay_after_a_decline,
    pay_on_page,
    quoted_session,
    release,
    with_setup,
)
from tests.refunds.support import (
    Try,
    again,
    balance_of,
    end_at_the_psp,
    made_refund,
    paid_order,
    tries_seen,
)


POLLED = replace(FAT_SALE_KEYED, status_mode=StatusMode.POLL)


async def _start_reading(setup: Setup) -> None:
    async with await connect(setup.url) as conn, transaction(conn):
        assert await start_settlement_reading(
            conn, setup.shop.account.id, ACTOR, NOW, setup.rng
        )


async def _cut(setup: Setup) -> int:
    """How many batches it made."""
    cut = await setup.wired.control.post(
        f"{setup.shop.account.base_url}/settlements", json={}
    )
    assert cut.status_code == 200, cut.text
    return len(cut.json()["batches"])


async def _read(setup: Setup) -> None:
    setup.clock[0] += setup.shop.account.settlement_interval
    await drain(setup)


@dataclass(frozen=True)
class _Line:
    type: str
    state: str
    exception: str | None


async def _lines(setup: Setup) -> list[_Line]:
    async with await connect(setup.url) as conn:
        return await fetch_all(
            conn,
            """
            SELECT l.type::text AS type, l.state::text AS state,
                   x.kind::text AS exception
            FROM settlement_line l LEFT JOIN settlement_exception x ON x.line_id = l.id
            ORDER BY l.type, l.settled_at, l.vendor_line_id, l.id, x.id
            """,
            {},
            _Line,
        )


@dataclass(frozen=True)
class _Payout:
    reconciliation: str


async def _reconciliations(setup: Setup) -> list[str]:
    async with await connect(setup.url) as conn:
        payouts = await fetch_all(
            conn,
            "SELECT reconciliation::text AS reconciliation FROM settlement_payout"
            " ORDER BY recorded_at, id",
            {},
            _Payout,
        )
    return [payout.reconciliation for payout in payouts]


CAPTURE = _Line("capture", "booked", None)
REFUND = _Line("refund", "booked", None)
RETURNED = _Line("refund_returned", "booked", None)


@pytest.mark.parametrize("mode", list(SettlementMode))
def test_a_refund_is_settled_with_its_payment_and_its_fee_is_ours(
    database_url: str, mode: SettlementMode
) -> None:
    async def body(setup: Setup) -> None:
        order_id = await paid_order(setup)
        await _start_reading(setup)
        assert await _cut(setup) == 1
        await _read(setup)
        kept = await balance_of(setup, "psp_fee_variance")
        await made_refund(setup, order_id, 1)
        await drain(setup)
        # More went back than came in: the PSP pays nothing out until that turns.
        assert await _cut(setup) == 0
        second = await _another_payment(setup)
        await drain(second)
        between = await balance_of(setup, "psp_clearing")
        assert await _cut(setup) == 1
        await _read(setup)
        assert await _lines(setup) == [CAPTURE, CAPTURE, REFUND]
        assert await _reconciliations(setup) == ["balanced", "balanced"]
        assert between > 0
        assert await balance_of(setup, "psp_clearing") == 0
        assert await balance_of(setup, "refund_payable") == 0
        # The second payment's gap is the first one's; the rest is the refund's fee.
        assert await balance_of(setup, "psp_fee_variance") == 2 * kept + 25

    asyncio.run(
        with_setup(database_url, replace(FAT_SALE_KEYED, settlement_mode=mode), body)
    )


async def _another_payment(setup: Setup) -> Setup:
    quoted = await quoted_session(
        setup.url, setup.shop.merchant_id, SGD_PRICE, setup.rng, setup.clock[0]
    )
    other = replace(setup, session_id=quoted.session_id, option=quoted.option)
    await approve_at_the_psp(other)
    return other


def test_a_polled_account_learns_from_its_settlement_that_the_money_came_back(
    database_url: str,
) -> None:
    async def body(setup: Setup) -> None:
        order_id = await paid_order(setup)
        await _start_reading(setup)
        made = await made_refund(setup, order_id, 1)
        await drain(setup)
        assert await _cut(setup) == 1
        await _read(setup)
        (paid,) = await tries_seen(setup)
        await end_at_the_psp(setup, paid, "failed")
        await drain(setup)
        assert (await tries_seen(setup))[0].state == RefundState.SUCCEEDED, "not polled"

        assert await _cut(setup) == 1
        await _read(setup)
        assert (await tries_seen(setup))[0].state == RefundState.FAILED
        assert await _lines(setup) == [CAPTURE, REFUND, RETURNED]
        assert await balance_of(setup, "refund_payable") == -made.amount.amount_minor
        assert await balance_of(setup, "psp_clearing") == 0

    asyncio.run(with_setup(database_url, POLLED, body))


async def _run_only(setup: Setup, consumers: Sequence[ConsumerName]) -> None:
    async with await connect(setup.url) as worker:
        for _ in range(20):
            for candidate in await find_candidates(worker, setup.clock[0], 50):
                if candidate.consumer in consumers:
                    ran = await run_one(
                        worker,
                        setup.wired.http,
                        ENV,
                        KEYS,
                        candidate,
                        setup.clock[0],
                        setup.rng,
                    )
                    assert not isinstance(ran, Failed), ran


def test_a_line_ahead_of_the_refund_s_own_news_waits_for_it(database_url: str) -> None:
    async def body(setup: Setup) -> None:
        order_id = await paid_order(setup)
        await _start_reading(setup)
        await made_refund(setup, order_id, 1)
        await _run_only(setup, (ConsumerName.PSP_REFUND_CREATE,))
        (pending,) = await tries_seen(setup)
        assert pending.outcome == RefundState.PENDING
        await end_at_the_psp(setup, pending, "succeeded")
        assert await _cut(setup) == 1
        setup.clock[0] += setup.shop.account.settlement_interval
        await _run_only(
            setup,
            (
                ConsumerName.PSP_SETTLEMENT_FETCH,
                ConsumerName.PSP_INBOX_DECODE,
                ConsumerName.SETTLEMENT_LINE_BOOK,
            ),
        )
        assert await _lines(setup) == [CAPTURE, _Line("refund", "waiting", None)]
        await drain(setup)
        assert await _lines(setup) == [CAPTURE, REFUND]
        assert await balance_of(setup, "psp_clearing") == 0

    asyncio.run(with_setup(database_url, replace(POLLED, refunds="pending"), body))


@dataclass(frozen=True)
class _Lost:
    refund: RefundMade
    at_the_psp: Try


async def _lose_the_answer(setup: Setup) -> _Lost:
    """A refund pending at the PSP, whose answer was lost and which the lookup did
    not show yet."""
    order_id = await paid_order(setup)
    await _start_reading(setup)
    made = await made_refund(setup, order_id, 1)
    await _run_only(setup, (ConsumerName.PSP_REFUND_CREATE,))
    (pending,) = await tries_seen(setup)
    async with await connect(setup.url) as conn, transaction(conn):
        await conn.execute(
            "UPDATE refund_request SET state = 'sent', outcome = 'needs_person',"
            " provider_refund_id = NULL"
        )
        await conn.execute("UPDATE refund SET state = 'needs_person'")
    return _Lost(made, pending)


UNKEYED_PENDING = replace(POLLED, guard=DuplicateGuard.NONE, refunds="pending")


def test_a_line_the_psp_sent_no_word_of_finds_the_lost_try(database_url: str) -> None:
    async def body(setup: Setup) -> None:
        lost = await _lose_the_answer(setup)
        await end_at_the_psp(setup, lost.at_the_psp, "succeeded")
        await drain(setup)
        assert (await tries_seen(setup))[0].state == RefundState.NEEDS_PERSON
        assert await _cut(setup) == 1
        await _read(setup)
        (found,) = await tries_seen(setup)
        assert found.state == RefundState.SUCCEEDED
        assert await _lines(setup) == [CAPTURE, REFUND]
        assert await balance_of(setup, "psp_clearing") == 0

    asyncio.run(with_setup(database_url, UNKEYED_PENDING, body))


def test_a_buyer_paid_twice_leaves_both_lines_booked(database_url: str) -> None:
    async def body(setup: Setup) -> None:
        lost = await _lose_the_answer(setup)
        assert await again(setup, lost.refund.refund_id) == TriedAgain(2)
        await _run_only(setup, (ConsumerName.PSP_REFUND_CREATE,))
        second = (await tries_seen(setup))[-1]
        await end_at_the_psp(setup, second, "succeeded")
        await drain(setup)
        assert second.provider_refund_id != lost.at_the_psp.provider_refund_id
        assert (await tries_seen(setup))[-1].state == RefundState.SUCCEEDED
        # The first try paid too. The refund stays what it was, and only the try's own
        # fact tells its line.
        await end_at_the_psp(setup, lost.at_the_psp, "succeeded")
        await drain(await _another_payment(setup))
        assert await _cut(setup) == 1
        await _read(setup)
        for tried in await tries_seen(setup):
            assert tried.outcome == RefundState.SUCCEEDED
        assert await _lines(setup) == [CAPTURE, CAPTURE, REFUND, REFUND]
        assert await balance_of(setup, "psp_clearing") == 0
        # What the buyer got too much.
        paid_too_much = await balance_of(setup, "refund_payable")
        assert paid_too_much == lost.refund.amount.amount_minor

    asyncio.run(with_setup(database_url, UNKEYED_PENDING, body))


def test_a_refund_made_on_the_psp_s_dashboard_is_a_person_s(database_url: str) -> None:
    async def body(setup: Setup) -> None:
        await paid_order(setup)
        await _start_reading(setup)
        (attempt,) = await attempts_of(setup)
        told = await setup.wired.control.post(
            f"{setup.shop.account.base_url}/payments/{attempt.provider_payment_id}"
            "/dashboard-refund",
            json={"amount_minor": 100},
        )
        assert told.status_code == 201, told.text
        assert await _cut(setup) == 1
        await _read(setup)
        unknown = _Line("refund", "exception", "unknown_reference")
        assert await _lines(setup) == [CAPTURE, unknown]
        assert await _reconciliations(setup) == ["balanced"]

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body))


@pytest.mark.parametrize(
    ("changed", "kind"),
    [
        ({"refund_id": "rfd_never_asked"}, "unknown_reference"),
        ({"refund_id": ""}, "unknown_reference"),
        ({"payment_id": "pay_of_another"}, "unknown_reference"),
        ({"gross_minor": "-1"}, "amount_differs"),
        ({"currency": "USD"}, "currency_differs"),
        ({}, "settled_twice"),
    ],
)
def test_a_line_that_does_not_fit_its_refund_books_nothing(
    database_url: str, changed: dict[str, str], kind: str
) -> None:
    async def body(setup: Setup) -> None:
        order_id = await paid_order(setup)
        await _start_reading(setup)
        made = await made_refund(setup, order_id, 1)
        await drain(setup)
        assert await _cut(setup) == 1
        await _read(setup)
        (attempt,) = await attempts_of(setup)
        (tried,) = await tries_seen(setup)
        fee = await balance_of(setup, "psp_fee_variance")
        line = {
            "record": "line",
            "batch": "stl_made_up",
            "id": "stl_made_up-1",
            "type": "refund",
            "payment_id": str(attempt.provider_payment_id),
            "reference": str(made.refund_id),
            "currency": "SGD",
            "gross_minor": str(-made.amount.amount_minor),
            "fee_minor": "25",
            "net_minor": "0",
            "date": "2043-11-18T09:30:00+00:00",
            "refund_id": str(tried.provider_refund_id),
            "dispute_id": "",
            **changed,
        }
        payout = {
            **line,
            "record": "merchant_payout",
            "id": "stl_made_up-payout",
            "currency": "SGD",
        }
        rows = [",".join(CSV_HEADER)]
        for row in (line, payout):
            rows.append(",".join([row[column] for column in CSV_HEADER]))
        async with await connect(setup.url) as conn, transaction(conn):
            await store_inbox(
                conn,
                setup.shop.account.id,
                InboundMode.SETTLEMENT_FILE,
                "\n".join(rows).encode(),
                None,
                setup.clock[0],
                setup.rng,
            )
        await drain(setup)
        exceptions = [seen for seen in await _lines(setup) if seen.exception]
        assert exceptions == [_Line("refund", "exception", kind)]
        assert await balance_of(setup, "psp_fee_variance") == fee

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body))


def test_a_second_capture_and_its_refund_are_settled_and_leave_nothing(
    database_url: str,
) -> None:
    async def body(setup: Setup) -> None:
        await pay_on_page(setup)
        await drain(setup)
        await release(setup, (await attempts_of(setup))[-1], "declined")
        await drain(setup)
        await paid_order(setup)
        await pay_after_a_decline(setup)
        await _start_reading(setup)
        assert await _cut(setup) == 1
        await _read(setup)
        assert await _lines(setup) == [CAPTURE, CAPTURE, REFUND]
        assert await _reconciliations(setup) == ["balanced"]
        assert await balance_of(setup, "psp_clearing") == 0
        assert await balance_of(setup, "psp_fee_collected") == 0

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body))

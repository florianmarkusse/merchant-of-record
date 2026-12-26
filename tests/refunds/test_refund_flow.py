"""A refund from its request to the PSP's last word (docs/design-refunds.md §3 to §5),
on a real database against the fake PSP."""

import asyncio
import uuid
from dataclasses import dataclass, replace

import pytest
from postgresql_kit.connection import transaction
from postgresql_kit.rows import fetch_all, one_value

from mor.db.connect import Connection, connect
from mor.ids import OrderId, PspEventId, PspInboxId, PspRefundId, RefundId
from mor.messaging.facts import RefundEventReceivedV1
from mor.messaging.guard import DuplicateGuard
from mor.money.amount import Money
from mor.money.currency import Currency
from mor.orders.store import lock_order
from mor.payments.attempts import read_attempt
from mor.payments.transitions import AttemptState
from mor.psp.port import CaptureMode, RefundEventKind, StatusMode
from mor.refunds.inbound import apply_event
from mor.refunds.records import OrderRefundReason, RefundReason, RefundState
from mor.refunds.requests import (
    NotRefundable,
    NotStuck,
    RefundMade,
    RefundUnits,
    TriedAgain,
    request_refund,
    try_again,
)
from mor.refunds.store import lock_refund
from tests.helpers import count_rows
from tests.payments.support import (
    ACTOR,
    FAT_SALE_KEYED,
    Setup,
    Wiring,
    approve_at_the_psp,
    attempts_of,
    drain,
    pay_after_a_decline,
    pay_on_page,
    release,
    session_state,
    with_setup,
    words,
)
from tests.races import second_waits


PENDING = replace(FAT_SALE_KEYED, refunds="pending")
UNKEYED = replace(FAT_SALE_KEYED, guard=DuplicateGuard.NONE)
MODES = [
    FAT_SALE_KEYED,
    replace(FAT_SALE_KEYED, status_mode=StatusMode.PUSH_THIN),
    replace(FAT_SALE_KEYED, status_mode=StatusMode.POLL),
    replace(FAT_SALE_KEYED, capture_mode=CaptureMode.AUTHORISE_CAPTURE),
]


async def _paid_order(setup: Setup) -> OrderId:
    await approve_at_the_psp(setup)
    await drain(setup)
    return await _only_order(setup)


async def _only_order(setup: Setup) -> OrderId:
    async with await connect(setup.url) as conn:
        return OrderId(await one_value(conn, "SELECT id FROM order_", {}, uuid.UUID))


async def _ask(
    setup: Setup,
    order_id: OrderId,
    quantity: int,
    reason: OrderRefundReason = RefundReason.WITHDRAWAL,
    line: int = 0,
) -> RefundMade | NotRefundable:
    async with await connect(setup.url) as conn, transaction(conn):
        order = await lock_order(conn, order_id)
        assert order is not None
        return await request_refund(
            conn,
            order,
            reason,
            [RefundUnits(line, quantity)],
            ACTOR,
            setup.clock[0],
            setup.rng,
        )


async def _made(
    setup: Setup,
    order_id: OrderId,
    quantity: int,
    reason: OrderRefundReason = RefundReason.WITHDRAWAL,
) -> RefundMade:
    made = await _ask(setup, order_id, quantity, reason)
    assert isinstance(made, RefundMade), made
    return made


async def _again(setup: Setup, refund_id: RefundId) -> TriedAgain | NotStuck:
    async with await connect(setup.url) as conn, transaction(conn):
        return await try_again(conn, refund_id, ACTOR, setup.clock[0], setup.rng)


@dataclass(frozen=True, kw_only=True)
class _Try:
    state: RefundState
    outcome: RefundState
    provider_refund_id: PspRefundId | None
    sends: int


async def _tries(setup: Setup) -> list[_Try]:
    """Of every refund, oldest first, each with its refund's state."""
    async with await connect(setup.url) as conn:
        return await fetch_all(
            conn,
            """
            SELECT r.state, t.outcome, t.provider_refund_id, t.sends
            FROM refund_request t JOIN refund r ON r.id = t.refund_id
            ORDER BY r.requested_at, r.id, t.number
            """,
            {},
            _Try,
        )


async def _balance(setup: Setup, kind: str, currency: Currency = Currency.SGD) -> int:
    async with await connect(setup.url) as conn:
        return await one_value(
            conn,
            """
            SELECT coalesce(sum(amount_minor), 0)::bigint FROM journal_line
            WHERE account_kind::text = %(kind)s AND currency = %(currency)s
            """,
            {"kind": kind, "currency": currency},
            int,
        )


async def _at_the_psp(setup: Setup) -> int:
    return await count_rows(
        setup.url, "SELECT count(*) FROM fake_vendor.psp_fake_refund"
    )


async def _end(setup: Setup, tried: _Try, outcome: str) -> None:
    """The PSP ends the try's refund, or its money comes back."""
    told = await setup.wired.control.post(
        f"{setup.shop.account.base_url}/refunds/{tried.provider_refund_id}/release",
        json={"outcome": outcome},
    )
    assert told.status_code == 200, told.text


async def _script(setup: Setup, fault: str) -> None:
    scripted = await setup.wired.control.post(
        "http://mor/_fake/psp/faults",
        json={
            "account": setup.shop.account.name,
            "operation": "refund",
            "fault": fault,
        },
    )
    assert scripted.status_code == 204, scripted.text


# --- to the PSP and back ------------------------------------------------------------


@pytest.mark.parametrize("wiring", MODES)
def test_units_go_back_in_parts_up_to_all_that_was_captured(
    database_url: str, wiring: Wiring
) -> None:
    async def body(setup: Setup) -> None:
        order_id = await _paid_order(setup)
        (attempt,) = await attempts_of(setup)
        first = await _made(setup, order_id, 1)
        assert await _balance(setup, "refund_payable") == -first.amount.amount_minor
        await drain(setup)
        second = await _made(setup, order_id, 1)
        await drain(setup)
        total = first.amount.amount_minor + second.amount.amount_minor
        assert total == attempt.amount.amount_minor
        # Shipping and the charges per parcel wait for the last unit.
        assert second.amount.amount_minor > first.amount.amount_minor
        for tried in await _tries(setup):
            assert (tried.state, tried.outcome, tried.sends) == (
                RefundState.SUCCEEDED,
                RefundState.SUCCEEDED,
                1,
            )
        for emptied in ("refund_payable", "psp_clearing", "tax_payable"):
            assert await _balance(setup, emptied) == 0, emptied
        assert await _balance(setup, "fx_fee_collected") == 0
        assert await _ask(setup, order_id, 1) == NotRefundable("more_than_left")

    asyncio.run(with_setup(database_url, wiring, body))


@pytest.mark.parametrize("mode", list(StatusMode))
def test_a_pending_refund_is_paid_when_the_psp_says_so(
    database_url: str, mode: StatusMode
) -> None:
    async def body(setup: Setup) -> None:
        order_id = await _paid_order(setup)
        made = await _made(setup, order_id, 2)
        await drain(setup, rounds=3)
        (waiting,) = await _tries(setup)
        assert waiting.outcome == RefundState.PENDING
        assert await _balance(setup, "refund_payable") == -made.amount.amount_minor
        await _end(setup, waiting, "succeeded")
        await drain(setup)
        (paid,) = await _tries(setup)
        assert paid == replace(
            waiting, state=RefundState.SUCCEEDED, outcome=RefundState.SUCCEEDED
        )
        assert await _balance(setup, "refund_payable") == 0
        assert await _balance(setup, "psp_clearing") == 0

    asyncio.run(with_setup(database_url, replace(PENDING, status_mode=mode), body))


@pytest.mark.parametrize("mode", [StatusMode.PUSH_FAT, StatusMode.PUSH_THIN])
def test_money_that_came_back_is_owed_again_and_paid_by_the_next_try(
    database_url: str, mode: StatusMode
) -> None:
    async def body(setup: Setup) -> None:
        order_id = await _paid_order(setup)
        made = await _made(setup, order_id, 2)
        await drain(setup)
        (paid,) = await _tries(setup)
        await _end(setup, paid, "failed")
        await drain(setup)
        (returned,) = await _tries(setup)
        assert returned.state == RefundState.FAILED
        assert await _balance(setup, "refund_payable") == -made.amount.amount_minor
        # Its units stay refunded: the buyer is owed them, once.
        assert await _ask(setup, order_id, 1) == NotRefundable("more_than_left")

        assert await _again(setup, made.refund_id) == TriedAgain(2)
        assert await _again(setup, made.refund_id) == NotStuck(RefundState.REQUESTED)
        await drain(setup)
        first, second = await _tries(setup)
        assert (first.outcome, second.outcome) == (
            RefundState.FAILED,
            RefundState.SUCCEEDED,
        )
        assert second.state == RefundState.SUCCEEDED
        assert await _balance(setup, "refund_payable") == 0
        assert await _balance(setup, "psp_clearing") == 0

    asyncio.run(
        with_setup(database_url, replace(FAT_SALE_KEYED, status_mode=mode), body)
    )


def test_the_same_news_twice_books_once(database_url: str) -> None:
    async def body(setup: Setup) -> None:
        order_id = await _paid_order(setup)
        await _made(setup, order_id, 1)
        await drain(setup)
        entries = "SELECT count(*) FROM journal_entry"
        before = await count_rows(setup.url, entries)
        resent = await setup.wired.control.post(
            f"{setup.shop.account.base_url}/events/redeliver", json={"all": True}
        )
        assert resent.status_code == 200, resent.text
        await drain(setup)
        assert await count_rows(setup.url, entries) == before
        assert await count_rows(setup.url, "SELECT count(*) FROM refund_event") == 1

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body))


# --- when an answer is lost ----------------------------------------------------------


@pytest.mark.parametrize(
    "guard", [DuplicateGuard.VENDOR_CONSTRAINT, DuplicateGuard.NONE]
)
@pytest.mark.parametrize("mode", list(StatusMode))
@pytest.mark.parametrize("fault", ["timeout_after_work", "fail_500_after_work"])
def test_a_lost_answer_never_pays_twice(
    database_url: str, guard: DuplicateGuard, mode: StatusMode, fault: str
) -> None:
    async def body(setup: Setup) -> None:
        order_id = await _paid_order(setup)
        await _script(setup, fault)
        await _made(setup, order_id, 2)
        await drain(setup)
        assert await _at_the_psp(setup) == 1
        (tried,) = await _tries(setup)
        assert tried.outcome == RefundState.SUCCEEDED
        assert await _balance(setup, "refund_payable") == 0

    wiring = replace(FAT_SALE_KEYED, guard=guard, status_mode=mode)
    asyncio.run(with_setup(database_url, wiring, body))


def test_one_the_psp_does_not_show_goes_to_a_person_who_tries_again(
    database_url: str,
) -> None:
    async def body(setup: Setup) -> None:
        order_id = await _paid_order(setup)
        await _script(setup, "fail_500")
        made = await _made(setup, order_id, 2)
        await drain(setup)
        # A 500 may have done the work: never sent again by itself.
        (lost,) = await _tries(setup)
        assert (lost.state, lost.sends) == (RefundState.NEEDS_PERSON, 1)
        assert await _at_the_psp(setup) == 0
        assert await _again(setup, made.refund_id) == TriedAgain(2)
        await drain(setup)
        assert (await _tries(setup))[-1].state == RefundState.SUCCEEDED
        assert await _balance(setup, "refund_payable") == 0

    asyncio.run(with_setup(database_url, UNKEYED, body))


def test_a_lost_try_that_paid_after_all_is_not_paid_again(database_url: str) -> None:
    async def body(setup: Setup) -> None:
        order_id = await _paid_order(setup)
        await _script(setup, "timeout_after_work")
        made = await _made(setup, order_id, 2)
        async with await connect(setup.url) as conn, transaction(conn):
            await conn.execute(
                "UPDATE refund_request SET state = 'sent', sends = 1,"
                " outcome = 'needs_person'"
            )
            await conn.execute("UPDATE refund SET state = 'needs_person'")
        assert await _again(setup, made.refund_id) == TriedAgain(2)
        await drain(setup)
        # Try 2's answer was lost, and what the PSP shows is one refund: it counts
        # on the older try, and the refund is paid.
        first, second = await _tries(setup)
        assert await _at_the_psp(setup) == 1
        assert first.outcome == RefundState.SUCCEEDED
        assert second.provider_refund_id is None
        assert second.state == RefundState.SUCCEEDED
        assert await _balance(setup, "refund_payable") == 0

    asyncio.run(with_setup(database_url, UNKEYED, body))


def test_a_refund_that_never_reached_the_psp_is_sent_again(database_url: str) -> None:
    async def body(setup: Setup) -> None:
        order_id = await _paid_order(setup)
        await _made(setup, order_id, 2)
        setup.wired.network.refuse_next = 1
        await drain(setup)
        (tried,) = await _tries(setup)
        assert (tried.outcome, tried.sends) == (RefundState.SUCCEEDED, 2)
        assert await _at_the_psp(setup) == 1

    asyncio.run(with_setup(database_url, UNKEYED, body))


def test_a_refund_the_psp_refuses_fails_and_is_still_owed(database_url: str) -> None:
    async def body(setup: Setup) -> None:
        order_id = await _paid_order(setup)
        (attempt,) = await attempts_of(setup)
        # Somebody refunded it on the PSP's own dashboard first.
        told = await setup.wired.control.post(
            f"{setup.shop.account.base_url}/payments/{attempt.provider_payment_id}"
            "/dashboard-refund",
            json={"amount_minor": attempt.amount.amount_minor},
        )
        assert told.status_code in (200, 201), told.text
        made = await _made(setup, order_id, 2)
        await drain(setup)
        (refused,) = await _tries(setup)
        assert refused.state == RefundState.FAILED
        assert refused.provider_refund_id is None
        assert await _balance(setup, "refund_payable") == -made.amount.amount_minor

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body))


# --- news that comes out of turn --------------------------------------------------


async def _hear(
    setup: Setup,
    refund: RefundMade,
    theirs: str,
    kind: RefundEventKind,
    amount: Money | None = None,
) -> None:
    """An event of ours, as if decoded from a page we have."""
    told = amount or refund.amount
    async with await connect(setup.url) as conn, transaction(conn):
        inbox_id = await one_value(
            conn, "SELECT id FROM psp_inbox ORDER BY id LIMIT 1", {}, uuid.UUID
        )
        await apply_event(
            conn,
            await lock_refund(conn, refund.refund_id),
            RefundEventReceivedV1(
                refund_id=refund.refund_id,
                vendor_event_id=PspEventId(f"evt-{theirs}-{kind}"),
                provider_refund_id=PspRefundId(theirs),
                kind=kind,
                amount_minor=told.amount_minor,
                currency=told.currency,
                failure=None,
                occurred_at=setup.clock[0],
                inbox_id=PspInboxId(inbox_id),
            ),
            setup.clock[0],
            setup.rng,
        )


async def _lost_at_the_psp(setup: Setup) -> RefundMade:
    order_id = await _paid_order(setup)
    await _script(setup, "fail_500")
    made = await _made(setup, order_id, 2)
    await drain(setup)
    (lost,) = await _tries(setup)
    assert lost.state == RefundState.NEEDS_PERSON
    return made


def test_late_news_of_a_lost_try_settles_it_and_a_second_refund_is_a_person_s(
    database_url: str,
) -> None:
    async def body(setup: Setup) -> None:
        made = await _lost_at_the_psp(setup)
        unmatched = "SELECT count(*) FROM psp_event_unmatched"
        await _hear(setup, made, "theirs", RefundEventKind.SUCCEEDED)
        (paid,) = await _tries(setup)
        assert paid.state == RefundState.SUCCEEDED
        assert await _balance(setup, "refund_payable") == 0
        assert await count_rows(setup.url, unmatched) == 0
        await _hear(setup, made, "never-asked", RefundEventKind.SUCCEEDED)
        assert await _tries(setup) == [paid]
        assert await _balance(setup, "refund_payable") == 0
        assert await count_rows(setup.url, unmatched) == 1

    asyncio.run(with_setup(database_url, UNKEYED, body))


def test_another_amount_than_ours_is_a_person_s_and_books_nothing(
    database_url: str,
) -> None:
    async def body(setup: Setup) -> None:
        made = await _lost_at_the_psp(setup)
        less = Money(made.amount.amount_minor - 1, made.amount.currency)
        await _hear(setup, made, "theirs", RefundEventKind.SUCCEEDED, less)
        (tried,) = await _tries(setup)
        assert tried.state == RefundState.NEEDS_PERSON
        assert await _balance(setup, "refund_payable") == -made.amount.amount_minor

    asyncio.run(with_setup(database_url, UNKEYED, body))


def test_an_older_try_that_paid_holds_the_newer_back_until_its_money_returns(
    database_url: str,
) -> None:
    async def body(setup: Setup) -> None:
        made = await _lost_at_the_psp(setup)
        assert await _again(setup, made.refund_id) == TriedAgain(2)
        await _hear(setup, made, "theirs", RefundEventKind.SUCCEEDED)
        await drain(setup)
        assert await _at_the_psp(setup) == 0, "the buyer was paid by the first"
        assert (await _tries(setup))[-1].sends == 0

        await _hear(setup, made, "theirs", RefundEventKind.FAILED)
        await drain(setup)
        assert await _at_the_psp(setup) == 1
        first, second = await _tries(setup)
        assert (first.outcome, second.outcome) == (
            RefundState.FAILED,
            RefundState.SUCCEEDED,
        )
        assert await _balance(setup, "refund_payable") == 0

    asyncio.run(with_setup(database_url, UNKEYED, body))


# --- what is refused, and who bears it ------------------------------------------------


def test_what_cannot_be_refunded_is_refused_before_anything_is_written(
    database_url: str,
) -> None:
    async def body(setup: Setup) -> None:
        order_id = await _paid_order(setup)
        for quantity, line, reason in (
            (1, 1, "unknown_line"),
            (1, -1, "unknown_line"),
            (0, 0, "no_units"),
            (-1, 0, "no_units"),
            (3, 0, "more_than_left"),
        ):
            refused = await _ask(setup, order_id, quantity, line=line)
            assert isinstance(refused, NotRefundable), refused
            assert refused.reason == reason
        whole = await _ask(setup, order_id, 1, RefundReason.CANCELLED)
        assert whole == NotRefundable("not_everything")
        assert await count_rows(setup.url, "SELECT count(*) FROM refund") == 0

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body))


def test_an_account_that_gives_no_parts_back_says_so_before_the_psp_does(
    database_url: str,
) -> None:
    async def body(setup: Setup) -> None:
        order_id = await _paid_order(setup)
        assert await _ask(setup, order_id, 1) == NotRefundable("whole_only")
        await _made(setup, order_id, 2)
        await drain(setup)
        (tried,) = await _tries(setup)
        assert tried.state == RefundState.SUCCEEDED

    whole_only = replace(FAT_SALE_KEYED, partial_refunds=False)
    asyncio.run(with_setup(database_url, whole_only, body))


def test_a_withdrawal_is_the_merchant_s_in_its_own_currency(database_url: str) -> None:
    async def body(setup: Setup) -> None:
        order_id = await _paid_order(setup)
        assert await _balance(setup, "merchant_payable", Currency.USD) == -4000
        await _made(setup, order_id, 1)
        once = await _balance(setup, "merchant_payable", Currency.USD)
        await _made(setup, order_id, 1)
        # Its price back in full, and on top our fees, shipping and the border's
        # charges, which it bears.
        assert -4000 < once
        assert await _balance(setup, "merchant_payable", Currency.USD) > 0
        assert await _balance(setup, "merchant_payable") == 0
        assert await _balance(setup, "refund_borne") == 0
        assert await _balance(setup, "fx_fee_collected") == 0
        assert await _balance(setup, "shipping_payable") < 0

    asyncio.run(
        with_setup(database_url, FAT_SALE_KEYED, body, price=Money(2000, Currency.USD))
    )


def test_a_lost_parcel_is_ours_and_a_cancelled_one_never_shipped(
    database_url: str,
) -> None:
    async def body(setup: Setup) -> None:
        order_id = await _paid_order(setup)
        owed = await _balance(setup, "merchant_payable")
        lost = await _made(setup, order_id, 1, RefundReason.LOST)
        assert await _balance(setup, "merchant_payable") == owed
        borne = await _balance(setup, "refund_borne")
        assert 0 < borne <= lost.amount.amount_minor
        # What is left goes back whole, with the shipping we now owe no carrier.
        assert await _balance(setup, "shipping_payable") < 0
        await _made(setup, order_id, 1, RefundReason.CANCELLED)
        assert await _balance(setup, "shipping_payable") == 0
        assert await _balance(setup, "refund_borne") == borne
        assert await _balance(setup, "tax_payable") == 0

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body))


def test_each_line_gives_back_its_own_units(database_url: str) -> None:
    async def body(setup: Setup) -> None:
        order_id = await _paid_order(setup)
        (attempt,) = await attempts_of(setup)
        total = 0
        for line, quantity in ((1, 2), (0, 1), (2, 1), (0, 1), (2, 1)):
            made = await _ask(setup, order_id, quantity, line=line)
            assert isinstance(made, RefundMade), made
            total += made.amount.amount_minor
            if line == 1:
                more = await _ask(setup, order_id, 1, line=1)
                assert more == NotRefundable("more_than_left")
        assert total == attempt.amount.amount_minor
        await drain(setup)
        assert await _balance(setup, "refund_payable") == 0
        assert await _balance(setup, "psp_clearing") == 0

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body, line_count=3))


def test_two_refunds_at_once_never_give_a_unit_back_twice(database_url: str) -> None:
    async def body(setup: Setup) -> None:
        order_id = await _paid_order(setup)
        answers: list[RefundMade | NotRefundable] = []

        async def ask_all(conn: Connection) -> None:
            order = await lock_order(conn, order_id)
            assert order is not None
            answers.append(
                await request_refund(
                    conn,
                    order,
                    RefundReason.WITHDRAWAL,
                    [RefundUnits(0, 2)],
                    ACTOR,
                    setup.clock[0],
                    setup.rng,
                )
            )

        await second_waits(setup.url, ask_all, ask_all)
        assert isinstance(answers[0], RefundMade), answers
        assert answers[1] == NotRefundable("more_than_left")
        await drain(setup)
        assert await _at_the_psp(setup) == 1

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body))


# --- a capture that makes no order --------------------------------------------------


async def _decline(setup: Setup) -> None:
    await pay_on_page(setup)
    await drain(setup)
    await release(setup, (await attempts_of(setup))[-1], "declined")
    await drain(setup)


async def _check_second_capture(setup: Setup) -> None:
    async with await connect(setup.url) as conn:
        attempt = await read_attempt(conn, (await attempts_of(setup))[0].id)
        kept = await one_value(
            conn,
            "SELECT count(*) FROM refund WHERE order_id IS NULL AND bearer IS NULL"
            " AND reason = 'second_capture' AND attempt_id = %(attempt)s",
            {"attempt": None if attempt is None else attempt.id},
            int,
        )
    assert attempt is not None and attempt.state == AttemptState.CAPTURED_AGAIN
    assert kept == 1
    (tried,) = await _tries(setup)
    assert tried.state == RefundState.SUCCEEDED
    assert await _balance(setup, "refund_payable") == 0


def test_money_taken_on_an_ended_payment_goes_back_by_itself(database_url: str) -> None:
    async def body(setup: Setup) -> None:
        await _decline(setup)
        await pay_after_a_decline(setup)
        await _check_second_capture(setup)
        assert await count_rows(setup.url, "SELECT count(*) FROM order_") == 0
        assert await _balance(setup, "psp_clearing") == 0
        assert await session_state(setup) == "quoted"
        page = await setup.wired.control.get(setup.page)
        assert "We are refunding it in full." in words(page.text)

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body))


def test_a_second_capture_beside_the_order_s_own_goes_back(database_url: str) -> None:
    async def body(setup: Setup) -> None:
        await _decline(setup)
        await _paid_order(setup)
        await pay_after_a_decline(setup)
        await _check_second_capture(setup)
        assert await count_rows(setup.url, "SELECT count(*) FROM order_") == 1
        (_, own) = await attempts_of(setup)
        assert await _balance(setup, "psp_clearing") == own.amount.amount_minor

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body))

"""Credit notes (docs/design-refunds.md §6), on a real database: one per refund of an
order, whichever of the refund and the invoice was there first."""

import asyncio
from dataclasses import dataclass, replace

from postgresql_kit.rows import fetch_all

from mor.db.connect import Connection, connect
from mor.invoices.credit_notes import issue_credit_notes
from mor.invoices.store import issue_invoice
from mor.orders.store import lock_order
from mor.refunds.records import RefundReason, RefundState
from mor.refunds.requests import RefundUnits, TriedAgain, request_refund
from tests.helpers import count_rows
from tests.payments.support import (
    ACTOR,
    FAT_SALE_KEYED,
    Setup,
    approve_at_the_psp,
    attempts_of,
    drain,
    drain_all_but_invoices,
    pay_after_a_decline,
    pay_on_page,
    release,
    with_setup,
)
from tests.races import second_waits
from tests.refunds.support import (
    again,
    end_at_the_psp,
    made_refund,
    only_order,
    paid_order,
    tries_seen,
)


NOTES = "SELECT count(*) FROM credit_note"


@dataclass(frozen=True, kw_only=True)
class _Note:
    number_text: str
    refund_number: int
    invoice: str
    total_minor: int
    refunded: int
    in_lines: int


async def _notes(setup: Setup) -> list[_Note]:
    async with await connect(setup.url) as conn:
        return await fetch_all(
            conn,
            """
            SELECT n.number_text, r.number AS refund_number, i.number_text AS invoice,
                   n.total_minor, r.amount_minor AS refunded,
                   (SELECT sum(l.amount_minor)::bigint FROM credit_note_line l
                    WHERE l.credit_note_id = n.id) AS in_lines
            FROM credit_note n JOIN refund r ON r.id = n.refund_id
            JOIN invoice i ON i.id = n.invoice_id AND i.order_id = r.order_id
            ORDER BY n.number, n.id, r.id, i.id
            """,
            {},
            _Note,
        )


@dataclass(frozen=True, kw_only=True)
class _Summed:
    section: str
    description: str
    rule_text: str | None
    quantity: int | None
    amount_minor: int


async def _invoiced(setup: Setup) -> list[_Summed]:
    async with await connect(setup.url) as conn:
        return await fetch_all(
            conn,
            """
            SELECT section::text AS section, description, rule_text,
                   sum(quantity)::int AS quantity,
                   sum(amount_minor)::bigint AS amount_minor
            FROM invoice_line WHERE amount_minor <> 0
            GROUP BY section, description, rule_text
            ORDER BY section, description, rule_text
            """,
            {},
            _Summed,
        )


async def _credited(setup: Setup) -> list[_Summed]:
    async with await connect(setup.url) as conn:
        return await fetch_all(
            conn,
            """
            SELECT section::text AS section, description, rule_text,
                   sum(quantity)::int AS quantity,
                   sum(amount_minor)::bigint AS amount_minor
            FROM credit_note_line
            GROUP BY section, description, rule_text
            ORDER BY section, description, rule_text
            """,
            {},
            _Summed,
        )


def test_each_refund_gets_the_next_note_and_together_they_undo_the_invoice(
    database_url: str,
) -> None:
    async def body(setup: Setup) -> None:
        order_id = await paid_order(setup)
        await made_refund(setup, order_id, 1)
        await drain(setup)
        await made_refund(setup, order_id, 1)
        await drain(setup)
        notes = await _notes(setup)
        assert [note.number_text for note in notes] == [
            "CN-2043-000001",
            "CN-2043-000002",
        ]
        assert [note.refund_number for note in notes] == [1, 2]
        for note in notes:
            assert note.total_minor == note.refunded == note.in_lines
            assert note.invoice == "INV-2043-000001"
        assert await _credited(setup) == await _invoiced(setup)

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body))


def test_a_refund_asked_for_before_the_invoice_is_noted_once_it_is_there(
    database_url: str,
) -> None:
    async def body(setup: Setup) -> None:
        await approve_at_the_psp(setup)
        await drain_all_but_invoices(setup)
        order_id = await only_order(setup)
        await made_refund(setup, order_id, 1)
        await made_refund(setup, order_id, 1)
        await drain_all_but_invoices(setup)
        assert await count_rows(setup.url, NOTES) == 0
        await drain(setup)
        assert [note.refund_number for note in await _notes(setup)] == [1, 2]

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body))


def test_an_invoice_and_a_refund_at_once_still_leave_one_note(
    database_url: str,
) -> None:
    async def body(setup: Setup) -> None:
        await approve_at_the_psp(setup)
        await drain_all_but_invoices(setup)
        order_id = await only_order(setup)

        async def invoice(conn: Connection) -> None:
            order = await lock_order(conn, order_id)
            assert order is not None
            await issue_invoice(conn, order, setup.clock[0], setup.rng)

        async def refund(conn: Connection) -> None:
            order = await lock_order(conn, order_id)
            assert order is not None
            await request_refund(
                conn,
                order,
                RefundReason.WITHDRAWAL,
                [RefundUnits(0, 2)],
                ACTOR,
                setup.clock[0],
                setup.rng,
            )

        async def note(conn: Connection) -> None:
            order = await lock_order(conn, order_id)
            assert order is not None
            await issue_credit_notes(conn, order, setup.clock[0], setup.rng)

        await second_waits(setup.url, invoice, refund)
        # Each one's fact runs the note.
        await second_waits(setup.url, note, note)
        await drain(setup)
        assert len(await _notes(setup)) == 1

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body))


def test_a_payout_that_failed_and_its_next_try_keep_the_one_note(
    database_url: str,
) -> None:
    async def body(setup: Setup) -> None:
        order_id = await paid_order(setup)
        made = await made_refund(setup, order_id, 2)
        await drain(setup, rounds=3)
        assert await count_rows(setup.url, NOTES) == 1, "before the buyer has it"
        (pending,) = await tries_seen(setup)
        await end_at_the_psp(setup, pending, "failed")
        await drain(setup)
        assert (await tries_seen(setup))[0].state == RefundState.FAILED
        assert await again(setup, made.refund_id) == TriedAgain(2)
        await drain(setup, rounds=3)
        assert await count_rows(setup.url, NOTES) == 1

    asyncio.run(
        with_setup(database_url, replace(FAT_SALE_KEYED, refunds="pending"), body)
    )


def test_money_taken_without_an_order_gets_no_note(database_url: str) -> None:
    async def body(setup: Setup) -> None:
        await pay_on_page(setup)
        await drain(setup)
        await release(setup, (await attempts_of(setup))[-1], "declined")
        await drain(setup)
        await pay_after_a_decline(setup)
        assert await count_rows(setup.url, "SELECT count(*) FROM refund") == 1
        assert await count_rows(setup.url, NOTES) == 0

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body))

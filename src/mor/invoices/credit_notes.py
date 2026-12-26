"""Issuing credit notes (docs/design-refunds.md §6).

    refund_requested | invoice_issued ─▶ credit_note_issue (local): lock the order;
        without its invoice, nothing yet; else, for each of its refunds without a
        note, lock the series row, take its next number, insert the note and its
        lines, and credit_note_issued

Issued on the request, as the money is owed from then: a payout that fails does not
undo it. Locks are taken order first, then series, as for an invoice. No ledger
entry: the request booked the refund.
"""

import random
import uuid
from dataclasses import dataclass
from datetime import datetime

from messaging_kit.outcome import Applied, ConsumerOutcome, Stale
from postgresql_kit.rows import fetch_all, maybe_value

from mor.audit import Actor, ActorKind
from mor.checkout.quotes import MadeQuote, read_made_quote
from mor.checkout.records import SoldLine
from mor.checkout.sessions import session_by_id
from mor.db.connect import Connection
from mor.entity import ENTITY
from mor.ids import (
    ActorId,
    CreditNoteId,
    InvoiceId,
    OrderId,
    RefundId,
    new_uuid7,
)
from mor.invoices.credit_lines import credit_lines
from mor.invoices.numbering import CREDIT_SERIES, SERIES, number_text
from mor.invoices.records import CreditNote, InvoiceLine
from mor.invoices.store import take_number
from mor.messaging.facts import CreditNoteIssuedV1
from mor.messaging.store import append_fact
from mor.money.currency import Currency
from mor.orders.store import LockedOrder
from mor.refunds.store import parts_of


ACTOR = Actor(ActorKind.SYSTEM, ActorId("credit_note_issue"))


@dataclass(frozen=True)
class _Owed:
    id: RefundId
    amount_minor: int
    currency: Currency


async def _issue(
    conn: Connection,
    order: LockedOrder,
    invoice_id: InvoiceId,
    quote: MadeQuote,
    sold: tuple[SoldLine, ...],
    refund: _Owed,
    now: datetime,
    rng: random.Random,
) -> None:
    lines = credit_lines(quote, order.option_no, sold, await parts_of(conn, refund.id))
    total = 0
    for line in lines:
        total += line.amount_minor
    assert total == refund.amount_minor, (refund, total)
    series = SERIES[CREDIT_SERIES[ENTITY.code]]
    number = await take_number(conn, series)
    credit_note_id = CreditNoteId(new_uuid7(now, rng))
    await conn.execute(
        """
        INSERT INTO credit_note
          (id, refund_id, invoice_id, series, number, number_text, issued_at,
           currency, total_minor)
        VALUES (%(id)s, %(refund_id)s, %(invoice_id)s, %(series)s, %(number)s,
                %(number_text)s, %(issued_at)s, %(currency)s, %(total_minor)s)
        """,
        {
            "id": credit_note_id,
            "refund_id": refund.id,
            "invoice_id": invoice_id,
            "series": series.code,
            "number": number,
            "number_text": number_text(series, number, now),
            "issued_at": now,
            "currency": refund.currency,
            "total_minor": total,
        },
    )
    for line_no, line in enumerate(lines):
        await conn.execute(
            """
            INSERT INTO credit_note_line
              (credit_note_id, line_no, section, description, quantity,
               amount_minor, rule_text, source)
            VALUES (%(credit_note_id)s, %(line_no)s, %(section)s, %(description)s,
                    %(quantity)s, %(amount_minor)s, %(rule_text)s, %(source)s)
            """,
            {
                "credit_note_id": credit_note_id,
                "line_no": line_no,
                "section": line.section,
                "description": line.description,
                "quantity": line.quantity,
                "amount_minor": line.amount_minor,
                "rule_text": line.rule_text,
                "source": line.source,
            },
        )
    await append_fact(
        conn,
        CreditNoteIssuedV1(
            credit_note_id=credit_note_id,
            refund_id=refund.id,
            order_id=order.id,
            merchant_id=order.merchant_id,
        ),
        ACTOR,
        now,
        rng,
    )


async def issue_credit_notes(
    conn: Connection, order: LockedOrder, now: datetime, rng: random.Random
) -> ConsumerOutcome:
    """Consumer `credit_note_issue`, the order locked. An invoice and a refund are
    each written under that lock and run this after, so the later one sees both."""
    invoice_id = await maybe_value(
        conn,
        "SELECT id FROM invoice WHERE order_id = %(order)s",
        {"order": order.id},
        uuid.UUID,
    )
    if invoice_id is None:
        return Stale()
    owed = await fetch_all(
        conn,
        """
        SELECT r.id, r.amount_minor, r.currency FROM refund r
        WHERE r.order_id = %(order)s
          AND NOT EXISTS (SELECT 1 FROM credit_note n WHERE n.refund_id = r.id)
        ORDER BY r.number, r.id
        """,
        {"order": order.id},
        _Owed,
    )
    if not owed:
        return Stale()
    quote = await read_made_quote(conn, order.quote_id)
    session = await session_by_id(conn, order.session_id)
    assert session is not None, order.id
    for refund in owed:
        await _issue(
            conn, order, InvoiceId(invoice_id), quote, session.lines, refund, now, rng
        )
    return Applied()


@dataclass(frozen=True, kw_only=True)
class _NoteRow:
    id: CreditNoteId
    number_text: str
    issued_at: datetime
    currency: Currency
    total_minor: int


async def credit_note_of_order(
    conn: Connection, order_id: OrderId, wanted: str
) -> CreditNote | None:
    """The order's credit note with the printed number `wanted`."""
    notes = await fetch_all(
        conn,
        """
        SELECT n.id, n.number_text, n.issued_at, n.currency, n.total_minor
        FROM credit_note n JOIN invoice i ON i.id = n.invoice_id
        WHERE i.order_id = %(order)s ORDER BY n.id
        """,
        {"order": order_id},
        _NoteRow,
    )
    for note in notes:
        if note.number_text != wanted:
            continue
        lines = await fetch_all(
            conn,
            """
            SELECT section, description, quantity, amount_minor, rule_text, source
            FROM credit_note_line WHERE credit_note_id = %(note)s ORDER BY line_no
            """,
            {"note": note.id},
            InvoiceLine,
        )
        return CreditNote(
            id=note.id,
            number_text=note.number_text,
            issued_at=note.issued_at,
            currency=note.currency,
            total_minor=note.total_minor,
            lines=tuple(lines),
        )
    return None

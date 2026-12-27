"""A dispute's lines in the settlement (docs/design-disputes.md §3): what its bank took,
and what came back. The dispute's own steps book that money (`mor.disputes`); a line
books only the PSP's fee for it, once we heard that the money moved.

    settlement_line_book ← settlement_line_received, dispute_funds_moved: under the
        attempt's lock, every dispute line of the attempt not settled yet
"""

import random
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from fractions import Fraction
from typing import Literal

from messaging_kit.outcome import Applied, ConsumerOutcome, Stale
from postgresql_kit.rows import one_row
from psycopg.rows import class_row

from mor.db.connect import Connection
from mor.disputes.store import DisputeNews, events_of, lock_dispute
from mor.ids import PaymentAttemptId, PspDisputeId
from mor.ledger.store import record_entry
from mor.messaging.facts import DisputeEventsWantedV1
from mor.messaging.store import append_fact
from mor.money.amount import Money
from mor.payments.attempts import LockedAttempt
from mor.psp.port import DisputeEventKind, LineType
from mor.settlement.entries import line_entry
from mor.settlement.records import ExceptionKind, LineState
from mor.settlement.store import (
    LINE_BOOKER,
    LINE_COLUMNS,
    LockedLine,
    record_exception,
    set_line_state,
)


type DisputeLineType = Literal[LineType.DISPUTE, LineType.DISPUTE_RETURNED]
type FundsKind = Literal[DisputeEventKind.FUNDS_TAKEN, DisputeEventKind.FUNDS_RETURNED]


@dataclass(frozen=True)
class _Moved:
    """What the line says: the money it moved, without its sign."""

    kind: FundsKind
    amount: Fraction


def _moved(line: LockedLine) -> _Moved:
    gross = Fraction(line.gross_numerator, line.gross_denominator)
    match line.type:
        case LineType.DISPUTE:
            return _Moved(DisputeEventKind.FUNDS_TAKEN, -gross)
        case LineType.DISPUTE_RETURNED:
            return _Moved(DisputeEventKind.FUNDS_RETURNED, gross)
        case (
            LineType.CAPTURE
            | LineType.REFUND
            | LineType.REFUND_RETURNED
            | LineType.UNKNOWN
            | LineType.BALANCE_TRANSFER
        ):
            raise AssertionError(f"a {line.type} line is no dispute's")  # the query


type Standing = Literal["book", "wait", "amount_differs"]


@dataclass(frozen=True)
class Booked:
    """The dispute's lines of one type booked before: all, and those of one amount."""

    lines: int
    alike: int


def line_standing(
    events: Sequence[DisputeNews], kind: FundsKind, amount: Fraction, booked: Booked
) -> Standing:
    """A dispute's money can move more than once, a line each time: the line is of a
    move that no line was booked for yet."""
    moves = 0
    alike = 0
    for event in events:
        if event.kind == kind:
            moves += 1
            if event.amount_minor == amount:
                alike += 1
    if alike > booked.alike:
        return "book"
    if moves > booked.lines:
        return "amount_differs"
    return "wait"


async def _booked(conn: Connection, line: LockedLine, theirs: PspDisputeId) -> Booked:
    return await one_row(
        conn,
        """
        SELECT count(*) AS lines,
               count(*) FILTER (WHERE gross_numerator = %(numerator)s
                                AND gross_denominator = %(denominator)s) AS alike
        FROM settlement_line
        WHERE account_id = %(account)s AND provider_dispute_id = %(theirs)s
          AND type = %(type)s AND state = 'booked'
        """,
        {
            "numerator": line.gross_numerator,
            "denominator": line.gross_denominator,
            "account": line.account_id,
            "theirs": theirs,
            "type": line.type,
        },
        Booked,
    )


async def _settle(
    conn: Connection,
    attempt: LockedAttempt,
    line: LockedLine,
    now: datetime,
    rng: random.Random,
) -> None:
    theirs = line.provider_dispute_id
    assert theirs is not None, line.id  # the table's CHECK
    dispute = await lock_dispute(conn, line.account_id, theirs)
    if line.provider_payment_id != attempt.provider_payment_id or (
        dispute is not None and dispute.attempt_id != attempt.id
    ):
        await record_exception(
            conn,
            line,
            ExceptionKind.UNKNOWN_REFERENCE,
            f"dispute {theirs} of payment {line.provider_payment_id!r} is not one of"
            f" attempt {attempt.id} ({attempt.provider_payment_id!r})",
            now,
            rng,
        )
        return
    currency = attempt.amount.currency
    if line.currency != currency:
        await record_exception(
            conn,
            line,
            ExceptionKind.CURRENCY_DIFFERS,
            f"line in {line.currency}, dispute in {currency}",
            now,
            rng,
        )
        return
    moved = _moved(line)
    events: list[DisputeNews] = []
    if dispute is not None:
        events = await events_of(conn, dispute.id)
    booked = await _booked(conn, line, theirs)
    match line_standing(events, moved.kind, moved.amount, booked):
        case "wait":
            # Settlement got ahead of the dispute's news, or says what no poll or
            # webhook did: ask for it, once.
            if line.state != LineState.WAITING:
                await set_line_state(conn, line.id, LineState.WAITING, now)
                wanted = DisputeEventsWantedV1(
                    psp_account_id=line.account_id, provider_dispute_id=theirs
                )
                await append_fact(conn, wanted, LINE_BOOKER, now, rng)
        case "amount_differs":
            await record_exception(
                conn,
                line,
                ExceptionKind.AMOUNT_DIFFERS,
                f"dispute {theirs} moved no {moved.amount} {currency} minor",
                now,
                rng,
            )
        case "book":
            entry = line_entry(
                line.account_id,
                line.vendor_line_id,
                Money(0, currency),  # the buyer paid for no dispute's fee
                Money(line.fee_minor, currency),
                line.settled_at,
                LINE_BOOKER,
                now,
                rng,
            )
            if entry is not None:
                await record_entry(conn, entry)
            await set_line_state(conn, line.id, LineState.BOOKED, now)


async def _lock_pending_lines(
    conn: Connection, attempt_id: PaymentAttemptId
) -> list[LockedLine]:
    """In the order `mor.settlement.store` takes an attempt's, and for its reason."""
    async with conn.cursor(row_factory=class_row(LockedLine)) as cur:
        await cur.execute(
            f"""
            SELECT {LINE_COLUMNS}
            FROM settlement_line l
            WHERE l.attempt_id = %(attempt)s
              AND l.type IN ('dispute', 'dispute_returned')
              AND l.state IN ('received', 'waiting')
            ORDER BY l.settled_at, l.vendor_line_id, l.account_id FOR UPDATE OF l
            """,
            {"attempt": attempt_id},
        )
        return await cur.fetchall()


async def settle_dispute_lines(
    conn: Connection, attempt: LockedAttempt, now: datetime, rng: random.Random
) -> ConsumerOutcome:
    """Consumer `settlement_line_book`, the attempt locked; it locks the lines."""
    lines = await _lock_pending_lines(conn, attempt.id)
    if not lines:
        return Stale()
    for line in lines:
        await _settle(conn, attempt, line, now, rng)
    return Applied()

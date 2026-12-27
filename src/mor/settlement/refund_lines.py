"""A refund's lines in the settlement (docs/design-refunds.md §5): what a try took,
and what came back of it. The refund's own steps book that money
(`mor.refunds.store.settle_try`); a line books only the PSP's fee for it, once the
try stands as the line says.

    settlement_line_book ← settlement_line_received, refund_try_ended: under the
        refund's lock, every line of the refund not settled yet
"""

import random
from dataclasses import dataclass
from datetime import datetime
from fractions import Fraction
from typing import Literal

from messaging_kit.outcome import Applied, ConsumerOutcome, Stale
from postgresql_kit.rows import maybe_value
from psycopg.rows import class_row

from mor.db.connect import Connection
from mor.ids import PspRefundId, RefundId
from mor.ledger.store import record_entry
from mor.messaging.facts import RefundEventsWantedV1
from mor.messaging.store import append_fact
from mor.money.amount import Money
from mor.payments.attempts import Attempt, read_attempt
from mor.psp.port import LineType
from mor.refunds.records import RefundState
from mor.refunds.store import LockedRefund, RefundTry, tries_of, try_named
from mor.settlement.entries import line_entry
from mor.settlement.records import ExceptionKind, LineState
from mor.settlement.store import (
    LINE_BOOKER,
    LINE_COLUMNS,
    LockedLine,
    record_exception,
    set_line_state,
)


type RefundLineType = Literal[LineType.REFUND, LineType.REFUND_RETURNED]


def _refund_line_type(line: LockedLine) -> RefundLineType:
    match line.type:
        case LineType.REFUND | LineType.REFUND_RETURNED:
            return line.type
        case (
            LineType.CAPTURE
            | LineType.DISPUTE
            | LineType.DISPUTE_RETURNED
            | LineType.UNKNOWN
            | LineType.BALANCE_TRANSFER
        ):
            raise AssertionError(
                f"a {line.type} line names a refund"
            )  # record_document


type Standing = Literal["book", "wait", "not_asked", "not_refunded"]


def line_standing(
    line_type: RefundLineType, tries: list[RefundTry], theirs: PspRefundId
) -> Standing:
    """What a line that names the PSP's refund `theirs` meets. A failed try is booked
    under both types: it paid and came back, whichever of the two we heard of."""
    tried = try_named(tries, theirs)
    if tried is None:
        for each in tries:
            if each.provider_refund_id is None and each.outcome in (
                RefundState.REQUESTED,
                RefundState.NEEDS_PERSON,
            ):
                return "wait"  # its answer was lost, or is on its way
        return "not_asked"
    match tried.outcome:
        case RefundState.FAILED:
            return "book"
        case RefundState.SUCCEEDED:
            match line_type:
                case LineType.REFUND:
                    return "book"
                case LineType.REFUND_RETURNED:
                    return "wait"  # that it came back is news to us
        case RefundState.REQUESTED | RefundState.PENDING:
            return "wait"
        case RefundState.NEEDS_PERSON:
            return "not_refunded"


@dataclass(frozen=True)
class _Misfit:
    kind: ExceptionKind
    detail: str


async def _misfit(
    conn: Connection,
    refund: LockedRefund,
    attempt: Attempt,
    line: LockedLine,
    line_type: RefundLineType,
) -> _Misfit | None:
    """Why the line cannot be this refund's, whatever its tries say."""
    if line.provider_payment_id != attempt.provider_payment_id:
        return _Misfit(
            ExceptionKind.UNKNOWN_REFERENCE,
            f"payment {line.provider_payment_id!r} is not the one refund {refund.id}"
            f" gives back ({attempt.provider_payment_id!r})",
        )
    if line.currency != refund.amount.currency:
        return _Misfit(
            ExceptionKind.CURRENCY_DIFFERS,
            f"line in {line.currency}, refund in {refund.amount.currency}",
        )
    gross = Fraction(line.gross_numerator, line.gross_denominator)
    match line_type:
        case LineType.REFUND:
            expected = -refund.amount.amount_minor
        case LineType.REFUND_RETURNED:
            expected = refund.amount.amount_minor
    if gross != expected:
        return _Misfit(
            ExceptionKind.AMOUNT_DIFFERS,
            f"gross {gross} {line.currency} minor, expected {expected}",
        )
    earlier = await maybe_value(
        conn,
        """
        SELECT vendor_line_id FROM settlement_line
        WHERE refund_id = %(refund)s AND provider_refund_id = %(theirs)s
          AND type = %(type)s AND state = 'booked'
        """,
        {
            "refund": refund.id,
            "theirs": line.provider_refund_id,
            "type": line.type,
        },
        str,
    )
    if earlier is not None:
        return _Misfit(
            ExceptionKind.SETTLED_TWICE,
            f"refund {line.provider_refund_id} was settled by line {earlier}",
        )
    return None


async def _settle(
    conn: Connection,
    refund: LockedRefund,
    attempt: Attempt,
    tries: list[RefundTry],
    line: LockedLine,
    now: datetime,
    rng: random.Random,
) -> None:
    theirs = line.provider_refund_id
    assert theirs is not None, line.id  # the table's CHECK
    line_type = _refund_line_type(line)
    misfit = await _misfit(conn, refund, attempt, line, line_type)
    if misfit is not None:
        await record_exception(conn, line, misfit.kind, misfit.detail, now, rng)
        return
    match line_standing(line_type, tries, theirs):
        case "wait":
            # Settlement got ahead of our books, or says what no poll or webhook
            # did: ask for the refund's news, once.
            if line.state != LineState.WAITING:
                await set_line_state(conn, line.id, LineState.WAITING, now)
                await append_fact(
                    conn,
                    RefundEventsWantedV1(
                        refund_id=refund.id, provider_refund_id=theirs
                    ),
                    LINE_BOOKER,
                    now,
                    rng,
                )
        case "not_asked":
            await record_exception(
                conn,
                line,
                ExceptionKind.UNKNOWN_REFERENCE,
                f"the PSP's refund {theirs} is no try of refund {refund.id}",
                now,
                rng,
            )
        case "not_refunded":
            await record_exception(
                conn,
                line,
                ExceptionKind.NOT_REFUNDED,
                f"the try that is {theirs} at the PSP waits for a person",
                now,
                rng,
            )
        case "book":
            currency = refund.amount.currency
            entry = line_entry(
                line.account_id,
                line.vendor_line_id,
                Money(0, currency),  # the buyer paid for no refund's fee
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
    conn: Connection, refund_id: RefundId
) -> list[LockedLine]:
    """In the order `mor.settlement.store` takes an attempt's, and for its reason."""
    async with conn.cursor(row_factory=class_row(LockedLine)) as cur:
        await cur.execute(
            f"""
            SELECT {LINE_COLUMNS}
            FROM settlement_line l
            WHERE l.refund_id = %(refund)s
              AND l.state IN ('received', 'waiting')
            ORDER BY l.settled_at, l.vendor_line_id, l.account_id FOR UPDATE OF l
            """,
            {"refund": refund_id},
        )
        return await cur.fetchall()


async def settle_refund_lines(
    conn: Connection, refund: LockedRefund, now: datetime, rng: random.Random
) -> ConsumerOutcome:
    """Consumer `settlement_line_book`, the refund locked; it locks the lines."""
    lines = await _lock_pending_lines(conn, refund.id)
    if not lines:
        return Stale()
    attempt = await read_attempt(conn, refund.attempt_id)
    assert attempt is not None, refund.id  # its foreign key
    tries = await tries_of(conn, refund.id)
    for line in lines:
        await _settle(conn, refund, attempt, tries, line, now, rng)
    return Applied()

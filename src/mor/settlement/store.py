"""Settlement in the database (docs/design-payments.md §7,
docs/design-payments.md §7): stored documents decoded into
payouts and lines, each once by the PSP's id and in any order; each line
booked against its capture; each payout booked on its way to our bank as
reported; each payout reconciled against whatever lines have arrived; what
does not fit kept for a person.

    psp_inbox_decode (per account) ─▶ record_document: a payout, lines or
        both; settlement_payout_reported per new payout,
        settlement_line_received per new line
    settlement_line_book (per line, and per attempt on order_paid or a
        payment's end): under the attempt's lock, every line of the attempt
        not settled yet, earliest first: book the fee, wait for the order,
        or record an exception
        A refund's lines are booked under the refund's lock, as each of its
        tries ends (`mor.settlement.refund_lines`), a dispute's under its
        attempt's, as its money moves (`mor.settlement.dispute_lines`)
    settlement_payout_book (per payout): its net as reported
    settlement_payout_reconcile (on a payout or any of its lines): under
        the payout's lock, its net against the lines arrived so far

Persistence functions take the connection first and never commit.
"""

import random
import uuid
from dataclasses import dataclass
from datetime import datetime
from fractions import Fraction

from messaging_kit.outcome import Applied, ConsumerOutcome, Stale
from postgresql_kit.rows import has_row, maybe_value, one_row, one_value
from psycopg.rows import class_row

from mor.audit import Actor, ActorKind
from mor.db.connect import Connection
from mor.ids import (
    ActorId,
    OrderId,
    PaymentAttemptId,
    PspAccountId,
    PspDisputeId,
    PspInboxId,
    PspLineId,
    PspPaymentId,
    PspPayoutId,
    PspRefundId,
    RefundId,
    SettlementLineId,
    SettlementPayoutId,
    new_uuid7,
)
from mor.ledger.account import AccountKind
from mor.ledger.store import record_entry
from mor.messaging.facts import (
    PaymentEventsWantedV1,
    SettlementLineReceivedV1,
    SettlementPayoutReportedV1,
)
from mor.messaging.store import append_fact
from mor.money.amount import Money
from mor.money.currency import Currency
from mor.orders.posting import capture_key
from mor.payments.attempts import Attempt, attempt_of_account
from mor.payments.transitions import OPEN_STATES, AttemptState
from mor.psp import registry
from mor.psp.port import LineType, PspAccount
from mor.psp.registry import SettlementInbound
from mor.refunds.store import refund_of_account
from mor.settlement.entries import (
    ROUNDING,
    AddedUp,
    LineAmounts,
    NetDiffers,
    check_net,
    line_entry,
    payout_entry,
    rounding_entry,
    to_minor,
)
from mor.settlement.records import ExceptionKind, LineState, Reconciliation
from mor.vendor_failures import UndecodableBody


DECODER = Actor(ActorKind.SYSTEM, ActorId("psp_inbox_decode"))
LINE_BOOKER = Actor(ActorKind.SYSTEM, ActorId("settlement_line_book"))
PAYOUT_BOOKER = Actor(ActorKind.SYSTEM, ActorId("settlement_payout_book"))
RECONCILER = Actor(ActorKind.SYSTEM, ActorId("settlement_payout_reconcile"))

ENDED_OTHERWISE = (
    AttemptState.DECLINED,
    AttemptState.EXPIRED,
    AttemptState.CANCELLED,
    AttemptState.NEEDS_PERSON,
)


# --- decoding a stored report or page -------------------------------------------


async def record_document(
    conn: Connection,
    account: PspAccount,
    inbox_id: PspInboxId,
    mode: SettlementInbound,
    body: bytes,
    request_ref: str | None,
    now: datetime,
    rng: random.Random,
) -> UndecodableBody | None:
    """The payout and the lines a document holds, each inserted once by the
    PSP's own id, with a fact for each one new here. Nothing waits for
    another document: a line can come before its payout, and pages in any
    order. A document decoded twice adds nothing."""
    document = registry.decode_settlement(account, mode, body, request_ref)
    if isinstance(document, UndecodableBody):
        return document
    payout = document.payout
    if payout is not None:
        payout_id = await maybe_value(
            conn,
            """
            INSERT INTO settlement_payout
              (id, account_id, vendor_payout_id, currency, net_numerator,
               net_denominator, net_minor, paid_out_at, inbox_id, recorded_at,
               reconciliation, difference_numerator, difference_denominator,
               rounding_minor, rounding_entries)
            VALUES (%(id)s, %(account)s, %(vendor_payout_id)s, %(currency)s,
                    %(net_numerator)s, %(net_denominator)s, %(net_minor)s,
                    %(paid_out_at)s, %(inbox)s, %(now)s, %(reconciliation)s,
                    %(net_numerator)s, %(net_denominator)s, 0, 0)
            ON CONFLICT (account_id, vendor_payout_id) DO NOTHING
            RETURNING id
            """,
            {
                "id": new_uuid7(now, rng),
                "account": account.id,
                "vendor_payout_id": payout.vendor_payout_id,
                "currency": payout.currency.value,
                "net_numerator": payout.net.numerator,
                "net_denominator": payout.net.denominator,
                "net_minor": to_minor(payout.net),
                "paid_out_at": payout.paid_out_at,
                "inbox": inbox_id,
                "now": now,
                "reconciliation": Reconciliation.OPEN,
            },
            uuid.UUID,
        )
        if payout_id is not None:
            await append_fact(
                conn,
                SettlementPayoutReportedV1(
                    settlement_payout_id=SettlementPayoutId(payout_id),
                    psp_account_id=account.id,
                ),
                DECODER,
                now,
                rng,
            )
    for line in document.lines:
        # The attempt or refund a reference names never changes: kept from the
        # start, so an attempt's lines are booked in the order they were stored. A
        # dispute's reference is its payment's.
        attempt_id: PaymentAttemptId | None = None
        refund_id: RefundId | None = None
        match line.line_type:
            case LineType.CAPTURE:
                attempt_id = await attempt_of_account(conn, account.id, line.reference)
            case LineType.REFUND | LineType.REFUND_RETURNED:
                if line.provider_refund_id is not None:
                    refund_id = await refund_of_account(
                        conn, account.id, line.reference
                    )
            case LineType.DISPUTE | LineType.DISPUTE_RETURNED:
                if line.provider_dispute_id is not None:
                    attempt_id = await attempt_of_account(
                        conn, account.id, line.reference
                    )
            case LineType.BALANCE_TRANSFER | LineType.UNKNOWN:
                pass
        line_id = await maybe_value(
            conn,
            """
            INSERT INTO settlement_line
              (id, vendor_payout_id, account_id, vendor_line_id, type,
               vendor_type, provider_payment_id, our_reference, currency,
               gross_numerator, gross_denominator, gross_minor, fee_numerator,
               fee_denominator, fee_minor, rounding, attempt_id, refund_id,
               provider_refund_id, provider_dispute_id, state, settled_at,
               recorded_at, updated_at)
            VALUES (%(id)s, %(vendor_payout_id)s, %(account)s, %(vendor_line_id)s,
                    %(type)s, %(vendor_type)s, %(provider_payment_id)s,
                    %(our_reference)s, %(currency)s, %(gross_numerator)s,
                    %(gross_denominator)s, %(gross_minor)s, %(fee_numerator)s,
                    %(fee_denominator)s, %(fee_minor)s, %(rounding)s,
                    %(attempt)s, %(refund)s, %(provider_refund_id)s,
                    %(provider_dispute_id)s, %(state)s, %(settled_at)s, %(now)s,
                    %(now)s)
            ON CONFLICT (account_id, vendor_line_id) DO NOTHING
            RETURNING id
            """,
            {
                "id": new_uuid7(now, rng),
                "vendor_payout_id": line.vendor_payout_id,
                "account": account.id,
                "vendor_line_id": line.vendor_line_id,
                "type": line.line_type.value,
                "vendor_type": line.vendor_type,
                "provider_payment_id": line.provider_payment_id,
                "our_reference": line.reference,
                "currency": line.currency.value,
                "gross_numerator": line.gross.numerator,
                "gross_denominator": line.gross.denominator,
                "gross_minor": to_minor(line.gross),
                "fee_numerator": line.fee.numerator,
                "fee_denominator": line.fee.denominator,
                "fee_minor": to_minor(line.fee),
                "rounding": ROUNDING.value,
                "attempt": attempt_id,
                "refund": refund_id,
                "provider_refund_id": line.provider_refund_id,
                "provider_dispute_id": line.provider_dispute_id,
                "state": LineState.RECEIVED,
                "settled_at": line.settled_at,
                "now": now,
            },
            uuid.UUID,
        )
        if line_id is not None:
            await append_fact(
                conn,
                SettlementLineReceivedV1(
                    settlement_line_id=SettlementLineId(line_id),
                    psp_account_id=account.id,
                ),
                DECODER,
                now,
                rng,
            )
    return None


# --- booking a line ---------------------------------------------------------------


@dataclass(frozen=True, kw_only=True)
class LockedLine:
    id: SettlementLineId
    account_id: PspAccountId
    vendor_line_id: PspLineId
    type: LineType
    vendor_type: str
    provider_payment_id: PspPaymentId
    provider_refund_id: PspRefundId | None
    provider_dispute_id: PspDisputeId | None
    our_reference: str
    currency: Currency
    gross_numerator: int
    gross_denominator: int
    fee_minor: int
    state: LineState
    settled_at: datetime


LINE_COLUMNS = """
l.id, l.account_id, l.vendor_line_id, l.type, l.vendor_type,
l.provider_payment_id, l.provider_refund_id, l.provider_dispute_id,
l.our_reference, l.currency, l.gross_numerator, l.gross_denominator, l.fee_minor,
l.state, l.settled_at
"""


async def lock_line(conn: Connection, line_id: SettlementLineId) -> LockedLine:
    return await one_row(
        conn,
        f"""
        SELECT {LINE_COLUMNS}
        FROM settlement_line l
        WHERE l.id = %(line)s FOR UPDATE OF l
        """,
        {"line": line_id},
        LockedLine,
    )


async def _lock_pending_lines(
    conn: Connection, attempt_id: PaymentAttemptId
) -> list[LockedLine]:
    """An attempt's capture lines not settled yet, by the PSP's own facts (when it
    settled them, then its line ids): the same order whichever was stored
    first. Lines of one report share their moment, so there the id
    decides, and a PSP's ids need not sort by when they were made."""
    async with conn.cursor(row_factory=class_row(LockedLine)) as cur:
        await cur.execute(
            f"""
            SELECT {LINE_COLUMNS}
            FROM settlement_line l
            WHERE l.attempt_id = %(attempt)s AND l.type = 'capture'
              AND l.state IN ('received', 'waiting')
            ORDER BY l.settled_at, l.vendor_line_id, l.account_id FOR UPDATE OF l
            """,
            {"attempt": attempt_id},
        )
        return await cur.fetchall()


async def set_line_state(
    conn: Connection, line_id: SettlementLineId, state: LineState, now: datetime
) -> None:
    await conn.execute(
        "UPDATE settlement_line SET state = %(state)s, updated_at = %(now)s"
        " WHERE id = %(line)s",
        {"state": state, "now": now, "line": line_id},
    )


async def record_exception(
    conn: Connection,
    line: LockedLine,
    kind: ExceptionKind,
    detail: str,
    now: datetime,
    rng: random.Random,
) -> None:
    await conn.execute(
        """
        INSERT INTO settlement_exception
          (id, account_id, line_id, kind, detail, created_at)
        VALUES (%(id)s, %(account_id)s, %(line_id)s, %(kind)s, %(detail)s,
            %(created_at)s)
        ON CONFLICT (line_id) DO NOTHING
        """,
        {
            "id": new_uuid7(now, rng),
            "account_id": line.account_id,
            "line_id": line.id,
            "kind": kind,
            "detail": detail,
            "created_at": now,
        },
    )
    await set_line_state(conn, line.id, LineState.EXCEPTION, now)


async def _estimate(
    conn: Connection, attempt_id: PaymentAttemptId, currency: Currency
) -> Money:
    """The PSP fee the capture booked as collected: what was booked, not
    recomputed from the quote. Nothing for a capture without an order."""
    collected = await one_value(
        conn,
        """
        SELECT coalesce(sum(l.amount_minor), 0)::bigint
        FROM journal_line l JOIN journal_entry e ON e.id = l.entry_id
        WHERE e.idempotency_key = %(key)s AND l.account_kind = %(kind)s
          AND l.currency = %(currency)s
        """,
        {
            "key": capture_key(attempt_id),
            "kind": AccountKind.PSP_FEE_COLLECTED.value,
            "currency": currency.value,
        },
        int,
    )
    return Money(-collected, currency)  # collected is a credit


async def _settle(
    conn: Connection,
    line: LockedLine,
    attempt: Attempt,
    now: datetime,
    rng: random.Random,
) -> None:
    """One capture line against its attempt, both locked: book it, wait for
    the order, or record why not."""
    if line.provider_payment_id != attempt.provider_payment_id:
        await record_exception(
            conn,
            line,
            ExceptionKind.UNKNOWN_REFERENCE,
            f"payment {line.provider_payment_id!r} is not the PSP's id for"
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
            f"line in {line.currency}, payment in {currency.value}",
            now,
            rng,
        )
        return
    if attempt.state in ENDED_OTHERWISE:
        await record_exception(
            conn,
            line,
            ExceptionKind.NOT_CAPTURED,
            f"attempt {attempt.id} is {attempt.state.value}",
            now,
            rng,
        )
        return
    gross = Fraction(line.gross_numerator, line.gross_denominator)
    if gross != attempt.amount.amount_minor:
        await record_exception(
            conn,
            line,
            ExceptionKind.AMOUNT_DIFFERS,
            f"gross {gross} {currency.value} minor, captured"
            f" {attempt.amount.amount_minor}",
            now,
            rng,
        )
        return
    # One capture line of an attempt is booked at most: a second becomes
    # this exception.
    earlier = await maybe_value(
        conn,
        """
        SELECT vendor_line_id FROM settlement_line
        WHERE attempt_id = %(attempt)s AND type = 'capture' AND state = 'booked'
          AND id <> %(line)s
        """,
        {"attempt": attempt.id, "line": line.id},
        str,
    )
    if earlier is not None:
        await record_exception(
            conn,
            line,
            ExceptionKind.SETTLED_TWICE,
            f"attempt {attempt.id} was settled by line {earlier}",
            now,
            rng,
        )
        return
    # A capture that makes no order was booked as owed back
    # (docs/design-refunds.md §5): its line waits for nothing.
    booked = attempt.state == AttemptState.CAPTURED_AGAIN or await has_row(
        conn,
        "SELECT 1 FROM order_ WHERE attempt_id = %(attempt)s",
        {"attempt": attempt.id},
    )
    if not booked:
        # Settlement got ahead of our books. The order's making, or the
        # payment's end, books this line or turns it into an exception.
        if line.state != LineState.WAITING:
            await set_line_state(conn, line.id, LineState.WAITING, now)
            if attempt.state in OPEN_STATES:
                await append_fact(
                    conn,
                    PaymentEventsWantedV1(payment_attempt_id=attempt.id),
                    LINE_BOOKER,
                    now,
                    rng,
                )
        return
    estimate = await _estimate(conn, attempt.id, currency)
    entry = line_entry(
        line.account_id,
        line.vendor_line_id,
        estimate,
        Money(line.fee_minor, currency),
        line.settled_at,
        LINE_BOOKER,
        now,
        rng,
    )
    if entry is not None:
        await record_entry(conn, entry)
    await set_line_state(conn, line.id, LineState.BOOKED, now)


@dataclass(frozen=True, kw_only=True)
class _LineStateRow:
    attempt_id: PaymentAttemptId | None
    refund_id: RefundId | None
    provider_dispute_id: PspDisputeId | None
    state: LineState


@dataclass(frozen=True)
class AlreadyBooked:
    """The line moved past `received` already: nothing to book."""


@dataclass(frozen=True)
class PendingFor:
    """The line names its attempt: book it with the attempt's other
    pending lines, under the attempt's lock."""

    attempt_id: PaymentAttemptId


@dataclass(frozen=True)
class Unmatched:
    """The line names no attempt and no refund: book it alone, under its own
    lock."""


@dataclass(frozen=True)
class PendingRefund:
    """The line names its refund: book it with the refund's other pending
    lines, under the refund's lock."""

    refund_id: RefundId


@dataclass(frozen=True)
class PendingDispute:
    """The line is of a dispute of this attempt: book it with the others of the
    attempt's disputes, under the attempt's lock."""

    attempt_id: PaymentAttemptId


type LineBooking = (
    AlreadyBooked | PendingFor | PendingRefund | PendingDispute | Unmatched
)


async def line_booking(conn: Connection, line_id: SettlementLineId) -> LineBooking:
    """What booking a received line needs locked, for the table to lock it.
    Read without a lock: what a line names is set when it is stored and
    never updated, and its state only moves forward, which the locked step
    checks again."""
    found = await one_row(
        conn,
        "SELECT attempt_id, refund_id, provider_dispute_id, state FROM settlement_line"
        " WHERE id = %(line)s",
        {"line": line_id},
        _LineStateRow,
    )
    if found.state != LineState.RECEIVED:
        return AlreadyBooked()
    if found.attempt_id is not None and found.provider_dispute_id is not None:
        return PendingDispute(found.attempt_id)
    if found.attempt_id is not None:
        return PendingFor(found.attempt_id)
    if found.refund_id is not None:
        return PendingRefund(found.refund_id)
    return Unmatched()


async def order_attempt(conn: Connection, order_id: OrderId) -> PaymentAttemptId:
    """The order's attempt, which never changes."""
    found = await one_value(
        conn,
        "SELECT attempt_id FROM order_ WHERE id = %(order)s",
        {"order": order_id},
        uuid.UUID,
    )
    return PaymentAttemptId(found)


async def book_unmatched_line(
    conn: Connection, line: LockedLine, now: datetime, rng: random.Random
) -> ConsumerOutcome:
    """Consumer `settlement_line_book`, for a line that names no attempt and no
    refund, the line locked."""
    if line.state != LineState.RECEIVED:
        return Stale()
    match line.type:
        case LineType.BALANCE_TRANSFER:
            # Money moved between the PSP's batches: nothing to book, its
            # payout's reconciliation counts it.
            await set_line_state(conn, line.id, LineState.COUNTED, now)
        case LineType.UNKNOWN:
            await record_exception(
                conn,
                line,
                ExceptionKind.UNKNOWN_TYPE,
                f"a {line.vendor_type!r} line is not booked",
                now,
                rng,
            )
        case LineType.CAPTURE | LineType.DISPUTE | LineType.DISPUTE_RETURNED:
            # Its attempt was looked up when it was stored, and none had
            # its reference.
            await record_exception(
                conn,
                line,
                ExceptionKind.UNKNOWN_REFERENCE,
                f"no payment of this account has reference {line.our_reference!r}",
                now,
                rng,
            )
        case LineType.REFUND | LineType.REFUND_RETURNED:
            # One made on the PSP's own dashboard, for one.
            await record_exception(
                conn,
                line,
                ExceptionKind.UNKNOWN_REFERENCE,
                f"no refund of this account has reference {line.our_reference!r}",
                now,
                rng,
            )
    return Applied()


async def settle_pending(
    conn: Connection, attempt: Attempt, now: datetime, rng: random.Random
) -> ConsumerOutcome:
    """Every capture line of the attempt not settled yet, the earliest first, under
    the attempt's lock: whichever delivery comes first, a payment the PSP
    settled twice keeps its first line and the later one is the exception
    (found by the order fuzzer, 20-Nov-2026). Consumer
    `settlement_line_book`, the attempt locked; it locks the lines it
    books."""
    lines = await _lock_pending_lines(conn, attempt.id)
    if not lines:
        return Stale()
    for line in lines:
        await _settle(conn, line, attempt, now, rng)
    return Applied()


# --- booking and reconciling a payout -----------------------------------------


@dataclass(frozen=True, kw_only=True)
class LockedPayout:
    id: SettlementPayoutId
    account_id: PspAccountId
    vendor_payout_id: PspPayoutId
    currency: Currency
    net_numerator: int
    net_denominator: int
    paid_out_at: datetime
    booked_at: datetime | None
    rounding_minor: int
    rounding_entries: int


_PAYOUT_COLUMNS = """
id, account_id, vendor_payout_id, currency, net_numerator, net_denominator,
paid_out_at, booked_at, rounding_minor, rounding_entries
"""


async def lock_payout(conn: Connection, payout_id: SettlementPayoutId) -> LockedPayout:
    return await one_row(
        conn,
        f"""
        SELECT {_PAYOUT_COLUMNS}
        FROM settlement_payout
        WHERE id = %(payout)s FOR UPDATE
        """,
        {"payout": payout_id},
        LockedPayout,
    )


async def book_payout(
    conn: Connection, payout: LockedPayout, now: datetime, rng: random.Random
) -> ConsumerOutcome:
    """Consumer `settlement_payout_book`: the net the PSP says it paid, on
    its way to our bank, as reported and once, under the payout's lock.
    Whether its lines add up is the reconciliation's."""
    if payout.booked_at is not None:
        return Stale()
    net = Fraction(payout.net_numerator, payout.net_denominator)
    entry = payout_entry(
        payout.account_id,
        payout.vendor_payout_id,
        Money(to_minor(net), payout.currency),
        payout.paid_out_at,
        PAYOUT_BOOKER,
        now,
        rng,
    )
    if entry is not None:
        await record_entry(conn, entry)
    await conn.execute(
        "UPDATE settlement_payout SET booked_at = %(now)s WHERE id = %(id)s",
        {"now": now, "id": payout.id},
    )
    return Applied()


@dataclass(frozen=True)
class PayoutKey:
    account_id: PspAccountId
    vendor_payout_id: PspPayoutId


_PAYOUT_KEY_COLUMNS = "account_id, vendor_payout_id"


async def payout_key(
    conn: Connection, fact: SettlementLineReceivedV1 | SettlementPayoutReportedV1
) -> PayoutKey:
    """Which payout a fact is about, by the PSP's id: a line names it before
    the payout may be stored."""
    match fact:
        case SettlementLineReceivedV1(settlement_line_id=line_id):
            return await one_row(
                conn,
                f"SELECT {_PAYOUT_KEY_COLUMNS} FROM settlement_line"
                " WHERE id = %(line)s",
                {"line": line_id},
                PayoutKey,
            )
        case SettlementPayoutReportedV1(settlement_payout_id=payout_id):
            return await one_row(
                conn,
                f"SELECT {_PAYOUT_KEY_COLUMNS} FROM settlement_payout"
                " WHERE id = %(payout)s",
                {"payout": payout_id},
                PayoutKey,
            )


async def lock_payout_by_key(conn: Connection, key: PayoutKey) -> LockedPayout | None:
    """The payout a key names, under its lock, if it is stored yet."""
    async with conn.cursor(row_factory=class_row(LockedPayout)) as cur:
        await cur.execute(
            f"""
            SELECT {_PAYOUT_COLUMNS}
            FROM settlement_payout
            WHERE account_id = %(account_id)s
              AND vendor_payout_id = %(vendor_payout_id)s
            FOR UPDATE
            """,
            {
                "account_id": key.account_id,
                "vendor_payout_id": key.vendor_payout_id,
            },
        )
        return await cur.fetchone()


async def reconcile_payout(
    conn: Connection, payout: LockedPayout | None, now: datetime, rng: random.Random
) -> ConsumerOutcome:
    """Consumer `settlement_payout_reconcile`, on a payout and on each of its
    lines: under the payout's lock, does its net add up to the lines arrived
    so far? Every stored line sends its fact after its commit, so the last
    run sees them all, whatever the order (design-payments.md §7). The
    booked rounding follows: a new entry for each change, never an edit.
    The payout locked, or None if a line came first."""
    if payout is None:
        return Stale()  # a line first: its payout's own fact runs this again
    async with conn.cursor(row_factory=class_row(_LineAmountsRow)) as cur:
        await cur.execute(
            """
            SELECT gross_numerator, gross_denominator, fee_numerator,
                   fee_denominator
            FROM settlement_line
            WHERE account_id = %(account_id)s AND vendor_payout_id =
                %(vendor_payout_id)s AND currency = %(currency)s
            ORDER BY vendor_line_id
            """,
            {
                "account_id": payout.account_id,
                "vendor_payout_id": payout.vendor_payout_id,
                "currency": payout.currency,
            },
        )
        line_rows = await cur.fetchall()
    amounts: list[LineAmounts] = []
    exact = Fraction(0)
    for line_row in line_rows:
        gross = Fraction(line_row.gross_numerator, line_row.gross_denominator)
        fee = Fraction(line_row.fee_numerator, line_row.fee_denominator)
        amounts.append(LineAmounts(gross=gross, fee=fee))
        exact += gross - fee
    reported = Fraction(payout.net_numerator, payout.net_denominator)
    reconciliation = Reconciliation.OPEN
    target = 0
    match check_net(reported, amounts):
        case AddedUp(rounding=rounding):
            reconciliation = Reconciliation.BALANCED
            target = rounding
        case NetDiffers():
            pass
    rounding_entries = payout.rounding_entries
    change = target - payout.rounding_minor
    if change != 0:
        rounding_entries += 1
        entry = rounding_entry(
            payout.account_id,
            payout.vendor_payout_id,
            rounding_entries,
            Money(change, payout.currency),
            payout.paid_out_at,
            RECONCILER,
            now,
            rng,
        )
        assert entry is not None  # a change is never zero here
        await record_entry(conn, entry)
    difference = reported - exact
    await conn.execute(
        """
        UPDATE settlement_payout
        SET reconciliation = %(reconciliation)s, difference_numerator = %(numerator)s,
            difference_denominator = %(denominator)s, rounding_minor = %(target)s,
            rounding_entries = %(rounding_entries)s, reconciled_at = %(now)s
        WHERE id = %(id)s
        """,
        {
            "reconciliation": reconciliation,
            "numerator": difference.numerator,
            "denominator": difference.denominator,
            "target": target,
            "rounding_entries": rounding_entries,
            "now": now,
            "id": payout.id,
        },
    )
    return Applied()


@dataclass(frozen=True, kw_only=True)
class _LineAmountsRow:
    gross_numerator: int
    gross_denominator: int
    fee_numerator: int
    fee_denominator: int

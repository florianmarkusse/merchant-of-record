"""What a person reviews of settlement (docs/design-payments.md §7,
docs/design-payments.md §7): per PSP account its health
figures, its payouts with whether each adds up yet, its exceptions, and
the note a person writes on resolving one. A note books nothing (question 10
of 20-Nov-2026): a correcting entry is made by hand.

Persistence functions take the connection first and never commit.
"""

from dataclasses import dataclass
from datetime import date, datetime
from fractions import Fraction

from postgresql_kit.rows import fetch_all, has_row
from psycopg.rows import class_row

from mor.audit import Actor
from mor.db.connect import Connection
from mor.ids import (
    PspAccountId,
    PspEventId,
    PspLineId,
    PspPayoutId,
    PspRefundId,
    RefundId,
    SettlementExceptionId,
    SettlementPayoutId,
)
from mor.money.currency import Currency
from mor.psp.port import LineType, SettlementMode
from mor.settlement.records import ExceptionKind, LineState, Reconciliation


@dataclass(frozen=True)
class Balance:
    """In one currency: what the PSP holds for us by our books, and what it
    says it paid out that our bank has not shown yet."""

    currency: Currency
    clearing_minor: int
    in_transit_minor: int


@dataclass(frozen=True, kw_only=True)
class AccountFigures:
    id: PspAccountId
    name: str
    settlement_mode: SettlementMode
    last_read: str | None
    open_exceptions: int
    open_payouts: int


@dataclass(frozen=True)
class AccountSummary:
    account: AccountFigures
    balances: tuple[Balance, ...]


async def _balances(conn: Connection, account_id: PspAccountId) -> tuple[Balance, ...]:
    async with conn.cursor(row_factory=class_row(Balance)) as cur:
        await cur.execute(
            """
            SELECT currency,
              coalesce(sum(amount_minor)
                         FILTER (WHERE account_kind = 'psp_clearing'),
                       0)::bigint AS clearing_minor,
              coalesce(sum(amount_minor)
                         FILTER (WHERE account_kind = 'payout_in_transit'),
                       0)::bigint AS in_transit_minor
            FROM journal_line
            WHERE account_kind IN ('psp_clearing', 'payout_in_transit')
              AND account_scope = %(account_scope)s
            GROUP BY currency ORDER BY currency
            """,
            {"account_scope": str(account_id)},
        )
        return tuple(await cur.fetchall())


async def account_summaries(conn: Connection) -> list[AccountSummary]:
    async with conn.cursor(row_factory=class_row(AccountFigures)) as cur:
        await cur.execute(
            """
            SELECT a.id, a.name, a.settlement_mode,
                   c.last_read,
                   (SELECT count(*) FROM settlement_exception x
                    WHERE x.account_id = a.id AND NOT EXISTS (
                      SELECT 1 FROM settlement_exception_resolved r
                      WHERE r.exception_id = x.id)) AS open_exceptions,
                   (SELECT count(*) FROM settlement_payout p
                    WHERE p.account_id = a.id
                      AND p.reconciliation = 'open') AS open_payouts
            FROM psp_account a
            LEFT JOIN psp_settlement_cursor c ON c.account_id = a.id
            ORDER BY a.name COLLATE "und-x-icu"
            """
        )
        rows = await cur.fetchall()
    found: list[AccountSummary] = []
    for row in rows:
        found.append(AccountSummary(row, await _balances(conn, row.id)))
    return found


async def account_summary(
    conn: Connection, account_id: PspAccountId
) -> AccountSummary | None:
    for summary in await account_summaries(conn):
        if summary.account.id == account_id:
            return summary
    return None


@dataclass(frozen=True, kw_only=True)
class PayoutRow:
    """A payout and whether its lines add up yet. `difference` is its net
    less the exact sum of its lines arrived so far, in minor units; open
    since it was stored. `arrived_minor` and `arrived_on`: the bank credit
    matched to it, if any (docs/design-payments.md §7, the bank statement);
    `note`: what a person found, once it was flagged."""

    id: SettlementPayoutId
    vendor_payout_id: PspPayoutId
    currency: Currency
    net_minor: int
    paid_out_at: datetime
    recorded_at: datetime
    booked_at: datetime | None
    reconciliation: Reconciliation
    difference_numerator: int
    difference_denominator: int
    lines: int
    booked_lines: int
    arrived_minor: int | None
    arrived_on: date | None
    note: str | None
    noted_by: str | None
    noted_at: datetime | None


def payout_difference(payout: PayoutRow) -> Fraction:
    return Fraction(payout.difference_numerator, payout.difference_denominator)


def payout_flagged(payout: PayoutRow) -> bool:
    """Its credit is in the bank, yet its lines do not add up or the credit
    is not its net: a person looks."""
    if payout.arrived_minor is None:
        return False
    return (
        payout.reconciliation == Reconciliation.OPEN
        or payout.arrived_minor != payout.net_minor
    )


async def payouts_of(
    conn: Connection, account_id: PspAccountId, limit: int
) -> list[PayoutRow]:
    """Open ones first, the longest open first; then the newest."""
    async with conn.cursor(row_factory=class_row(PayoutRow)) as cur:
        await cur.execute(
            """
            SELECT p.id, p.vendor_payout_id, p.currency, p.net_minor,
                   p.paid_out_at,
                   p.recorded_at, p.booked_at, p.reconciliation,
                   p.difference_numerator, p.difference_denominator,
                   (SELECT count(*) FROM settlement_line l
                    WHERE l.account_id = p.account_id
                      AND l.vendor_payout_id = p.vendor_payout_id) AS lines,
                   (SELECT count(*) FROM settlement_line l
                    WHERE l.account_id = p.account_id
                      AND l.vendor_payout_id = p.vendor_payout_id
                      AND l.state = 'booked') AS booked_lines,
                   e.amount_minor AS arrived_minor, e.booked_on AS arrived_on,
                   n.note, n.actor_id AS noted_by, n.noted_at
            FROM settlement_payout p
            LEFT JOIN bank_match m ON m.payout_id = p.id
            LEFT JOIN bank_entry e ON e.id = m.entry_id
            LEFT JOIN settlement_payout_note n ON n.payout_id = p.id
            WHERE p.account_id = %(account_id)s
            ORDER BY (p.reconciliation = 'open') DESC,
                     CASE WHEN p.reconciliation = 'open' THEN p.recorded_at END,
                     p.recorded_at DESC, p.id DESC
            LIMIT %(limit)s
            """,
            {"account_id": account_id, "limit": limit},
        )
        return await cur.fetchall()


@dataclass(frozen=True, kw_only=True)
class ExceptionRow:
    id: SettlementExceptionId
    kind: ExceptionKind
    detail: str
    created_at: datetime
    vendor_ref: str  # the PSP's line id
    note: str | None
    resolved_by: str | None
    resolved_at: datetime | None


async def exceptions_of(
    conn: Connection, account_id: PspAccountId
) -> list[ExceptionRow]:
    """Open ones first, then the newest."""
    async with conn.cursor(row_factory=class_row(ExceptionRow)) as cur:
        await cur.execute(
            """
            SELECT x.id, x.kind, x.detail, x.created_at,
                   l.vendor_line_id AS vendor_ref,
                   r.note, r.actor_id AS resolved_by, r.resolved_at
            FROM settlement_exception x
            JOIN settlement_line l ON l.id = x.line_id
            LEFT JOIN settlement_exception_resolved r ON r.exception_id = x.id
            WHERE x.account_id = %(account_id)s
            ORDER BY (r.exception_id IS NULL) DESC, x.created_at DESC,
                     l.vendor_line_id DESC, x.kind, x.id DESC
            """,
            {"account_id": account_id},
        )
        return await cur.fetchall()


@dataclass(frozen=True)
class UnmatchedEvent:
    """A PSP event naming no payment of the account: a PSP mistake, kept
    for a person instead of failing its delivery."""

    vendor_event_id: PspEventId
    reference: str
    recorded_at: datetime


async def unmatched_events_of(
    conn: Connection, account_id: PspAccountId
) -> list[UnmatchedEvent]:
    """The newest first."""
    async with conn.cursor(row_factory=class_row(UnmatchedEvent)) as cur:
        await cur.execute(
            """
            SELECT vendor_event_id, reference, recorded_at
            FROM psp_event_unmatched
            WHERE account_id = %(account_id)s
            ORDER BY recorded_at DESC, vendor_event_id DESC
            """,
            {"account_id": account_id},
        )
        return await cur.fetchall()


@dataclass(frozen=True, kw_only=True)
class RefundLineRow:
    """What the PSP settled of one of a refund's tries."""

    vendor_line_id: PspLineId
    type: LineType
    provider_refund_id: PspRefundId
    gross_minor: int
    fee_minor: int
    currency: Currency
    settled_at: datetime
    state: LineState


async def settled_of_refund(
    conn: Connection, refund_id: RefundId
) -> list[RefundLineRow]:
    """Oldest first."""
    return await fetch_all(
        conn,
        """
        SELECT vendor_line_id, type, provider_refund_id, gross_minor, fee_minor,
               currency, settled_at, state
        FROM settlement_line WHERE refund_id = %(refund)s
        ORDER BY settled_at, vendor_line_id, id
        """,
        {"refund": refund_id},
        RefundLineRow,
    )


@dataclass(frozen=True)
class Noted:
    pass


@dataclass(frozen=True)
class AlreadyNoted:
    pass


@dataclass(frozen=True)
class EmptyNote:
    pass


@dataclass(frozen=True)
class NothingToNote:
    pass


type NoteResult = Noted | AlreadyNoted | EmptyNote | NothingToNote


async def resolve_exception(
    conn: Connection,
    account_id: PspAccountId,
    exception_id: SettlementExceptionId,
    note: str,
    actor: Actor,
    now: datetime,
) -> NoteResult:
    """Record that a person looked, once: the insert is the guard, so a
    second form sent leaves the first note as it is."""
    if not note.strip():
        return EmptyNote()
    known = await has_row(
        conn,
        "SELECT 1 FROM settlement_exception"
        " WHERE id = %(exception)s AND account_id = %(account)s",
        {"exception": exception_id, "account": account_id},
    )
    if not known:
        return NothingToNote()
    inserted = await has_row(
        conn,
        """
        INSERT INTO settlement_exception_resolved
          (exception_id, note, resolved_at, actor_kind, actor_id)
        VALUES (%(exception)s, %(note)s, %(now)s, %(actor_kind)s, %(actor_id)s)
        ON CONFLICT (exception_id) DO NOTHING
        RETURNING exception_id
        """,
        {
            "exception": exception_id,
            "note": note.strip(),
            "now": now,
            "actor_kind": actor.kind.value,
            "actor_id": actor.id,
        },
    )
    if not inserted:
        return AlreadyNoted()
    return Noted()


async def note_payout(
    conn: Connection,
    psp_account_id: PspAccountId,
    payout_id: SettlementPayoutId,
    note: str,
    actor: Actor,
    now: datetime,
) -> NoteResult:
    """A person says what they found about a flagged payout. Once. Books
    nothing."""
    if not note.strip():
        return EmptyNote()
    known = await has_row(
        conn,
        "SELECT 1 FROM settlement_payout"
        " WHERE id = %(payout)s AND account_id = %(account)s",
        {"payout": payout_id, "account": psp_account_id},
    )
    if not known:
        return NothingToNote()
    inserted = await has_row(
        conn,
        """
        INSERT INTO settlement_payout_note
          (payout_id, note, noted_at, actor_kind, actor_id)
        VALUES (%(payout)s, %(note)s, %(now)s, %(actor_kind)s, %(actor_id)s)
        ON CONFLICT (payout_id) DO NOTHING
        RETURNING payout_id
        """,
        {
            "payout": payout_id,
            "note": note.strip(),
            "now": now,
            "actor_kind": actor.kind,
            "actor_id": actor.id,
        },
    )
    if not inserted:
        return AlreadyNoted()
    return Noted()

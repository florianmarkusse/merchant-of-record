"""What staff see of a merchant's payout runs, and of one payout. Only reads."""

from dataclasses import dataclass
from datetime import date, datetime, timedelta

from postgresql_kit.rows import fetch_all, fetch_one

from mor.bank.port import BankSide
from mor.db.connect import Connection
from mor.ids import (
    ActorId,
    MerchantId,
    MerchantPayoutDestinationId,
    MerchantPayoutId,
    MerchantPayoutRunId,
    PayoutConversionId,
    PayoutInstructionId,
    RailConversionId,
    RailEventId,
    RailTransferId,
)
from mor.money.currency import Currency
from mor.payouts.records import (
    ConversionState,
    Destination,
    FundingWait,
    PayoutDecision,
    PayoutMethod,
    PayoutState,
    RunState,
    WithdrawnReason,
)
from mor.payouts.transfers import TransferState
from mor.rails.port import RailEventKind


@dataclass(frozen=True, kw_only=True)
class RunSeen:
    id: MerchantPayoutRunId
    month: date
    number: int  # more than 1: the month was run again
    state: RunState
    updated_at: datetime
    left_minor: int | None  # of one carried over
    paid_minor: int | None  # of one that made a payout
    transfer_fee_minor: int | None
    currency: Currency | None  # of either
    orders: int
    payout_id: MerchantPayoutId | None
    payout_state: PayoutState | None


async def recent_runs(
    conn: Connection, merchant_id: MerchantId, limit: int
) -> list[RunSeen]:
    """The latest month first, and of a month its last run."""
    return await fetch_all(
        conn,
        """
        SELECT r.id, r.month, r.number, r.state, r.updated_at, r.left_minor,
               p.amount_minor AS paid_minor, p.transfer_fee_minor,
               p.id AS payout_id, p.state AS payout_state,
               coalesce(p.currency, r.left_currency) AS currency,
               (SELECT count(*) FROM merchant_payout_order o
                WHERE o.payout_id = p.id) AS orders
        FROM merchant_payout_run r
        LEFT JOIN merchant_payout p ON p.run_id = r.id
        WHERE r.merchant_id = %(merchant)s
        ORDER BY r.month DESC, r.number DESC, r.id, p.id
        LIMIT %(limit)s
        """,
        {"merchant": merchant_id, "limit": limit},
        RunSeen,
    )


@dataclass(frozen=True, kw_only=True)
class PayoutWaiting:
    """One a person must look at: to approve it, as its money cannot be gathered, or as
    an answer of the rail was lost."""

    id: MerchantPayoutId
    merchant_name: str
    month: date
    state: PayoutState
    waits_for: FundingWait | None  # while its money is gathered
    amount_minor: int
    currency: Currency
    created_at: datetime


async def payouts_waiting(conn: Connection) -> list[PayoutWaiting]:
    """The oldest first."""
    return await fetch_all(
        conn,
        """
        SELECT p.id, m.display_name AS merchant_name, r.month, p.state, f.waits_for,
               p.amount_minor, p.currency, p.created_at
        FROM merchant_payout p
        LEFT JOIN merchant_payout_funding f ON f.payout_id = p.id
        JOIN merchant_payout_run r ON r.id = p.run_id
        JOIN merchant m ON m.id = r.merchant_id
        WHERE p.state = 'awaiting_approval'
           OR EXISTS (SELECT 1 FROM payout_instruction i
                      WHERE i.payout_id = p.id AND i.state = 'needs_person')
           OR (p.state = 'funding' AND f.waits_for IN ('rate', 'money'))
           OR EXISTS (SELECT 1 FROM payout_conversion c
                      WHERE c.payout_id = p.id AND c.state = 'needs_person')
        ORDER BY p.created_at, p.id, r.id, m.id, f.payout_id
        """,
        {},
        PayoutWaiting,
    )


# How long an approved payout may take before a person has to look. Our own choice, not
# what a rail promises.
LATE_AFTER_LOCAL = timedelta(days=3)
LATE_AFTER_SWIFT = timedelta(days=7)


@dataclass(frozen=True, kw_only=True)
class LatePayout:
    """Approved long ago, and not all of it paid, failed or sent back."""

    id: MerchantPayoutId
    merchant_name: str
    month: date
    state: PayoutState
    amount_minor: int
    currency: Currency
    approved_at: datetime


async def late_payouts(conn: Connection, now: datetime) -> list[LatePayout]:
    """The longest waiting first, whatever it waits for."""
    return await fetch_all(
        conn,
        """
        SELECT p.id, m.display_name AS merchant_name, r.month, p.state,
               p.amount_minor, p.currency, d.decided_at AS approved_at
        FROM merchant_payout p
        JOIN merchant_payout_decision d ON d.payout_id = p.id
        JOIN merchant_payout_run r ON r.id = p.run_id
        JOIN merchant m ON m.id = r.merchant_id
        WHERE p.state IN ('funding', 'instructed')
          AND d.decided_at <= CASE
                WHEN (SELECT c.method FROM payout_currency c
                      WHERE c.currency = p.currency
                      ORDER BY c.number DESC LIMIT 1) = %(swift)s
                THEN %(swift_before)s::timestamptz
                ELSE %(local_before)s::timestamptz END
        ORDER BY d.decided_at, p.id, d.payout_id, r.id, m.id
        """,
        {
            "swift": PayoutMethod.SWIFT,
            "swift_before": now - LATE_AFTER_SWIFT,
            "local_before": now - LATE_AFTER_LOCAL,
        },
        LatePayout,
    )


@dataclass(frozen=True, kw_only=True)
class NotArrived:
    """A transfer whose money is the merchant's balance again."""

    payout_id: MerchantPayoutId
    merchant_name: str
    month: date
    number: int  # the transfer's
    state: TransferState
    detail: str | None  # why, as the rail or a person said
    amount_minor: int
    currency: Currency
    ended_at: datetime


async def not_arrived(conn: Connection) -> list[NotArrived]:
    """The newest first, each until a later run of its merchant paid the money out
    again or found that none is due. Until then the account may have to be mended."""
    return await fetch_all(
        conn,
        """
        SELECT p.id AS payout_id, m.display_name AS merchant_name, r.month, i.number,
               i.state,
               (SELECT s.detail FROM payout_instruction_step s
                WHERE s.instruction_id = i.id AND s.state = i.state
                ORDER BY s.number LIMIT 1) AS detail,
               i.amount_minor, i.currency, i.updated_at AS ended_at
        FROM payout_instruction i
        JOIN merchant_payout p ON p.id = i.payout_id
        JOIN merchant_payout_run r ON r.id = p.run_id
        JOIN merchant m ON m.id = r.merchant_id
        WHERE i.state IN ('failed', 'returned', 'given_up')
          AND NOT EXISTS (
            SELECT 1 FROM merchant_payout_run later
            LEFT JOIN merchant_payout again ON again.run_id = later.id
            WHERE later.merchant_id = r.merchant_id
              AND later.updated_at > i.updated_at
              AND (later.state = 'nothing_due' OR again.state <> 'withdrawn'))
        ORDER BY i.updated_at DESC, m.display_name COLLATE "und-x-icu", r.month DESC,
                 r.number DESC, i.number DESC, i.id, p.id, r.id, m.id
        """,
        {},
        NotArrived,
    )


@dataclass(frozen=True, kw_only=True)
class UnmatchedEvent:
    """Of a rail, naming no transfer of ours."""

    rail_name: str
    vendor_event_id: RailEventId
    reference: str
    recorded_at: datetime


async def unmatched_events(conn: Connection, limit: int) -> list[UnmatchedEvent]:
    """The newest first."""
    return await fetch_all(
        conn,
        """
        SELECT a.name AS rail_name, u.vendor_event_id, u.reference, u.recorded_at
        FROM rail_event_unmatched u JOIN rail_account a ON a.id = u.account_id
        ORDER BY u.recorded_at DESC, u.account_id, u.vendor_event_id, a.id
        LIMIT %(limit)s
        """,
        {"limit": limit},
        UnmatchedEvent,
    )


@dataclass(frozen=True, kw_only=True)
class InTransit:
    """What we moved for payouts and our bank has not shown, of a merchant or of a rail,
    in one currency. Money to leave is below zero."""

    whose: str
    currency: Currency
    in_transit_minor: int  # the ledger's
    awaited_minor: int  # what the bank has still to show of what we know


def unexplained(row: InTransit) -> int:
    """What stays once the bank has shown all we know of: a charge, or a movement it
    showed that the rail never told us of."""
    return row.in_transit_minor - row.awaited_minor


async def in_transit(conn: Connection) -> list[InTransit]:
    """Merchants first, then rails, by name."""
    merchants = await fetch_all(
        conn,
        """
        WITH moved AS (
          SELECT l.account_scope AS merchant, l.currency, l.amount_minor AS ledger,
                 0::bigint AS awaited
          FROM journal_line l WHERE l.account_kind = 'merchant_payout_in_transit'
          UNION ALL
          SELECT r.merchant_id::text AS merchant, p.currency, 0::bigint AS ledger,
                 -p.amount_minor AS awaited
          FROM merchant_payout p JOIN merchant_payout_run r ON r.id = p.run_id
          WHERE p.state IN ('awaiting_approval', 'funding')
          UNION ALL
          SELECT r.merchant_id::text AS merchant, i.currency, 0::bigint AS ledger,
                 CASE WHEN i.state IN ('requested', 'pending', 'paid', 'needs_person')
                      THEN -i.amount_minor ELSE 0 END
                 + CASE WHEN i.state <> 'given_up' AND EXISTS (
                               SELECT 1 FROM bank_match m
                               WHERE m.instruction_id = i.id AND m.side = 'out')
                        THEN i.amount_minor ELSE 0 END
                 - CASE WHEN i.state IN ('failed', 'returned') AND EXISTS (
                               SELECT 1 FROM bank_match m
                               WHERE m.instruction_id = i.id AND m.side = 'in')
                        THEN i.amount_minor ELSE 0 END AS awaited
          FROM payout_instruction i
          JOIN merchant_payout p ON p.id = i.payout_id
          JOIN merchant_payout_run r ON r.id = p.run_id
        )
        SELECT s.display_name AS whose, o.currency,
               sum(o.ledger)::bigint AS in_transit_minor,
               sum(o.awaited)::bigint AS awaited_minor
        FROM moved o JOIN merchant s ON s.id::text = o.merchant
        GROUP BY s.id, s.display_name, o.currency
        HAVING sum(o.ledger) <> 0 OR sum(o.awaited) <> 0
        ORDER BY s.display_name COLLATE "und-x-icu", s.id, o.currency
        """,
        {},
        InTransit,
    )
    rails = await fetch_all(
        conn,
        """
        WITH moved AS (
          SELECT l.account_scope AS rail, l.currency, l.amount_minor AS ledger,
                 0::bigint AS awaited
          FROM journal_line l WHERE l.account_kind = 'funds_in_transit'
          UNION ALL
          SELECT c.rail_account_id::text AS rail, c.sell_currency AS currency,
                 0::bigint AS ledger, -c.sold_minor AS awaited
          FROM payout_conversion c
          WHERE c.state IN ('booked', 'settled')
            AND NOT EXISTS (SELECT 1 FROM bank_match m
                            WHERE m.conversion_id = c.id AND m.side = 'out')
          UNION ALL
          SELECT c.rail_account_id::text AS rail, c.buy_currency AS currency,
                 0::bigint AS ledger, c.bought_minor AS awaited
          FROM payout_conversion c
          WHERE c.state IN ('booked', 'settled')
            AND NOT EXISTS (SELECT 1 FROM bank_match m
                            WHERE m.conversion_id = c.id AND m.side = 'in')
        )
        SELECT a.name AS whose, o.currency,
               sum(o.ledger)::bigint AS in_transit_minor,
               sum(o.awaited)::bigint AS awaited_minor
        FROM moved o JOIN rail_account a ON a.id::text = o.rail
        GROUP BY a.id, a.name, o.currency
        HAVING sum(o.ledger) <> 0 OR sum(o.awaited) <> 0
        ORDER BY a.name COLLATE "und-x-icu", a.id, o.currency
        """,
        {},
        InTransit,
    )
    return merchants + rails


@dataclass(frozen=True, kw_only=True)
class BankShown:
    """An entry of our bank that is one of a payout's transfers or conversions."""

    transfer: int | None  # its number, or the conversion's
    conversion: int | None
    side: BankSide
    amount_minor: int
    currency: Currency
    bank_name: str
    booked_on: date


@dataclass(frozen=True, kw_only=True)
class PayoutFacts:
    id: MerchantPayoutId
    merchant_id: MerchantId
    merchant_name: str
    month: date
    run_number: int
    state: PayoutState
    amount_minor: int
    transfer_fee_minor: int
    currency: Currency
    destination_id: MerchantPayoutDestinationId  # when it was made up
    orders: int
    created_at: datetime
    updated_at: datetime
    waits_for: FundingWait | None  # while its money is gathered


@dataclass(frozen=True, kw_only=True)
class PartSeen:
    currency: Currency
    payable_minor: int
    reserve_minor: int
    paid_minor: int  # in the currency paid in


@dataclass(frozen=True, kw_only=True)
class DecisionSeen:
    decision: PayoutDecision
    reason: WithdrawnReason | None
    destination_id: MerchantPayoutDestinationId | None
    decided_at: datetime
    actor_id: ActorId


@dataclass(frozen=True, kw_only=True)
class ConversionSeen:
    """Its amounts, rate and moment are the rail's, absent until it made it."""

    id: PayoutConversionId
    number: int
    rail_name: str
    sell_currency: Currency
    buy_currency: Currency
    asked_minor: int
    asked_currency: Currency
    state: ConversionState
    sends: int
    provider_conversion_id: RailConversionId | None
    sold_minor: int | None
    bought_minor: int | None
    converted_at: datetime | None


@dataclass(frozen=True, kw_only=True)
class ConversionStepSeen:
    number: int  # the conversion's
    state: ConversionState
    detail: str | None
    recorded_at: datetime
    actor_id: ActorId


@dataclass(frozen=True, kw_only=True)
class InstructionSeen:
    id: PayoutInstructionId
    number: int
    rail_name: str
    amount_minor: int
    currency: Currency
    state: TransferState
    sends: int
    provider_transfer_id: RailTransferId | None


@dataclass(frozen=True, kw_only=True)
class StepSeen:
    number: int  # the transfer's
    state: TransferState
    detail: str | None
    recorded_at: datetime
    actor_id: ActorId


@dataclass(frozen=True, kw_only=True)
class EventSeen:
    number: int  # the transfer's
    vendor_event_id: RailEventId
    kind: RailEventKind
    amount_minor: int
    currency: Currency
    failure: str | None
    occurred_at: datetime
    recorded_at: datetime


@dataclass(frozen=True, kw_only=True)
class PayoutHistory:
    facts: PayoutFacts
    parts: list[PartSeen]
    decision: DecisionSeen | None
    conversions: list[ConversionSeen]
    conversion_steps: list[ConversionStepSeen]
    instructions: list[InstructionSeen]
    steps: list[StepSeen]
    events: list[EventSeen]
    bank: list[BankShown]


async def payout_history(
    conn: Connection, payout_id: MerchantPayoutId
) -> PayoutHistory | None:
    facts = await fetch_one(
        conn,
        """
        SELECT p.id, r.merchant_id, m.display_name AS merchant_name, r.month,
               r.number AS run_number, p.state, p.amount_minor, p.transfer_fee_minor,
               p.currency, p.destination_id, p.created_at, p.updated_at,
               (SELECT count(*) FROM merchant_payout_order o
                WHERE o.payout_id = p.id) AS orders,
               (SELECT f.waits_for FROM merchant_payout_funding f
                WHERE f.payout_id = p.id) AS waits_for
        FROM merchant_payout p
        JOIN merchant_payout_run r ON r.id = p.run_id
        JOIN merchant m ON m.id = r.merchant_id
        WHERE p.id = %(payout)s
        """,
        {"payout": payout_id},
        PayoutFacts,
    )
    if facts is None:
        return None
    parts = await fetch_all(
        conn,
        "SELECT currency, payable_minor, reserve_minor, paid_minor"
        " FROM merchant_payout_part WHERE payout_id = %(payout)s ORDER BY currency",
        {"payout": payout_id},
        PartSeen,
    )
    decision = await fetch_one(
        conn,
        "SELECT decision, reason, destination_id, decided_at, actor_id"
        " FROM merchant_payout_decision WHERE payout_id = %(payout)s",
        {"payout": payout_id},
        DecisionSeen,
    )
    conversions = await fetch_all(
        conn,
        """
        SELECT c.id, c.number, a.name AS rail_name, c.sell_currency, c.buy_currency,
               c.asked_minor, c.asked_currency, c.state, c.sends,
               c.provider_conversion_id, c.sold_minor, c.bought_minor, c.converted_at
        FROM payout_conversion c JOIN rail_account a ON a.id = c.rail_account_id
        WHERE c.payout_id = %(payout)s ORDER BY c.number, c.id, a.id
        """,
        {"payout": payout_id},
        ConversionSeen,
    )
    conversion_steps = await fetch_all(
        conn,
        """
        SELECT c.number, s.state, s.detail, s.recorded_at, s.actor_id
        FROM payout_conversion_step s
        JOIN payout_conversion c ON c.id = s.conversion_id
        WHERE c.payout_id = %(payout)s
        ORDER BY c.number, c.id, s.conversion_id, s.number
        """,
        {"payout": payout_id},
        ConversionStepSeen,
    )
    instructions = await fetch_all(
        conn,
        """
        SELECT i.id, i.number, a.name AS rail_name, i.amount_minor, i.currency, i.state,
               i.sends, i.provider_transfer_id
        FROM payout_instruction i JOIN rail_account a ON a.id = i.rail_account_id
        WHERE i.payout_id = %(payout)s ORDER BY i.number, i.id, a.id
        """,
        {"payout": payout_id},
        InstructionSeen,
    )
    steps = await fetch_all(
        conn,
        """
        SELECT i.number, s.state, s.detail, s.recorded_at, s.actor_id
        FROM payout_instruction_step s
        JOIN payout_instruction i ON i.id = s.instruction_id
        WHERE i.payout_id = %(payout)s
        ORDER BY i.number, i.id, s.instruction_id, s.number
        """,
        {"payout": payout_id},
        StepSeen,
    )
    events = await fetch_all(
        conn,
        """
        SELECT i.number, e.vendor_event_id, e.kind, e.amount_minor, e.currency,
               e.failure, e.occurred_at, e.recorded_at
        FROM payout_instruction_event e
        JOIN payout_instruction i ON i.id = e.instruction_id
        WHERE i.payout_id = %(payout)s
        ORDER BY i.number, i.id, e.occurred_at, e.instruction_id, e.vendor_event_id
        """,
        {"payout": payout_id},
        EventSeen,
    )
    bank = await fetch_all(
        conn,
        """
        SELECT i.number AS transfer, c.number AS conversion, m.side, e.amount_minor,
               e.currency, b.name AS bank_name, e.booked_on
        FROM bank_match m
        JOIN bank_entry e ON e.id = m.entry_id
        JOIN bank_account b ON b.id = e.bank_account_id
        LEFT JOIN payout_instruction i ON i.id = m.instruction_id
        LEFT JOIN payout_conversion c ON c.id = m.conversion_id
        WHERE i.payout_id = %(payout)s OR c.payout_id = %(payout)s
        ORDER BY e.booked_on, m.matched_at, m.entry_id
        """,
        {"payout": payout_id},
        BankShown,
    )
    return PayoutHistory(
        facts=facts,
        parts=parts,
        decision=decision,
        conversions=conversions,
        conversion_steps=conversion_steps,
        instructions=instructions,
        steps=steps,
        events=events,
        bank=bank,
    )


async def read_destination(
    conn: Connection, destination_id: MerchantPayoutDestinationId
) -> Destination | None:
    return await fetch_one(
        conn,
        "SELECT id, number, currency, holder, bank, last_four, created_at"
        " FROM merchant_payout_destination WHERE id = %(destination)s",
        {"destination": destination_id},
        Destination,
    )

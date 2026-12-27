"""What staff see of a merchant's payout runs, and of one payout. Only reads."""

from dataclasses import dataclass
from datetime import date, datetime

from postgresql_kit.rows import fetch_all, fetch_one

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
    return PayoutHistory(
        facts=facts,
        parts=parts,
        decision=decision,
        conversions=conversions,
        conversion_steps=conversion_steps,
        instructions=instructions,
        steps=steps,
        events=events,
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

"""Which shipment a carrier's line is for, and what it clears
(docs/design-carrier-invoices.md §5, §6):

    carrier_invoice_line_match (on a line read, and on a label booked): under
        the shipment's row lock, every line not matched yet that names its label
        or an extra label of its that we cancelled. Each is booked out of
        suspense, clears what we held for the groups it is the first to bill, and
        opens a variance_case per difference, with carrier_invoice_line_matched
    a person, on the staff page: a line that names no label of ours is linked to a
        shipment, booked the same way, or taken as ours

Either side may come first: each one's fact runs the match, so whichever commits
second sees both. Only a shipment whose labels are settled is matched, labelled or
cancelled, so both sides give the same answer. While it is being cancelled its lines
wait for the carrier's answer, whose fact runs the match too.

A line leaves suspense once, matched or taken: under its own row lock, taken after
the shipment's, and by the one ledger key both ways share. A line is matched once
and a shipment's group cleared once by their primary keys too. Persistence
functions take the connection first and never commit.
"""

import random
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime
from fractions import Fraction
from typing import Literal

from messaging_kit.outcome import Applied, ConsumerOutcome, Stale
from postgresql_kit.rows import (
    fetch_all,
    fetch_one,
    has_row,
    maybe_value,
    one_row,
    one_value,
)

from mor.audit import Actor, ActorKind
from mor.carrier_invoices.clearing import (
    CLEARING_ROUNDING,
    GroupBill,
    GroupOutcome,
    HeldChargeGroup,
    HeldGroup,
    held_groups,
    line_outcomes,
)
from mor.carrier_invoices.decisions import Verdict, decide
from mor.carrier_invoices.entries import (
    UndoneClearing,
    line_entry,
    taken_entry,
    undone_entry,
)
from mor.carrier_invoices.records import (
    VarianceBearer,
    VarianceCause,
    merchant_caused,
    unexplained,
)
from mor.carriers.port import ChargeGroup
from mor.checkout.quotes import read_made_quote
from mor.db.connect import Connection
from mor.ids import (
    ActorId,
    CarrierAccountId,
    CarrierCode,
    CarrierInvoiceLineId,
    CarrierInvoiceNo,
    MarketLoadId,
    QuoteId,
    ShipmentId,
    TrackingNumber,
    VarianceCaseId,
    new_uuid7,
)
from mor.ledger.store import record_entry
from mor.markets.fx import FxMissing, chained_rate
from mor.markets.records import FxRate
from mor.markets.store import read_fx_rates
from mor.messaging.facts import CarrierInvoiceLineMatchedV1
from mor.messaging.store import append_fact
from mor.money.amount import Money
from mor.money.currency import Currency
from mor.shipments.records import (
    WITH_LABEL,
    BookingState,
    LockedShipment,
    OfReturn,
    Shipment,
)


MATCHER = Actor(ActorKind.SYSTEM, ActorId("carrier_invoice_line_match"))

# A shipment whose labels are what they will be, and what its lines clear with them.
SETTLED = (BookingState.LABELLED, BookingState.CANCELLED)


async def billed_shipment(
    conn: Connection, line_id: CarrierInvoiceLineId
) -> ShipmentId | None:
    """The settled shipment whose label the line names, or else whose cancelled
    extra label; none yet, or a line that names no label of ours."""
    kept = await maybe_value(
        conn,
        """
        SELECT s.id
        FROM carrier_invoice_line l
        JOIN carrier_invoice i ON i.id = l.invoice_id
        JOIN shipment s ON s.carrier_account_id = i.account_id
                       AND s.tracking_number = l.tracking_number
        WHERE l.id = %(line)s AND s.booking_state = ANY(%(settled)s)
        ORDER BY s.id LIMIT 1
        """,
        {"line": line_id, "settled": list(SETTLED)},
        uuid.UUID,
    )
    if kept is not None:
        return ShipmentId(kept)
    extra = await maybe_value(
        conn,
        """
        SELECT s.id
        FROM carrier_invoice_line l
        JOIN carrier_invoice i ON i.id = l.invoice_id
        JOIN shipment s ON s.carrier_account_id = i.account_id
        WHERE l.id = %(line)s AND s.booking_state = ANY(%(settled)s)
          AND EXISTS (SELECT 1 FROM carrier_request r
                      WHERE r.shipment_id = s.id
                        AND r.target_tracking_number = l.tracking_number)
        ORDER BY s.id LIMIT 1
        """,
        {"line": line_id, "settled": list(SETTLED)},
        uuid.UUID,
    )
    return None if extra is None else ShipmentId(extra)


@dataclass(frozen=True, kw_only=True)
class _OpenLine:
    id: CarrierInvoiceLineId
    line_no: int
    tracking_number: TrackingNumber | None
    vendor_invoice_no: CarrierInvoiceNo
    currency: Currency
    invoiced_on: date


@dataclass(frozen=True)
class _LineLocked:
    id: CarrierInvoiceLineId


async def _open_lines(conn: Connection, shipment: LockedShipment) -> list[_OpenLine]:
    """The lines that name one of the shipment's labels and are still in suspense,
    each under its row lock, the earliest invoice first. Read again once locked: a
    person may have taken one while the lock was waited for. A line stored
    meanwhile has a fact of its own."""
    locked = await fetch_all(
        conn,
        """
        SELECT l.id
        FROM carrier_invoice_line l
        JOIN carrier_invoice i ON i.id = l.invoice_id
        WHERE i.account_id = %(account)s
          AND (l.tracking_number = %(kept)s
               OR l.tracking_number IN (
                 SELECT r.target_tracking_number FROM carrier_request r
                 WHERE r.shipment_id = %(shipment)s))
          AND NOT EXISTS (SELECT 1 FROM carrier_invoice_line_match m
                          WHERE m.line_id = l.id)
        ORDER BY l.id
        FOR UPDATE OF l
        """,
        {
            "account": shipment.carrier_account_id,
            "kept": shipment.tracking_number,
            "shipment": shipment.id,
        },
        _LineLocked,
    )
    ids: list[CarrierInvoiceLineId] = []
    for line in locked:
        ids.append(line.id)
    return await fetch_all(
        conn,
        """
        SELECT l.id, l.line_no, l.tracking_number, i.vendor_invoice_no, i.currency,
               i.invoiced_on
        FROM carrier_invoice_line l
        JOIN carrier_invoice i ON i.id = l.invoice_id
        WHERE l.id = ANY(%(ids)s)
          AND NOT EXISTS (SELECT 1 FROM carrier_invoice_line_match m
                          WHERE m.line_id = l.id)
          AND NOT EXISTS (SELECT 1 FROM carrier_invoice_line_taken t
                          WHERE t.line_id = l.id)
        ORDER BY i.invoiced_on, i.vendor_invoice_no, l.line_no, l.id
        """,
        {"ids": ids},
        _OpenLine,
    )


@dataclass(frozen=True)
class _GroupSum:
    charge_group: ChargeGroup
    billed_minor: int


async def _group_bills(conn: Connection, line: _OpenLine) -> list[GroupBill]:
    sums = await fetch_all(
        conn,
        """
        SELECT charge_group, sum(amount_minor)::bigint AS billed_minor
        FROM carrier_invoice_charge WHERE line_id = %(line)s
        GROUP BY charge_group ORDER BY charge_group
        """,
        {"line": line.id},
        _GroupSum,
    )
    bills: list[GroupBill] = []
    for row in sums:
        bills.append(
            GroupBill(row.charge_group, Money(row.billed_minor, line.currency))
        )
    return bills


@dataclass(frozen=True)
class _PaidOption:
    quote_id: QuoteId
    option_no: int


@dataclass(frozen=True)
class _ClearedGroup:
    charge_group: ChargeGroup


@dataclass(frozen=True)
class _Uncleared:
    """What the buyer paid us for a shipment's carrier and no line has cleared, in
    the currency it was quoted in: nothing for a return."""

    currency: Currency
    groups: tuple[HeldGroup, ...]
    load_id: MarketLoadId  # the quote's, whose rates convert the bill


async def _uncleared(conn: Connection, shipment: LockedShipment) -> _Uncleared:
    paid = await one_row(
        conn,
        "SELECT quote_id, option_no FROM order_ WHERE id = %(order)s",
        {"order": shipment.order_id},
        _PaidOption,
    )
    quote = await read_made_quote(conn, paid.quote_id)
    if isinstance(shipment.journey, OfReturn):
        return _Uncleared(quote.currency, (), quote.load_id)
    cleared_rows = await fetch_all(
        conn,
        """
        SELECT charge_group FROM carrier_invoice_clearing
        WHERE shipment_id = %(shipment)s ORDER BY charge_group
        """,
        {"shipment": shipment.id},
        _ClearedGroup,
    )
    cleared: list[ChargeGroup] = []
    for row in cleared_rows:
        cleared.append(row.charge_group)
    open_groups: list[HeldGroup] = []
    for held in held_groups(quote.options[paid.option_no].parts, quote.currency):
        if held.group not in cleared:
            open_groups.append(held)
    return _Uncleared(quote.currency, tuple(open_groups), quote.load_id)


async def _insert_clearing(
    conn: Connection,
    shipment_id: ShipmentId,
    line_id: CarrierInvoiceLineId,
    held: HeldGroup,
    converted: Money,
    rate: Fraction,
    load_id: MarketLoadId,
) -> None:
    await conn.execute(
        """
        INSERT INTO carrier_invoice_clearing
          (shipment_id, charge_group, line_id, held_minor, held_currency,
           exact_numerator, exact_denominator, cleared_minor, cleared_currency,
           rate_numerator, rate_denominator, market_load_id, rounding)
        VALUES (%(shipment)s, %(charge_group)s, %(line)s, %(held_minor)s,
                %(held_currency)s, %(exact_numerator)s, %(exact_denominator)s,
                %(cleared_minor)s, %(cleared_currency)s, %(rate_numerator)s,
                %(rate_denominator)s, %(load)s, %(rounding)s)
        """,
        {
            "shipment": shipment_id,
            "charge_group": held.group,
            "line": line_id,
            "held_minor": held.amount.amount_minor,
            "held_currency": held.amount.currency,
            "exact_numerator": held.exact.numerator,
            "exact_denominator": held.exact.denominator,
            "cleared_minor": converted.amount_minor,
            "cleared_currency": converted.currency,
            "rate_numerator": rate.numerator,
            "rate_denominator": rate.denominator,
            "load": load_id,
            "rounding": CLEARING_ROUNDING,
        },
    )


async def _open_case(
    conn: Connection,
    shipment_id: ShipmentId,
    line_id: CarrierInvoiceLineId,
    group: ChargeGroup,
    difference: Money,
    of_cancelled: bool,
    now: datetime,
    rng: random.Random,
) -> VarianceCaseId:
    """`of_cancelled`: for what the line had cleared before its label was
    cancelled."""
    case_id = VarianceCaseId(new_uuid7(now, rng))
    await conn.execute(
        """
        INSERT INTO variance_case
          (id, line_id, charge_group, shipment_id, difference_minor, currency,
           of_cancelled, opened_at)
        VALUES (%(id)s, %(line)s, %(charge_group)s, %(shipment)s,
                %(difference_minor)s, %(currency)s, %(of_cancelled)s, %(now)s)
        """,
        {
            "id": case_id,
            "line": line_id,
            "charge_group": group,
            "shipment": shipment_id,
            "difference_minor": difference.amount_minor,
            "currency": difference.currency,
            "of_cancelled": of_cancelled,
            "now": now,
        },
    )
    return case_id


async def _book_line(
    conn: Connection,
    shipment: LockedShipment,
    line: _OpenLine,
    outcomes: Sequence[GroupOutcome],
    rate: Fraction,
    load_id: MarketLoadId,
    actor: Actor,
    now: datetime,
    rng: random.Random,
) -> list[VarianceCaseId]:
    """The line is the shipment's: recorded, booked, and a case opened for each
    difference: those. Read unmatched under the shipment's lock."""
    await conn.execute(
        """
        INSERT INTO carrier_invoice_line_match
          (line_id, shipment_id, matched_at, actor_kind, actor_id)
        VALUES (%(line)s, %(shipment)s, %(now)s, %(actor_kind)s, %(actor_id)s)
        """,
        {
            "line": line.id,
            "shipment": shipment.id,
            "now": now,
            "actor_kind": actor.kind,
            "actor_id": actor.id,
        },
    )
    opened: list[VarianceCaseId] = []
    for outcome in outcomes:
        cleared = outcome.cleared
        if cleared is not None:
            await _insert_clearing(
                conn,
                shipment.id,
                line.id,
                cleared.held,
                cleared.converted,
                rate,
                load_id,
            )
        if outcome.difference.amount_minor != 0:
            case_id = await _open_case(
                conn,
                shipment.id,
                line.id,
                outcome.group,
                outcome.difference,
                False,
                now,
                rng,
            )
            opened.append(case_id)
    entry = line_entry(
        line.id,
        line.vendor_invoice_no,
        line.line_no,
        line.invoiced_on,
        shipment.carrier,
        tuple(outcomes),
        actor,
        now,
        rng,
    )
    if entry is not None:
        await record_entry(conn, entry)
    await append_fact(
        conn,
        CarrierInvoiceLineMatchedV1(
            shipment_id=shipment.id, carrier_invoice_line_id=line.id
        ),
        actor,
        now,
        rng,
    )
    return opened


async def _charge_return(
    conn: Connection,
    shipment: LockedShipment,
    opened: Sequence[VarianceCaseId],
    now: datetime,
    rng: random.Random,
) -> None:
    """A return's bill is the merchant's (docs/design-refunds.md §8). What cannot be
    passed on, such as a credit above what it was charged, stays open for a person."""
    verdict = Verdict(VarianceBearer.MERCHANT, VarianceCause.RETURN_LABEL, "")
    for case_id in opened:
        await decide(conn, shipment, case_id, 1, verdict, MATCHER, now, rng)


def _still_open(
    groups: tuple[HeldGroup, ...], outcomes: Sequence[GroupOutcome]
) -> tuple[HeldGroup, ...]:
    """`groups` less those a line has just cleared."""
    cleared: list[ChargeGroup] = []
    for outcome in outcomes:
        if outcome.cleared is not None:
            cleared.append(outcome.group)
    left: list[HeldGroup] = []
    for held in groups:
        if held.group not in cleared:
            left.append(held)
    return tuple(left)


async def match_shipment(
    conn: Connection, shipment: LockedShipment, now: datetime, rng: random.Random
) -> ConsumerOutcome:
    """Consumer `carrier_invoice_line_match`, under the shipment's lock: every
    line of its labels not matched yet. A line in a currency that no confirmed
    rate of the quote's load links to the buyer's stays in suspense, for a person:
    nothing says what the held amount is in it."""
    if shipment.booking_state not in SETTLED:
        # Being cancelled since the line was read: the answer's fact comes back.
        assert shipment.booking_state == BookingState.CANCELLING, shipment.id
        return Stale()
    lines = await _open_lines(conn, shipment)
    if not lines:
        return Stale()
    uncleared = await _uncleared(conn, shipment)
    open_groups = uncleared.groups
    fx_rates = await read_fx_rates(conn, uncleared.load_id)
    matched = False
    for line in lines:
        # Asked the way the quote converted the carrier's price, then inverted:
        # the other way could run another chain of rates.
        per_unit = chained_rate(fx_rates, line.currency, uncleared.currency)
        if isinstance(per_unit, FxMissing):
            continue
        rate = 1 / per_unit
        # A cancelled label's line clears nothing, an extra one's neither.
        kept = (
            shipment.booking_state == BookingState.LABELLED
            and line.tracking_number == shipment.tracking_number
        )
        bills = await _group_bills(conn, line)
        outcomes = line_outcomes(bills, open_groups if kept else (), rate)
        opened = await _book_line(
            conn, shipment, line, outcomes, rate, uncleared.load_id, MATCHER, now, rng
        )
        # An extra label is our own doing, so its bill is for a person.
        if kept and isinstance(shipment.journey, OfReturn):
            await _charge_return(conn, shipment, opened, now, rng)
        open_groups = _still_open(open_groups, outcomes)
        matched = True
    return Applied() if matched else Stale()


# --- a label cancelled after it was billed ------------------------------------


@dataclass(frozen=True, kw_only=True)
class _ToUndo:
    charge_group: HeldChargeGroup  # never `other` (a CHECK)
    line_id: CarrierInvoiceLineId
    held_minor: int
    held_currency: Currency
    cleared_minor: int
    cleared_currency: Currency


async def undo_clearings(
    conn: Connection,
    shipment: Shipment,
    actor: Actor,
    now: datetime,
    rng: random.Random,
) -> None:
    """What lines cleared of a cancelled shipment is held again, for its refund to
    give back, and what they billed for it becomes a case. Once: the caller holds the
    order's lock. Not the shipment's, as no line clears anything of a cancelled one,
    and it stays cancelled."""
    assert shipment.booking_state == BookingState.CANCELLED, shipment.id
    clearings = await fetch_all(
        conn,
        """
        SELECT charge_group, line_id, held_minor, held_currency, cleared_minor,
               cleared_currency
        FROM carrier_invoice_clearing c WHERE shipment_id = %(shipment)s
          AND NOT EXISTS (SELECT 1 FROM carrier_invoice_clearing_undone u
                          WHERE u.shipment_id = c.shipment_id
                            AND u.charge_group = c.charge_group)
        ORDER BY charge_group
        """,
        {"shipment": shipment.id},
        _ToUndo,
    )
    undone: list[UndoneClearing] = []
    for clearing in clearings:
        await conn.execute(
            """
            INSERT INTO carrier_invoice_clearing_undone
              (shipment_id, charge_group, undone_at)
            VALUES (%(shipment)s, %(charge_group)s, %(now)s)
            """,
            {
                "shipment": shipment.id,
                "charge_group": clearing.charge_group,
                "now": now,
            },
        )
        converted = Money(clearing.cleared_minor, clearing.cleared_currency)
        if converted.amount_minor != 0:
            await _open_case(
                conn,
                shipment.id,
                clearing.line_id,
                clearing.charge_group,
                converted,
                True,
                now,
                rng,
            )
        undone.append(
            UndoneClearing(
                clearing.charge_group,
                Money(clearing.held_minor, clearing.held_currency),
                converted,
            )
        )
    if undone:
        await record_entry(
            conn, undone_entry(shipment.id, shipment.carrier, undone, actor, now, rng)
        )


# --- a person, on the staff page ---------------------------------------------


# What becomes of a line in suspense that names a label of ours by itself:
# matched as soon as the worker comes to it, or never, as no confirmed rate of the
# quote's load links its currency to the buyer's.
type Prospect = Literal["being_matched", "no_rate"]


@dataclass(frozen=True, kw_only=True)
class _NamedLabel:
    line_id: CarrierInvoiceLineId
    currency: Currency
    market_load_id: MarketLoadId
    quote_currency: Currency


async def _named_labels(
    conn: Connection, line_ids: Sequence[CarrierInvoiceLineId]
) -> list[_NamedLabel]:
    """The shipments whose own label a line names, one being cancelled too, then
    those whose extra label it does: a statement each, as each finds its shipment
    by its own index."""
    named = {"lines": list(line_ids), "with_label": list(WITH_LABEL)}
    kept = await fetch_all(
        conn,
        """
        SELECT l.id AS line_id, i.currency, q.market_load_id,
               q.currency AS quote_currency
        FROM carrier_invoice_line l
        JOIN carrier_invoice i ON i.id = l.invoice_id
        JOIN shipment s ON s.tracking_number = l.tracking_number
                       AND s.carrier_account_id = i.account_id
        JOIN order_ o ON o.id = s.order_id
        JOIN quote q ON q.id = o.quote_id
        WHERE l.id = ANY(%(lines)s) AND s.booking_state = ANY(%(with_label)s)
        ORDER BY l.id, s.id
        """,
        named,
        _NamedLabel,
    )
    extra = await fetch_all(
        conn,
        """
        SELECT l.id AS line_id, i.currency, q.market_load_id,
               q.currency AS quote_currency
        FROM carrier_invoice_line l
        JOIN carrier_invoice i ON i.id = l.invoice_id
        JOIN carrier_request r ON r.target_tracking_number = l.tracking_number
        JOIN shipment s ON s.id = r.shipment_id
                       AND s.carrier_account_id = i.account_id
        JOIN order_ o ON o.id = s.order_id
        JOIN quote q ON q.id = o.quote_id
        WHERE l.id = ANY(%(lines)s) AND s.booking_state = ANY(%(with_label)s)
        ORDER BY l.id, r.id
        """,
        named,
        _NamedLabel,
    )
    return [*kept, *extra]


async def prospects(
    conn: Connection, line_ids: Sequence[CarrierInvoiceLineId]
) -> dict[CarrierInvoiceLineId, Prospect]:
    """For the page and for the steps below. A line left out names no label of a
    shipment that has one."""
    rates: dict[MarketLoadId, tuple[FxRate, ...]] = {}
    found: dict[CarrierInvoiceLineId, Prospect] = {}
    for label in await _named_labels(conn, line_ids):
        if label.market_load_id not in rates:
            rates[label.market_load_id] = await read_fx_rates(
                conn, label.market_load_id
            )
        per_unit = chained_rate(
            rates[label.market_load_id], label.currency, label.quote_currency
        )
        found[label.line_id] = (
            "no_rate" if isinstance(per_unit, FxMissing) else "being_matched"
        )
    return found


@dataclass(frozen=True)
class _LineAccount:
    account_id: CarrierAccountId
    carrier: CarrierCode


async def _lock_line(
    conn: Connection, line_id: CarrierInvoiceLineId
) -> _OpenLine | None:
    """The line under its row lock, unless it has left suspense. A caller that
    holds a shipment's lock too took that one first."""
    line = await fetch_one(
        conn,
        """
        SELECT l.id, l.line_no, l.tracking_number, i.vendor_invoice_no, i.currency,
               i.invoiced_on
        FROM carrier_invoice_line l
        JOIN carrier_invoice i ON i.id = l.invoice_id
        WHERE l.id = %(line)s
        FOR UPDATE OF l
        """,
        {"line": line_id},
        _OpenLine,
    )
    if line is None:
        return None
    left = await has_row(
        conn,
        """
        SELECT 1 FROM carrier_invoice_line l
        WHERE l.id = %(line)s
          AND (EXISTS (SELECT 1 FROM carrier_invoice_line_match m
                       WHERE m.line_id = l.id)
               OR EXISTS (SELECT 1 FROM carrier_invoice_line_taken t
                          WHERE t.line_id = l.id))
        """,
        {"line": line_id},
    )
    return None if left else line


async def _account_of(conn: Connection, line_id: CarrierInvoiceLineId) -> _LineAccount:
    return await one_row(
        conn,
        """
        SELECT a.id AS account_id, a.carrier
        FROM carrier_invoice_line l
        JOIN carrier_invoice i ON i.id = l.invoice_id
        JOIN carrier_account a ON a.id = i.account_id
        WHERE l.id = %(line)s
        """,
        {"line": line_id},
        _LineAccount,
    )


async def _an_extra_label_of(
    conn: Connection, line: _OpenLine, account_id: CarrierAccountId
) -> ShipmentId | None:
    """The shipment of this carrier account that the line's number was an extra
    label of, labelled or not."""
    found = await maybe_value(
        conn,
        """
        SELECT s.id
        FROM carrier_request r
        JOIN shipment s ON s.id = r.shipment_id
        WHERE r.target_tracking_number = %(number)s
          AND s.carrier_account_id = %(account)s
        ORDER BY s.id, r.id LIMIT 1
        """,
        {"number": line.tracking_number, "account": account_id},
        uuid.UUID,
    )
    return None if found is None else ShipmentId(found)


@dataclass(frozen=True)
class LineLinked:
    pass


type NotLinkedReason = (
    Literal[
        "not_in_suspense",  # matched or taken, by someone else or a minute ago
        "another_carriers",
        "still_booking",  # its label, and so what the line clears, may yet come
        "being_cancelled",  # whether it clears anything is the carrier's answer
        "anothers_label",  # the number is an extra label of another shipment
    ]
    | Prospect
)


@dataclass(frozen=True)
class NotLinked:
    reason: NotLinkedReason


async def link_line(
    conn: Connection,
    shipment: LockedShipment,
    line_id: CarrierInvoiceLineId,
    actor: Actor,
    now: datetime,
    rng: random.Random,
) -> LineLinked | NotLinked:
    """A person says the line is for this shipment: booked as the match would,
    with the person as actor. It clears what we held only for a shipment that has
    its label, and not if it names an extra one: without a label nothing was sent,
    and what we hold waits for the label that is, or went back to the buyer."""
    line = await _lock_line(conn, line_id)
    if line is None:
        return NotLinked("not_in_suspense")
    prospect = (await prospects(conn, [line_id])).get(line_id)
    if prospect is not None:
        return NotLinked(prospect)
    account = await _account_of(conn, line_id)
    if shipment.carrier_account_id != account.account_id:
        return NotLinked("another_carriers")
    match shipment.booking_state:
        case BookingState.BOOKING | BookingState.DEDUPLICATING:
            return NotLinked("still_booking")
        case BookingState.CANCELLING:
            return NotLinked("being_cancelled")
        case BookingState.LABELLED:
            labelled = True
        case (
            BookingState.LABEL_FAILED
            | BookingState.NEEDS_PERSON
            | BookingState.CANCELLED
        ):
            labelled = False
    extra_of = await _an_extra_label_of(conn, line, account.account_id)
    if extra_of is not None and extra_of != shipment.id:
        return NotLinked("anothers_label")
    uncleared = await _uncleared(conn, shipment)
    fx_rates = await read_fx_rates(conn, uncleared.load_id)
    per_unit = chained_rate(fx_rates, line.currency, uncleared.currency)
    if isinstance(per_unit, FxMissing):
        return NotLinked("no_rate")
    rate = 1 / per_unit
    clears = labelled and extra_of is None
    outcomes = line_outcomes(
        await _group_bills(conn, line), uncleared.groups if clears else (), rate
    )
    await _book_line(
        conn, shipment, line, outcomes, rate, uncleared.load_id, actor, now, rng
    )
    return LineLinked()


@dataclass(frozen=True)
class LineTaken:
    pass


type NotTakenReason = Literal[
    "not_in_suspense",
    "being_matched",
    "a_merchants_cause",  # no merchant is known
    "note_missing",
]


@dataclass(frozen=True)
class NotTaken:
    reason: NotTakenReason


async def take_line(
    conn: Connection,
    line_id: CarrierInvoiceLineId,
    cause: VarianceCause,
    note: str,
    actor: Actor,
    now: datetime,
    rng: random.Random,
) -> LineTaken | NotTaken:
    """A person says the line is for no shipment, or one it cannot be linked to,
    and that we bear it. For good: a label booked later does not match it."""
    if merchant_caused(cause):
        return NotTaken("a_merchants_cause")
    if unexplained(cause, note):
        return NotTaken("note_missing")
    line = await _lock_line(conn, line_id)
    if line is None:
        return NotTaken("not_in_suspense")
    if (await prospects(conn, [line_id])).get(line_id) == "being_matched":
        return NotTaken("being_matched")
    await conn.execute(
        """
        INSERT INTO carrier_invoice_line_taken
          (line_id, cause, note, actor_kind, actor_id, taken_at)
        VALUES (%(line)s, %(cause)s, %(note)s, %(actor_kind)s, %(actor_id)s, %(now)s)
        """,
        {
            "line": line_id,
            "cause": cause,
            "note": note,
            "actor_kind": actor.kind,
            "actor_id": actor.id,
            "now": now,
        },
    )
    billed = await one_value(
        conn,
        "SELECT coalesce(sum(amount_minor), 0)::bigint FROM carrier_invoice_charge"
        " WHERE line_id = %(line)s",
        {"line": line_id},
        int,
    )
    entry = taken_entry(
        line.id,
        line.vendor_invoice_no,
        line.line_no,
        line.invoiced_on,
        (await _account_of(conn, line_id)).carrier,
        Money(billed, line.currency),
        actor,
        now,
        rng,
    )
    if entry is not None:
        await record_entry(conn, entry)
    return LineTaken()

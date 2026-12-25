"""Which shipment a carrier's line is for, and what it clears
(docs/design-carrier-invoices.md §5, §6):

    carrier_invoice_line_match (on a line read, and on a label booked): under
        the shipment's row lock, every line not matched yet that names its label
        or an extra label of its that we cancelled. Each is booked out of
        suspense, clears what we held for the groups it is the first to bill, and
        opens a variance_case per difference, with carrier_invoice_line_matched

Either side may come first: each one's fact runs the match, so whichever commits
second sees both. Only a labelled shipment is matched: from then on its label and
the extra ones are settled, so both sides give the same answer.

A line is matched once and a shipment's group cleared once by their primary keys,
besides the lock. Persistence functions take the connection first and never
commit.
"""

import random
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime
from fractions import Fraction

from messaging_kit.outcome import Applied, ConsumerOutcome, Stale
from postgresql_kit.rows import fetch_all, maybe_value, one_row

from mor.audit import Actor, ActorKind
from mor.carrier_invoices.clearing import (
    CLEARING_ROUNDING,
    GroupBill,
    GroupOutcome,
    HeldGroup,
    held_groups,
    line_outcomes,
)
from mor.carrier_invoices.entries import line_entry
from mor.carriers.port import ChargeGroup
from mor.checkout.quotes import read_made_quote
from mor.db.connect import Connection
from mor.ids import (
    ActorId,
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
from mor.markets.store import read_fx_rates
from mor.messaging.facts import CarrierInvoiceLineMatchedV1
from mor.messaging.store import append_fact
from mor.money.amount import Money
from mor.money.currency import Currency
from mor.shipments.records import BookingState, LockedShipment


MATCHER = Actor(ActorKind.SYSTEM, ActorId("carrier_invoice_line_match"))


async def billed_shipment(
    conn: Connection, line_id: CarrierInvoiceLineId
) -> ShipmentId | None:
    """The labelled shipment whose label the line names, or else whose cancelled
    extra label; none yet, or a line that names no label of ours."""
    kept = await maybe_value(
        conn,
        """
        SELECT s.id
        FROM carrier_invoice_line l
        JOIN carrier_invoice i ON i.id = l.invoice_id
        JOIN shipment s ON s.carrier_account_id = i.account_id
                       AND s.tracking_number = l.tracking_number
        WHERE l.id = %(line)s AND s.booking_state = %(labelled)s
        ORDER BY s.id LIMIT 1
        """,
        {"line": line_id, "labelled": BookingState.LABELLED},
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
        WHERE l.id = %(line)s AND s.booking_state = %(labelled)s
          AND EXISTS (SELECT 1 FROM carrier_request r
                      WHERE r.shipment_id = s.id
                        AND r.target_tracking_number = l.tracking_number)
        ORDER BY s.id LIMIT 1
        """,
        {"line": line_id, "labelled": BookingState.LABELLED},
        uuid.UUID,
    )
    return None if extra is None else ShipmentId(extra)


@dataclass(frozen=True, kw_only=True)
class _OpenLine:
    id: CarrierInvoiceLineId
    line_no: int
    tracking_number: TrackingNumber
    vendor_invoice_no: CarrierInvoiceNo
    currency: Currency
    invoiced_on: date


async def _open_lines(conn: Connection, shipment: LockedShipment) -> list[_OpenLine]:
    """The lines that name one of the shipment's labels and are not matched, the
    earliest invoice first."""
    return await fetch_all(
        conn,
        """
        SELECT l.id, l.line_no, l.tracking_number, i.vendor_invoice_no, i.currency,
               i.invoiced_on
        FROM carrier_invoice_line l
        JOIN carrier_invoice i ON i.id = l.invoice_id
        WHERE i.account_id = %(account)s
          AND (l.tracking_number = %(kept)s
               OR l.tracking_number IN (
                 SELECT r.target_tracking_number FROM carrier_request r
                 WHERE r.shipment_id = %(shipment)s))
          AND NOT EXISTS (SELECT 1 FROM carrier_invoice_line_match m
                          WHERE m.line_id = l.id)
        ORDER BY i.invoiced_on, i.vendor_invoice_no, l.line_no, l.id
        """,
        {
            "account": shipment.carrier_account_id,
            "kept": shipment.tracking_number,
            "shipment": shipment.id,
        },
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
    the currency it was quoted in."""

    currency: Currency
    groups: tuple[HeldGroup, ...]


async def _uncleared(conn: Connection, shipment: LockedShipment) -> _Uncleared:
    paid = await one_row(
        conn,
        "SELECT quote_id, option_no FROM order_ WHERE id = %(order)s",
        {"order": shipment.order_id},
        _PaidOption,
    )
    quote = await read_made_quote(conn, paid.quote_id)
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
    return _Uncleared(quote.currency, tuple(open_groups))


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
    now: datetime,
    rng: random.Random,
) -> None:
    await conn.execute(
        """
        INSERT INTO variance_case
          (id, line_id, charge_group, shipment_id, difference_minor, currency,
           opened_at)
        VALUES (%(id)s, %(line)s, %(charge_group)s, %(shipment)s,
                %(difference_minor)s, %(currency)s, %(now)s)
        """,
        {
            "id": VarianceCaseId(new_uuid7(now, rng)),
            "line": line_id,
            "charge_group": group,
            "shipment": shipment_id,
            "difference_minor": difference.amount_minor,
            "currency": difference.currency,
            "now": now,
        },
    )


async def _book_line(
    conn: Connection,
    shipment: LockedShipment,
    line: _OpenLine,
    outcomes: Sequence[GroupOutcome],
    rate: Fraction,
    actor: Actor,
    now: datetime,
    rng: random.Random,
) -> None:
    """The line is the shipment's: recorded, booked, and a case opened for each
    difference. Read unmatched under the shipment's lock."""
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
                shipment.market_load_id,
            )
        if outcome.difference.amount_minor != 0:
            await _open_case(
                conn, shipment.id, line.id, outcome.group, outcome.difference, now, rng
            )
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
    assert shipment.booking_state == BookingState.LABELLED, shipment.id
    lines = await _open_lines(conn, shipment)
    if not lines:
        return Stale()
    uncleared = await _uncleared(conn, shipment)
    open_groups = uncleared.groups
    fx_rates = await read_fx_rates(conn, shipment.market_load_id)
    matched = False
    for line in lines:
        # Asked the way the quote converted the carrier's price, then inverted:
        # the other way could run another chain of rates.
        per_unit = chained_rate(fx_rates, line.currency, uncleared.currency)
        if isinstance(per_unit, FxMissing):
            continue
        rate = 1 / per_unit
        # A cancelled extra label's line clears nothing.
        kept = line.tracking_number == shipment.tracking_number
        bills = await _group_bills(conn, line)
        outcomes = line_outcomes(bills, open_groups if kept else (), rate)
        await _book_line(conn, shipment, line, outcomes, rate, MATCHER, now, rng)
        open_groups = _still_open(open_groups, outcomes)
        matched = True
    return Applied() if matched else Stale()

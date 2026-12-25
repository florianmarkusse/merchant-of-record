"""A carrier invoice's journal entries (docs/design-carrier-invoices.md §4, §5).
Pure.

an invoice, whatever its lines turn out to be, in its currency:
  Dr carrier_suspense:{carrier}   the sum of its lines, as rounded
  Cr carrier_payable:{carrier}    the same (a credit note the other way)

a line matched to a shipment, for each group it bills:
  currency we held it in:
    Dr shipping_payable or duties_payable   what we held
    Cr fx_position                          the same
  the invoice's currency:
    Dr fx_position                          what we held, converted
    Dr/Cr carrier_variance:{carrier}        the difference
    Cr carrier_suspense:{carrier}           what was billed
  In one currency the two `fx_position` lines are left out.
"""

import random
from datetime import UTC, date, datetime, time

from mor.audit import Actor
from mor.carrier_invoices.clearing import GroupOutcome, HeldGroup
from mor.carriers.port import CarrierInvoice, ChargeGroup
from mor.ids import (
    CarrierAccountId,
    CarrierCode,
    CarrierInvoiceLineId,
    CarrierInvoiceNo,
    JournalKey,
)
from mor.ledger.account import (
    Account,
    CarrierPayable,
    CarrierSuspense,
    CarrierVariance,
    DutiesPayable,
    FxPosition,
    ShippingPayable,
)
from mor.ledger.entry import JournalEntry, Line, build_entry, credit, debit
from mor.money.amount import Money


def invoice_key(
    account_id: CarrierAccountId, vendor_invoice_no: CarrierInvoiceNo
) -> JournalKey:
    return JournalKey(f"carrier-invoice:{account_id}:{vendor_invoice_no}")


def line_key(line_id: CarrierInvoiceLineId) -> JournalKey:
    return JournalKey(f"carrier-line:{line_id}")


def _invoice_day(invoiced_on: date) -> datetime:
    """The start of the invoice's day, in UTC: a carrier dates by day."""
    return datetime.combine(invoiced_on, time(), UTC)


def billed_minor(bill: CarrierInvoice) -> int:
    """What its lines come to, each charge as rounded: what we book. The stated
    total is only compared with them (`total_gap`)."""
    billed = 0
    for line in bill.lines:
        for charge in line.charges:
            billed += charge.amount_minor
    return billed


def invoice_entry(
    account_id: CarrierAccountId,
    carrier: CarrierCode,
    bill: CarrierInvoice,
    actor: Actor,
    now: datetime,
    rng: random.Random,
) -> JournalEntry | None:
    """None when the lines come to nothing."""
    billed = billed_minor(bill)
    if billed == 0:
        return None
    size = Money(abs(billed), bill.currency)
    lines: list[Line]
    if billed > 0:
        lines = [
            debit(CarrierSuspense(carrier), size),
            credit(CarrierPayable(carrier), size),
        ]
    else:
        lines = [
            debit(CarrierPayable(carrier), size),
            credit(CarrierSuspense(carrier), size),
        ]
    return build_entry(
        invoice_key(account_id, bill.vendor_invoice_no),
        f"carrier invoice {bill.vendor_invoice_no}",
        _invoice_day(bill.invoiced_on),
        actor,
        lines,
        now,
        rng,
    )


def held_account(held: HeldGroup, carrier: CarrierCode) -> Account:
    """Where the capture booked it (`mor.orders.posting`)."""
    match held.group:
        case ChargeGroup.CARRIAGE:
            return ShippingPayable(carrier)
        case ChargeGroup.DUTY_PAID_FEE | ChargeGroup.BORDER:
            return DutiesPayable(carrier)


def _post(lines: list[Line], account: Account, amount: Money) -> None:
    """Debit a positive amount, credit a negative one, skip zero."""
    if amount.amount_minor > 0:
        lines.append(debit(account, amount))
    elif amount.amount_minor < 0:
        lines.append(credit(account, Money(-amount.amount_minor, amount.currency)))


def line_entry(
    line_id: CarrierInvoiceLineId,
    vendor_invoice_no: CarrierInvoiceNo,
    line_no: int,
    invoiced_on: date,
    carrier: CarrierCode,
    outcomes: tuple[GroupOutcome, ...],
    actor: Actor,
    now: datetime,
    rng: random.Random,
) -> JournalEntry | None:
    """A matched line leaves suspense. Effective on the invoice's day, as what it
    takes out of suspense was. None when no group comes to anything."""
    lines: list[Line] = []
    for outcome in outcomes:
        currency = outcome.billed.currency
        cleared = outcome.cleared
        if cleared is not None:
            held = cleared.held.amount
            _post(lines, held_account(cleared.held, carrier), held)
            if held.currency != currency:
                _post(lines, FxPosition(), Money(-held.amount_minor, held.currency))
                _post(lines, FxPosition(), cleared.converted)
        _post(lines, CarrierVariance(carrier), outcome.difference)
        _post(
            lines,
            CarrierSuspense(carrier),
            Money(-outcome.billed.amount_minor, currency),
        )
    if not lines:
        return None
    return build_entry(
        line_key(line_id),
        f"line {line_no} of carrier invoice {vendor_invoice_no}",
        _invoice_day(invoiced_on),
        actor,
        lines,
        now,
        rng,
    )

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

a line's clearing undone, as its label was cancelled after all, for each group: the
reverse, so that what we held can go back to the buyer
  currency we held it in:
    Dr fx_position                          what we held
    Cr shipping_payable or duties_payable   the same
  the invoice's currency:
    Dr carrier_variance:{carrier}           what we held, converted
    Cr fx_position                          the same
  In one currency the two `fx_position` lines are left out.

a line that is nobody's, taken as ours, under the key its match would have had:
  Dr carrier_variance:{carrier}   what was billed
  Cr carrier_suspense:{carrier}   the same

a difference the merchant bears (a credit the other way):
  the invoice's currency:
    Dr fx_position                  the difference
    Cr carrier_variance:{carrier}   the same
  the merchant's currency:
    Dr merchant_payable:{merchant}  the same, converted
    Cr fx_position                  the same
  In one currency the two `fx_position` lines are left out. The next decision on
  the case first books the reverse of it.
"""

import random
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time

from mor.audit import Actor
from mor.carrier_invoices.attribution import PassedOn
from mor.carrier_invoices.clearing import GroupOutcome, HeldChargeGroup
from mor.carriers.port import CarrierInvoice, ChargeGroup
from mor.ids import (
    CarrierAccountId,
    CarrierCode,
    CarrierInvoiceLineId,
    CarrierInvoiceNo,
    JournalKey,
    MerchantId,
    OrderId,
    ShipmentId,
    VarianceCaseId,
)
from mor.ledger.account import (
    Account,
    CarrierPayable,
    CarrierSuspense,
    CarrierVariance,
    DutiesPayable,
    FxPosition,
    MerchantPayable,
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


def held_account(group: HeldChargeGroup, carrier: CarrierCode) -> Account:
    """Where the capture booked it (`mor.orders.posting`)."""
    match group:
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
            _post(lines, held_account(cleared.held.group, carrier), held)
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


@dataclass(frozen=True)
class UndoneClearing:
    group: HeldChargeGroup
    held: Money
    converted: Money  # in the invoice's currency


def undone_entry(
    shipment_id: ShipmentId,
    carrier: CarrierCode,
    undone: Sequence[UndoneClearing],
    actor: Actor,
    now: datetime,
    rng: random.Random,
) -> JournalEntry:
    """Effective now: the bill was right to clear it until the label was cancelled."""
    lines: list[Line] = []
    for clearing in undone:
        held = clearing.held
        converted = clearing.converted
        _post(
            lines,
            held_account(clearing.group, carrier),
            Money(-held.amount_minor, held.currency),
        )
        if held.currency != converted.currency:
            _post(lines, FxPosition(), held)
            _post(
                lines,
                FxPosition(),
                Money(-converted.amount_minor, converted.currency),
            )
        _post(lines, CarrierVariance(carrier), converted)
    return build_entry(
        JournalKey(f"carrier-undone:{shipment_id}"),
        f"what was billed of cancelled shipment {shipment_id}",
        now,
        actor,
        lines,
        now,
        rng,
    )


def taken_entry(
    line_id: CarrierInvoiceLineId,
    vendor_invoice_no: CarrierInvoiceNo,
    line_no: int,
    invoiced_on: date,
    carrier: CarrierCode,
    billed: Money,
    actor: Actor,
    now: datetime,
    rng: random.Random,
) -> JournalEntry | None:
    """A line of no shipment leaves suspense as our cost, effective as a matched
    one is. None when it comes to nothing."""
    if billed.amount_minor == 0:
        return None
    lines: list[Line] = []
    _post(lines, CarrierVariance(carrier), billed)
    _post(lines, CarrierSuspense(carrier), Money(-billed.amount_minor, billed.currency))
    return build_entry(
        line_key(line_id),
        f"line {line_no} of carrier invoice {vendor_invoice_no}, taken as ours",
        _invoice_day(invoiced_on),
        actor,
        lines,
        now,
        rng,
    )


def _borne_by_merchant(
    passed: PassedOn, carrier: CarrierCode, merchant_id: MerchantId
) -> list[Line]:
    out = passed.of_difference
    charged = passed.merchant
    lines: list[Line] = []
    if out.currency != charged.currency:
        _post(lines, FxPosition(), out)
    _post(lines, CarrierVariance(carrier), Money(-out.amount_minor, out.currency))
    _post(lines, MerchantPayable(merchant_id), charged)
    if out.currency != charged.currency:
        _post(lines, FxPosition(), Money(-charged.amount_minor, charged.currency))
    return lines


def decision_entry(
    case_id: VarianceCaseId,
    number: int,
    passed: PassedOn,
    carrier: CarrierCode,
    order_id: OrderId,
    merchant_id: MerchantId,
    actor: Actor,
    now: datetime,
    rng: random.Random,
) -> JournalEntry:
    """Decision `number` makes the merchant bear it, from the moment it is taken."""
    return build_entry(
        JournalKey(f"variance:{case_id}:{number}"),
        f"decision {number} on variance case {case_id}: the merchant's",
        now,
        actor,
        _borne_by_merchant(passed, carrier, merchant_id),
        now,
        rng,
        order_id=order_id,
    )


def reversal_entry(
    case_id: VarianceCaseId,
    number: int,
    passed: PassedOn,
    carrier: CarrierCode,
    order_id: OrderId,
    merchant_id: MerchantId,
    actor: Actor,
    now: datetime,
    rng: random.Random,
) -> JournalEntry:
    """What decision `number` booked, `passed`, undone by the one after it."""
    out = passed.of_difference
    charged = passed.merchant
    undone = PassedOn(
        Money(-out.amount_minor, out.currency),
        Money(-charged.amount_minor, charged.currency),
    )
    return build_entry(
        JournalKey(f"variance:{case_id}:{number}:reversed"),
        f"decision {number} on variance case {case_id} reversed",
        now,
        actor,
        _borne_by_merchant(undone, carrier, merchant_id),
        now,
        rng,
        order_id=order_id,
    )

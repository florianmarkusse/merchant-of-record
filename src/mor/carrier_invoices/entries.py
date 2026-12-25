"""A carrier invoice's journal entry (docs/design-carrier-invoices.md §4). Pure.

an invoice, whatever its lines turn out to be, in its currency:
  Dr carrier_suspense:{carrier}   the sum of its lines, as rounded
  Cr carrier_payable:{carrier}    the same (a credit note the other way)
"""

import random
from datetime import UTC, datetime, time

from mor.audit import Actor
from mor.carriers.port import CarrierInvoice
from mor.ids import CarrierAccountId, CarrierCode, CarrierInvoiceNo, JournalKey
from mor.ledger.account import CarrierPayable, CarrierSuspense
from mor.ledger.entry import JournalEntry, Line, build_entry, credit, debit
from mor.money.amount import Money


def invoice_key(
    account_id: CarrierAccountId, vendor_invoice_no: CarrierInvoiceNo
) -> JournalKey:
    return JournalKey(f"carrier-invoice:{account_id}:{vendor_invoice_no}")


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
    """None when the lines come to nothing. Effective at the start of the
    invoice's day, in UTC: a carrier dates by day."""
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
        datetime.combine(bill.invoiced_on, time(), UTC),
        actor,
        lines,
        now,
        rng,
    )

"""The fake carrier's invoices (docs/design-carrier-invoices.md §8), beside its
labels (`mor.dev_vendors.carrier`, whose `A` this is):

    POST A/invoices             {"faults"?: [...]}: bill every live label not
                                 billed yet
         201 {"invoices": [{"number", "kind": transport|customs}]}
         409 {"error": "nothing_to_bill" | "fault_not_possible", "detail"}
    GET  A/invoices/{number}    the invoice's CSV file, its newest version

A cut makes a transport invoice with the freight, the surcharges and the fee
for paying duties, and a customs invoice with the duty and the import tax of
the labels booked duties paid: one pair per currency the labels are priced in.
Freight and surcharges are what `POST A/rates` answers for the same parcel.
Duty is 10% of the goods' value and import tax 8% of value and duty, at the
carrier's own exchange rates (`VND_PER_UNIT`).

The columns are those of DHL Express's MyBill files, by the header rows it
publishes (transport and customs, read 25-Dec-2026). The published header is
quoted twice over, taken here as a slip of the sample. No filled-in file is
published, so what a real one holds is assumed here, for the real module to
check:

- `Line Type` is `I` for the invoice's own row, first, with its total, and `S`
  for every other row, each a line;
- amounts are plain decimals with a point and two decimals in every currency,
  so finer than ours in VND; dates are `2027-01-31`, weights kilos;
- `XCn Total` is the charge less its discount plus its tax, and a row's total
  the sum of its weight charge, invoice fee and extra charges with their tax;
- a credit note is an invoice of its own with negative amounts, naming the
  one it corrects in `Original Invoice Number`;
- a fee for no shipment is a line without a `Shipment Number`.

What the fake never fills in stays empty: names and addresses, `Other
Charges`, the discounts, `Tax Adjustment`, the statistical values.

Faults, any of them in one cut (`InvoiceFault`). One about a label takes the
first one billed; one that finds nothing to work on refuses the whole cut:

    heavier_weight      the carrier measured over twice our weight, and bills it
    unlisted_surcharge  a remote area surcharge its rate call never named
    higher_duty         half as much duty again
    unknown_label       a line for a label nobody made
    no_label            an invoice fee
    unknown_code        a charge code no list has
    cancelled_label     the cancelled labels are billed as if they were live
    second_bill         the first label billed before is billed again
    credit_note         the newest invoice that is no credit note, credited whole
    wrong_total         an invoice's total is not the sum of its lines
    changed_content     the newest invoice's number again, a charge changed
"""

import csv
import io
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from typing import Literal

import msgspec
from conventions_core.dates import iso_day
from postgresql_kit.connection import Connect, transaction
from postgresql_kit.rows import fetch_all, fetch_one, one_value
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import Route

from mor.dev_vendors.answers import json_answer
from mor.dev_vendors.bank import iso_exponent
from mor.dev_vendors.carrier import (
    VND_PER_UNIT,
    FakeRate,
    Flavour,
    billed_half_kilos,
    error_answer,
    flavour_of,
    new_id,
    price_parts,
    rate_for,
)
from mor.dev_vendors.connection import FakeConnection


type InvoiceFault = Literal[
    "heavier_weight",
    "unlisted_surcharge",
    "higher_duty",
    "unknown_label",
    "no_label",
    "unknown_code",
    "cancelled_label",
    "second_bill",
    "credit_note",
    "wrong_total",
    "changed_content",
]
INVOICE_FAULTS: tuple[InvoiceFault, ...] = (
    "heavier_weight",
    "unlisted_surcharge",
    "higher_duty",
    "unknown_label",
    "no_label",
    "unknown_code",
    "cancelled_label",
    "second_bill",
    "credit_note",
    "wrong_total",
    "changed_content",
)
type InvoiceKind = Literal["transport", "customs"]

PAYMENT_TERMS_DAYS = 30
DUTY_PERCENT = 10
IMPORT_TAX_PERCENT = 8
SERVICE_TAX_PERCENT = 8  # on the fee for paying duties
DUTY_PAID_FEE_VND = 400_000
INVOICE_FEE_VND = 50_000
REMOTE_AREA_VND = 600_000
UNKNOWN_CHARGE_VND = 70_000
UNKNOWN_LABEL_VND = 450_000
SLIP_HUNDREDTHS = 10_000  # what a wrong total or a changed charge is off by

# A charge of these codes has a column of its own; any other is an extra charge.
WEIGHT_CHARGE = "Weight Charge"
INVOICE_FEE = "Invoice Fee"

COLUMNS: tuple[str, ...] = (
    "Line Type",
    "Billing Source",
    "Original Invoice Number",
    "Invoice Number",
    "Station Code",
    "Invoice Identifier",
    "Invoice Type",
    "Invoice Date",
    "Payment Terms",
    "Due Date",
    "Parent Account",
    "Billing Account",
    "Billing Account Name",
    "Billing Account Name (Additional)",
    "Billing Address 1",
    "Billing Address 2",
    "Billing Address 3",
    "Billing Postcode",
    "Billing City",
    "Billing State/Province",
    "Billing Country Code",
    "Billing Contact",
    "VAT Number",
    "Shipment Number",
    "Shipment Date",
    "Country Specific Label",
    "Country Specific Value",
    "Shipment Reference 1",
    "Shipment Reference 2",
    "Shipment Reference 3",
    "Product",
    "Product Name",
    "Pieces",
    "Origin",
    "Orig Name",
    "Orig Country Code",
    "Orig Country Name",
    "Senders Name",
    "Senders Address 1",
    "Senders Address 2",
    "Senders Address 3",
    "Senders Postcode",
    "Senders City",
    "Senders State/Province",
    "Senders Country",
    "Senders Contact",
    "Destination",
    "Dest Name",
    "Dest Country Code",
    "Dest Country Name",
    "Receivers Name",
    "Receivers Address 1",
    "Receivers Address 2",
    "Receivers Address 3",
    "Receivers Postcode",
    "Receivers City",
    "Receivers State/Province",
    "Receivers Country",
    "Receivers Contact",
    "Proof of Delivery/Name",
    "Description of Contents",
    "Event Description",
    "Dimensions",
    "Cust Scale Weight (A)",
    "DHL Scale Weight (B)",
    "Cust Vol Weight (V)",
    "DHL Vol Weight (W)",
    "Weight Flag",
    "Weight (kg)",
    "Currency",
    "Total amount (excl. VAT)",
    "Total amount (incl. VAT)",
    "Tax Code",
    "Total Tax",
    "Tax Adjustment",
    INVOICE_FEE,
    WEIGHT_CHARGE,
    "Weight Tax (VAT)",
    "Other Charges 1",
    "Other Charges 1 Amount",
    "Other Charges 2",
    "Other Charges 2 Amount",
    "Discount 1",
    "Discount 1 Amount",
    "Discount 2",
    "Discount 2 Amount",
    "Discount 3",
    "Discount 3 Amount",
    "Total Extra Charges (XC)",
    "Total Extra Charges Tax",
)
EXTRA_CHARGE_FIELDS = ("Code", "Name", "Charge", "Tax Code", "Tax", "Discount", "Total")
CUSTOMS_COLUMNS = (
    "Import Date",
    "Statistical Value XC7",
    "Statistical Value XC8",
    "Statistical Value XC9",
    "Percentage XC7",
    "Percentage XC8",
    "Percentage XC9",
    "Declaration VAT Number",
)


class CutBody(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    faults: list[InvoiceFault] = []


class CutInvoice(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    number: str
    kind: InvoiceKind


class CutAnswer(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    invoices: list[CutInvoice]


@dataclass(frozen=True, kw_only=True)
class FakeCharge:
    """In hundredths of the currency's major unit, whatever the currency."""

    code: str
    name: str
    net_hundredths: int
    tax_hundredths: int


@dataclass(frozen=True, kw_only=True)
class FakeLine:
    """The weights are None on a line for no parcel."""

    tracking_number: str | None
    service: str
    weight_g: int | None
    volumetric_weight_g: int | None
    measured_weight_g: int | None
    charges: tuple[FakeCharge, ...]


@dataclass(frozen=True, kw_only=True)
class FakeInvoice:
    number: str
    version: int
    kind: InvoiceKind
    original_number: str | None
    currency: str
    total_hundredths: int
    invoiced_on: date
    due_on: date
    lines: tuple[FakeLine, ...]


# --- the file -------------------------------------------------------------


def file_columns(kind: InvoiceKind) -> tuple[str, ...]:
    match kind:
        case "transport":
            extra_charges = 9
            last: tuple[str, ...] = ()
        case "customs":
            extra_charges = 11
            last = CUSTOMS_COLUMNS
    names = list(COLUMNS)
    for number in range(1, extra_charges + 1):
        for field in EXTRA_CHARGE_FIELDS:
            names.append(f"XC{number} {field}")
    names.extend(last)
    return tuple(names)


def _amount(hundredths: int) -> str:
    sign = "-" if hundredths < 0 else ""
    whole, part = divmod(abs(hundredths), 100)
    return f"{sign}{whole}.{part:02d}"


def _kilos(grams: int | None) -> str:
    if grams is None:
        return ""
    return f"{grams // 1000}.{grams % 1000:03d}"


def _line_total(line: FakeLine) -> int:
    total = 0
    for charge in line.charges:
        total += charge.net_hundredths + charge.tax_hundredths
    return total


def _billed_weight_g(line: FakeLine) -> int | None:
    if line.weight_g is None or line.volumetric_weight_g is None:
        return None
    weighed = max(line.weight_g, line.measured_weight_g or 0)
    return billed_half_kilos(weighed, line.volumetric_weight_g) * 500


def _shared_cells(cut_invoice: FakeInvoice) -> dict[str, str]:
    """What every row of an invoice repeats."""
    return {
        "Invoice Number": cut_invoice.number,
        "Original Invoice Number": cut_invoice.original_number or "",
        "Invoice Type": cut_invoice.kind,
        "Invoice Date": iso_day(cut_invoice.invoiced_on),
        "Payment Terms": f"{PAYMENT_TERMS_DAYS} days",
        "Due Date": iso_day(cut_invoice.due_on),
        "Currency": cut_invoice.currency,
    }


def _line_cells(line: FakeLine) -> dict[str, str]:
    cells = {
        "Line Type": "S",
        "Shipment Number": line.tracking_number or "",
        "Product Name": line.service,
        "Cust Scale Weight (A)": _kilos(line.weight_g),
        "DHL Scale Weight (B)": _kilos(line.measured_weight_g),
        "Cust Vol Weight (V)": _kilos(line.volumetric_weight_g),
        "Weight (kg)": _kilos(_billed_weight_g(line)),
    }
    net = 0
    tax = 0
    extra_net = 0
    extra_tax = 0
    extra_charges = 0
    for charge in line.charges:
        net += charge.net_hundredths
        tax += charge.tax_hundredths
        match charge.code:
            case "Weight Charge":
                cells[WEIGHT_CHARGE] = _amount(charge.net_hundredths)
                cells["Weight Tax (VAT)"] = _amount(charge.tax_hundredths)
            case "Invoice Fee":
                assert charge.tax_hundredths == 0, "the file has no column for it"
                cells[INVOICE_FEE] = _amount(charge.net_hundredths)
            case _:
                extra_charges += 1
                extra_net += charge.net_hundredths
                extra_tax += charge.tax_hundredths
                extra = f"XC{extra_charges}"
                cells[f"{extra} Code"] = charge.code
                cells[f"{extra} Name"] = charge.name
                cells[f"{extra} Charge"] = _amount(charge.net_hundredths)
                cells[f"{extra} Tax"] = _amount(charge.tax_hundredths)
                cells[f"{extra} Discount"] = _amount(0)
                cells[f"{extra} Total"] = _amount(
                    charge.net_hundredths + charge.tax_hundredths
                )
    cells["Total amount (excl. VAT)"] = _amount(net)
    cells["Total amount (incl. VAT)"] = _amount(net + tax)
    cells["Total Tax"] = _amount(tax)
    cells["Total Extra Charges (XC)"] = _amount(extra_net)
    cells["Total Extra Charges Tax"] = _amount(extra_tax)
    return cells


def invoice_file(cut_invoice: FakeInvoice) -> bytes:
    """The invoice as the portal hands it out. More extra charges than the
    kind has columns for raise."""
    out = io.StringIO()
    writer = csv.DictWriter(
        out, file_columns(cut_invoice.kind), restval="", lineterminator="\r\n"
    )
    writer.writeheader()
    shared = _shared_cells(cut_invoice)
    writer.writerow(
        {
            **shared,
            "Line Type": "I",
            "Total amount (incl. VAT)": _amount(cut_invoice.total_hundredths),
        }
    )
    for line in cut_invoice.lines:
        writer.writerow({**shared, **_line_cells(line)})
    return out.getvalue().encode("utf-8")


# --- pricing --------------------------------------------------------------


@dataclass(frozen=True, kw_only=True)
class _BilledLabel:
    tracking_number: str
    service: str
    destination: str
    cancelled: bool
    weight_g: int
    volumetric_weight_g: int
    duties_paid: bool
    goods_value_vnd: int


def _from_vnd(amount_vnd: int, currency: str) -> int:
    """Dong as hundredths of `currency`, rounded down."""
    return amount_vnd * 100 // VND_PER_UNIT[currency]


def _untaxed(code: str, name: str, hundredths: int) -> FakeCharge:
    return FakeCharge(code=code, name=name, net_hundredths=hundredths, tax_hundredths=0)


def _transport_line(
    label: _BilledLabel, rate: FakeRate, faults: list[InvoiceFault]
) -> FakeLine:
    """`faults`: those that fall on this label."""
    measured_g = label.weight_g
    if "heavier_weight" in faults:
        measured_g = 2 * max(label.weight_g, label.volumetric_weight_g) + 500
    half_kilos = billed_half_kilos(
        max(label.weight_g, measured_g), label.volumetric_weight_g
    )
    to_hundredths = 10 ** (2 - iso_exponent(rate.currency))
    charges: list[FakeCharge] = []
    for part in price_parts(rate, half_kilos):
        amount = part.amount_minor * to_hundredths
        match part.kind:
            case "freight":
                charges.append(_untaxed(WEIGHT_CHARGE, WEIGHT_CHARGE, amount))
            case "fuel":
                charges.append(_untaxed("FF", "FUEL SURCHARGE", amount))
            case _:
                charges.append(_untaxed("SD", "DEMAND SURCHARGE", amount))
    if label.duties_paid:
        fee = _from_vnd(DUTY_PAID_FEE_VND, rate.currency)
        charges.append(
            FakeCharge(
                code="DD",
                name="DUTY TAX PAID",
                net_hundredths=fee,
                tax_hundredths=fee * SERVICE_TAX_PERCENT // 100,
            )
        )
    if "unlisted_surcharge" in faults:
        amount = _from_vnd(REMOTE_AREA_VND, rate.currency)
        charges.append(_untaxed("OO", "REMOTE AREA DELIVERY", amount))
    if "unknown_code" in faults:
        amount = _from_vnd(UNKNOWN_CHARGE_VND, rate.currency)
        charges.append(_untaxed("ZQ", "SUNDRY", amount))
    return FakeLine(
        tracking_number=label.tracking_number,
        service=label.service,
        weight_g=label.weight_g,
        volumetric_weight_g=label.volumetric_weight_g,
        measured_weight_g=measured_g,
        charges=tuple(charges),
    )


def _customs_line(label: _BilledLabel, currency: str, higher_duty: bool) -> FakeLine:
    duty_percent = DUTY_PERCENT * 3 // 2 if higher_duty else DUTY_PERCENT
    value = _from_vnd(label.goods_value_vnd, currency)
    duty = value * duty_percent // 100
    import_tax = (value + duty) * IMPORT_TAX_PERCENT // 100
    return FakeLine(
        tracking_number=label.tracking_number,
        service=label.service,
        weight_g=label.weight_g,
        volumetric_weight_g=label.volumetric_weight_g,
        measured_weight_g=label.weight_g,
        charges=(
            _untaxed("XB", "IMPORT DUTY", duty),
            _untaxed("XX", "IMPORT TAX", import_tax),
        ),
    )


def _line_without_parcel(tracking_number: str | None, charge: FakeCharge) -> FakeLine:
    return FakeLine(
        tracking_number=tracking_number,
        service="",
        weight_g=None,
        volumetric_weight_g=None,
        measured_weight_g=None,
        charges=(charge,),
    )


def _credited(line: FakeLine) -> FakeLine:
    charges: list[FakeCharge] = []
    for charge in line.charges:
        charges.append(
            replace(
                charge,
                net_hundredths=-charge.net_hundredths,
                tax_hundredths=-charge.tax_hundredths,
            )
        )
    return replace(line, charges=tuple(charges))


def _reissued(cut_invoice: FakeInvoice) -> FakeInvoice:
    """The same number, its first charge changed and its total with it."""
    line = cut_invoice.lines[0]
    charge = line.charges[0]
    changed = replace(charge, net_hundredths=charge.net_hundredths + SLIP_HUNDREDTHS)
    return replace(
        cut_invoice,
        version=cut_invoice.version + 1,
        total_hundredths=cut_invoice.total_hundredths + SLIP_HUNDREDTHS,
        lines=(
            replace(line, charges=(changed, *line.charges[1:])),
            *cut_invoice.lines[1:],
        ),
    )


# --- its own rows ---------------------------------------------------------


async def _labels_to_bill(
    conn: FakeConnection, flavour: Flavour, account: str, cancelled_too: bool
) -> list[_BilledLabel]:
    return await fetch_all(
        conn,
        """
        SELECT s.tracking_number, s.service, s.destination,
               s.state = 'cancelled' AS cancelled, s.weight_g,
               s.volumetric_weight_g, s.duties_paid, s.goods_value_vnd
        FROM carrier_shipment s
        WHERE s.flavour = %(flavour)s AND s.account = %(account)s
          AND (s.state = 'live' OR %(cancelled_too)s)
          AND NOT EXISTS (
            SELECT 1 FROM carrier_bill_line l
            WHERE l.tracking_number = s.tracking_number
          )
        ORDER BY s.created_at, s.tracking_number
        """,
        {"flavour": flavour, "account": account, "cancelled_too": cancelled_too},
        _BilledLabel,
    )


async def _first_billed(
    conn: FakeConnection, flavour: Flavour, account: str
) -> _BilledLabel | None:
    return await fetch_one(
        conn,
        """
        SELECT s.tracking_number, s.service, s.destination,
               s.state = 'cancelled' AS cancelled, s.weight_g,
               s.volumetric_weight_g, s.duties_paid, s.goods_value_vnd
        FROM carrier_shipment s
        WHERE s.flavour = %(flavour)s AND s.account = %(account)s
          AND EXISTS (
            SELECT 1 FROM carrier_bill_line l
            WHERE l.tracking_number = s.tracking_number
          )
        ORDER BY s.created_at, s.tracking_number
        LIMIT 1
        """,
        {"flavour": flavour, "account": account},
        _BilledLabel,
    )


@dataclass(frozen=True, kw_only=True)
class _BillRow:
    seq: int
    number: str
    version: int
    kind: InvoiceKind
    original_number: str | None
    currency: str
    total_hundredths: int
    invoiced_on: date
    due_on: date


@dataclass(frozen=True, kw_only=True)
class _BillLineRow:
    line_no: int
    tracking_number: str | None
    service: str
    weight_g: int | None
    volumetric_weight_g: int | None
    measured_weight_g: int | None


@dataclass(frozen=True, kw_only=True)
class _BillChargeRow:
    line_no: int
    code: str
    name: str
    net_hundredths: int
    tax_hundredths: int


async def _whole_invoice(conn: FakeConnection, bill: _BillRow) -> FakeInvoice:
    lines = await fetch_all(
        conn,
        """
        SELECT line_no, tracking_number, service, weight_g, volumetric_weight_g,
               measured_weight_g
        FROM carrier_bill_line WHERE bill_seq = %(bill)s ORDER BY line_no
        """,
        {"bill": bill.seq},
        _BillLineRow,
    )
    charges = await fetch_all(
        conn,
        """
        SELECT line_no, code, name, net_hundredths, tax_hundredths
        FROM carrier_bill_charge WHERE bill_seq = %(bill)s
        ORDER BY line_no, charge_no
        """,
        {"bill": bill.seq},
        _BillChargeRow,
    )
    whole: list[FakeLine] = []
    for line in lines:
        own: list[FakeCharge] = []
        for charge in charges:
            if charge.line_no == line.line_no:
                own.append(
                    FakeCharge(
                        code=charge.code,
                        name=charge.name,
                        net_hundredths=charge.net_hundredths,
                        tax_hundredths=charge.tax_hundredths,
                    )
                )
        whole.append(
            FakeLine(
                tracking_number=line.tracking_number,
                service=line.service,
                weight_g=line.weight_g,
                volumetric_weight_g=line.volumetric_weight_g,
                measured_weight_g=line.measured_weight_g,
                charges=tuple(own),
            )
        )
    return FakeInvoice(
        number=bill.number,
        version=bill.version,
        kind=bill.kind,
        original_number=bill.original_number,
        currency=bill.currency,
        total_hundredths=bill.total_hundredths,
        invoiced_on=bill.invoiced_on,
        due_on=bill.due_on,
        lines=tuple(whole),
    )


async def _newest_invoice(
    conn: FakeConnection, flavour: Flavour, account: str, credit_notes_too: bool
) -> FakeInvoice | None:
    bill = await fetch_one(
        conn,
        """
        SELECT seq, number, version, kind::text AS kind, original_number, currency,
               total_hundredths, invoiced_on, due_on
        FROM carrier_bill
        WHERE flavour = %(flavour)s AND account = %(account)s
          AND (original_number IS NULL OR %(credit_notes_too)s)
        ORDER BY seq DESC LIMIT 1
        """,
        {
            "flavour": flavour,
            "account": account,
            "credit_notes_too": credit_notes_too,
        },
        _BillRow,
    )
    if bill is None:
        return None
    return await _whole_invoice(conn, bill)


async def _record(
    conn: FakeConnection, flavour: Flavour, account: str, cut_invoice: FakeInvoice
) -> None:
    bill_seq = await one_value(
        conn,
        """
        INSERT INTO carrier_bill
          (flavour, account, number, version, kind, original_number, currency,
           total_hundredths, invoiced_on, due_on)
        VALUES (%(flavour)s, %(account)s, %(number)s, %(version)s, %(kind)s,
                %(original_number)s, %(currency)s, %(total_hundredths)s,
                %(invoiced_on)s, %(due_on)s)
        RETURNING seq
        """,
        {
            "flavour": flavour,
            "account": account,
            "number": cut_invoice.number,
            "version": cut_invoice.version,
            "kind": cut_invoice.kind,
            "original_number": cut_invoice.original_number,
            "currency": cut_invoice.currency,
            "total_hundredths": cut_invoice.total_hundredths,
            "invoiced_on": cut_invoice.invoiced_on,
            "due_on": cut_invoice.due_on,
        },
        int,
    )
    for line_no, line in enumerate(cut_invoice.lines, start=1):
        await conn.execute(
            """
            INSERT INTO carrier_bill_line
              (bill_seq, line_no, tracking_number, service, weight_g,
               volumetric_weight_g, measured_weight_g)
            VALUES (%(bill)s, %(line_no)s, %(tracking_number)s, %(service)s,
                    %(weight_g)s, %(volumetric_weight_g)s, %(measured_weight_g)s)
            """,
            {
                "bill": bill_seq,
                "line_no": line_no,
                "tracking_number": line.tracking_number,
                "service": line.service,
                "weight_g": line.weight_g,
                "volumetric_weight_g": line.volumetric_weight_g,
                "measured_weight_g": line.measured_weight_g,
            },
        )
        for charge_no, charge in enumerate(line.charges, start=1):
            await conn.execute(
                """
                INSERT INTO carrier_bill_charge
                  (bill_seq, line_no, charge_no, code, name, net_hundredths,
                   tax_hundredths)
                VALUES (%(bill)s, %(line_no)s, %(charge_no)s, %(code)s, %(name)s,
                        %(net)s, %(tax)s)
                """,
                {
                    "bill": bill_seq,
                    "line_no": line_no,
                    "charge_no": charge_no,
                    "code": charge.code,
                    "name": charge.name,
                    "net": charge.net_hundredths,
                    "tax": charge.tax_hundredths,
                },
            )


# --- the calls ------------------------------------------------------------


@dataclass(frozen=True)
class _Draft:
    """The lines of one invoice being cut."""

    kind: InvoiceKind
    currency: str
    lines: list[FakeLine]


def _lines_of(drafts: list[_Draft], kind: InvoiceKind, currency: str) -> list[FakeLine]:
    """The lines of the draft of this kind and currency, made if there is
    none."""
    for draft in drafts:
        if draft.kind == kind and draft.currency == currency:
            return draft.lines
    made = _Draft(kind, currency, [])
    drafts.append(made)
    return made.lines


def _impossible(
    faults: list[InvoiceFault],
    labels: list[_BilledLabel],
    billed_before: _BilledLabel | None,
    credited: FakeInvoice | None,
    newest: FakeInvoice | None,
) -> InvoiceFault | None:
    """The first fault asked for that finds nothing to work on."""
    for fault in faults:
        match fault:
            case "heavier_weight" | "unlisted_surcharge" | "unknown_code":
                possible = bool(labels)
            case "higher_duty":
                possible = any(label.duties_paid for label in labels)
            case "cancelled_label":
                possible = any(label.cancelled for label in labels)
            case "second_bill":
                possible = billed_before is not None
            case "credit_note":
                possible = credited is not None
            case "changed_content":
                possible = newest is not None
            case "wrong_total":
                possible = (
                    bool(labels)
                    or "second_bill" in faults
                    or "unknown_label" in faults
                    or "no_label" in faults
                    or "credit_note" in faults
                )
            case "unknown_label" | "no_label":
                possible = True
        if not possible:
            return fault
    return None


async def handle_cut(
    request: Request,
    database_url: str,
    open_connection: Connect,
    clock: Callable[[], datetime],
) -> Response:
    flavour = flavour_of(request)
    if flavour is None:
        return error_answer(404, "unknown_flavour")
    account = request.path_params["account"]
    try:
        asked = msgspec.json.decode(await request.body() or b"{}", type=CutBody)
    except msgspec.DecodeError:
        return error_answer(400, "invalid_body")
    faults = asked.faults
    async with await open_connection(database_url) as conn, transaction(conn):
        # Two cuts at once: the second waits here, then finds the labels billed.
        await conn.execute(
            """
            SELECT tracking_number FROM carrier_shipment
            WHERE flavour = %(flavour)s AND account = %(account)s
            ORDER BY tracking_number FOR UPDATE
            """,
            {"flavour": flavour, "account": account},
        )
        labels = await _labels_to_bill(
            conn, flavour, account, "cancelled_label" in faults
        )
        billed_before = await _first_billed(conn, flavour, account)
        credited = await _newest_invoice(conn, flavour, account, credit_notes_too=False)
        newest = await _newest_invoice(conn, flavour, account, credit_notes_too=True)
        impossible = _impossible(faults, labels, billed_before, credited, newest)
        if impossible is not None:
            return error_answer(409, "fault_not_possible", impossible)

        drafts: list[_Draft] = []
        duty_raised = False
        for place, label in enumerate(labels):
            rate = await rate_for(conn, label.service, label.destination)
            _lines_of(drafts, "transport", rate.currency).append(
                _transport_line(label, rate, faults if place == 0 else [])
            )
            if label.duties_paid:
                higher = "higher_duty" in faults and not duty_raised
                duty_raised = duty_raised or higher
                _lines_of(drafts, "customs", rate.currency).append(
                    _customs_line(label, rate.currency, higher)
                )
        if "second_bill" in faults:
            assert billed_before is not None, "refused above"
            rate = await rate_for(
                conn, billed_before.service, billed_before.destination
            )
            _lines_of(drafts, "transport", rate.currency).append(
                _transport_line(billed_before, rate, [])
            )
        # A line for no parcel of ours goes on the first invoice, or on one of
        # its own.
        currency = drafts[0].currency if drafts else "VND"
        if "unknown_label" in faults:
            freight = _from_vnd(UNKNOWN_LABEL_VND, currency)
            _lines_of(drafts, "transport", currency).append(
                _line_without_parcel(
                    await new_id(conn, "NO"),
                    _untaxed(WEIGHT_CHARGE, WEIGHT_CHARGE, freight),
                )
            )
        if "no_label" in faults:
            fee = _from_vnd(INVOICE_FEE_VND, currency)
            _lines_of(drafts, "transport", currency).append(
                _line_without_parcel(None, _untaxed(INVOICE_FEE, INVOICE_FEE, fee))
            )

        invoiced_on = clock().date()
        due_on = invoiced_on + timedelta(days=PAYMENT_TERMS_DAYS)
        invoices: list[FakeInvoice] = []
        for draft in drafts:
            total = 0
            for line in draft.lines:
                total += _line_total(line)
            invoices.append(
                FakeInvoice(
                    number=await new_id(conn, "IN"),
                    version=1,
                    kind=draft.kind,
                    original_number=None,
                    currency=draft.currency,
                    total_hundredths=total,
                    invoiced_on=invoiced_on,
                    due_on=due_on,
                    lines=tuple(draft.lines),
                )
            )
        if "credit_note" in faults:
            assert credited is not None, "refused above"
            credits_made: list[FakeLine] = []
            for line in credited.lines:
                credits_made.append(_credited(line))
            invoices.append(
                replace(
                    credited,
                    number=await new_id(conn, "IN"),
                    version=1,
                    original_number=credited.number,
                    total_hundredths=-credited.total_hundredths,
                    invoiced_on=invoiced_on,
                    due_on=due_on,
                    lines=tuple(credits_made),
                )
            )
        if "wrong_total" in faults:
            first = invoices[0]
            invoices[0] = replace(
                first, total_hundredths=first.total_hundredths + SLIP_HUNDREDTHS
            )
        if "changed_content" in faults:
            assert newest is not None, "refused above"
            invoices.append(_reissued(newest))
        if not invoices:
            return error_answer(409, "nothing_to_bill")
        cut: list[CutInvoice] = []
        for cut_invoice in invoices:
            await _record(conn, flavour, account, cut_invoice)
            cut.append(CutInvoice(cut_invoice.number, cut_invoice.kind))
    return json_answer(CutAnswer(cut), 201)


async def handle_download(
    request: Request, database_url: str, open_connection: Connect
) -> Response:
    flavour = flavour_of(request)
    if flavour is None:
        return error_answer(404, "unknown_flavour")
    number = request.path_params["number"]
    async with await open_connection(database_url) as conn:
        bill = await fetch_one(
            conn,
            """
            SELECT seq, number, version, kind::text AS kind, original_number,
                   currency, total_hundredths, invoiced_on, due_on
            FROM carrier_bill
            WHERE flavour = %(flavour)s AND account = %(account)s
              AND number = %(number)s
            ORDER BY version DESC LIMIT 1
            """,
            {
                "flavour": flavour,
                "account": request.path_params["account"],
                "number": number,
            },
            _BillRow,
        )
        if bill is None:
            return error_answer(404, "unknown_invoice")
        cut_invoice = await _whole_invoice(conn, bill)
    return Response(
        invoice_file(cut_invoice),
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="{bill.number}.csv"'},
    )


def make_app(
    database_url: str, open_connection: Connect, clock: Callable[[], datetime]
) -> Starlette:
    async def cut(request: Request) -> Response:
        return await handle_cut(request, database_url, open_connection, clock)

    async def download(request: Request) -> Response:
        return await handle_download(request, database_url, open_connection)

    invoices = "/_fake/carrier/{flavour}/{account}/invoices"
    return Starlette(
        routes=[
            Route(invoices, cut, methods=["POST"]),
            Route(f"{invoices}/{{number}}", download, methods=["GET"]),
        ]
    )

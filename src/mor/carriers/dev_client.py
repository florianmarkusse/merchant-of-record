"""Client for the fake carrier (mor.dev_vendors.carrier): its rate call, its
labels and its tracking events, shaped like any real provider module: our
records in, our result union out, never our database.

How a call ends:
- connection refused or no such host: `Unavailable`, it never left;
- a timeout (bounded by the account's timeout), a dropped connection or a
  5xx: `OutcomeUnknown`;
- 404 `not_served` on a rate: `NotServed`; 422 on a booking: `BookRefused`;
- anything else it does not document, parts that do not add up to the
  total, or a document that is not a PDF: `UndecodableBody`.

Its invoices are CSV files a person downloads (`decode_invoices`).

Its webhooks are signed with HMAC-SHA256 over the raw body
(`Carrier-Signature`); a fat one and a tracking page both carry `events`, a
thin one an event's id and tracking number.
"""

import asyncio
import csv
import io
import re
from dataclasses import dataclass
from datetime import date
from fractions import Fraction
from types import MappingProxyType
from typing import Final, Literal

import httpx2
import msgspec
from conventions_core.dates import parse_iso_day

from mor.carriers.port import (
    BookRefusal,
    BookRefused,
    BookRequest,
    BookResult,
    Cancelled,
    CancelResult,
    CarrierCharge,
    CarrierEvent,
    CarrierInvoice,
    CarrierInvoiceLine,
    ChargeGroup,
    FetchResult,
    FindResult,
    Found,
    FoundLabel,
    Label,
    LabelState,
    NotCancellable,
    NotServed,
    Page,
    Party,
    QuoteRateResult,
    ShipmentEventKind,
    ThinNotice,
    carrier_charge,
    carrier_invoice,
    carrier_price,
)
from mor.carriers.records import (
    CarrierAccount,
    PricePart,
    PricePartKind,
    PriceQuestion,
)
from mor.dates import AwareDatetime, to_utc
from mor.ids import (
    CarrierChargeCode,
    CarrierEventId,
    CarrierInvoiceNo,
    ExportDeclarationNo,
    TrackingNumber,
)
from mor.money.currency import Currency, exponent
from mor.money.rounding import RoundingMode, round_fraction
from mor.vendor_failures import OutcomeUnknown, Unavailable, UndecodableBody
from mor.vendor_inbox import hmac_sha256_signed


class _Part(msgspec.Struct, frozen=True):
    kind: str
    name: str
    amount_minor: int


class _Answer(msgspec.Struct, frozen=True, kw_only=True):
    currency: str
    total_minor: int
    parts: list[_Part]
    valid_until: AwareDatetime | None


PDF_MAGIC = b"%PDF-"


class _Error(msgspec.Struct, frozen=True):
    error: str
    detail: str = ""


class _CancelAnswer(msgspec.Struct, frozen=True):
    state: Literal["cancelled"]


def _kind(text: str) -> PricePartKind | None:
    for kind in PricePartKind:
        if kind.value == text:
            return kind
    return None


def _currency(text: str) -> Currency | None:
    for currency in Currency:
        if currency.value == text:
            return currency
    return None


async def quote_rate(
    http: httpx2.AsyncClient, account: CarrierAccount, question: PriceQuestion
) -> QuoteRateResult:
    parcel = question.parcel
    try:
        async with asyncio.timeout(account.timeout.total_seconds()):
            response = await http.post(
                account.base_url + "/rates",
                json={
                    "service": question.service,
                    "origin": question.origin,
                    "destination": question.destination,
                    "weight_g": parcel.weight_g,
                    "length_mm": parcel.length_mm,
                    "width_mm": parcel.width_mm,
                    "height_mm": parcel.height_mm,
                },
            )
    except httpx2.ConnectError as error:
        return Unavailable(repr(error))
    except (TimeoutError, httpx2.TransportError) as error:
        return OutcomeUnknown(repr(error))
    if response.status_code >= 500:
        return OutcomeUnknown(f"status {response.status_code}")
    if response.status_code == 404:
        try:
            error = msgspec.json.decode(response.content, type=_Error)
        except msgspec.DecodeError:
            return UndecodableBody("404 without an error body")
        if error.error == "not_served":
            return NotServed(error.detail or "not served")
        return UndecodableBody(f"404 {error.error}")
    if response.status_code != 200:
        return UndecodableBody(f"status {response.status_code}")
    try:
        answer = msgspec.json.decode(response.content, type=_Answer)
    except msgspec.DecodeError as error:
        return UndecodableBody(str(error))
    currency = _currency(answer.currency)
    if currency is None:
        return UndecodableBody(f"unknown currency {answer.currency!r}")
    parts: list[PricePart] = []
    for part in answer.parts:
        kind = _kind(part.kind)
        if kind is None:
            return UndecodableBody(f"unknown part kind {part.kind!r}")
        parts.append(PricePart(kind, part.name, part.amount_minor))
    valid_until = None if answer.valid_until is None else to_utc(answer.valid_until)
    return carrier_price(currency, answer.total_minor, tuple(parts), valid_until)


# --- booking ----------------------------------------------------------------


class _LabelAnswer(msgspec.Struct, frozen=True, kw_only=True):
    tracking_number: str
    export_declaration_no: str
    label_pdf: bytes
    commercial_invoice_pdf: bytes


class _FoundAnswer(msgspec.Struct, frozen=True, kw_only=True):
    tracking_number: str
    export_declaration_no: str
    state: Literal["live", "cancelled"]
    label_pdf: bytes
    commercial_invoice_pdf: bytes


class _FindAnswer(msgspec.Struct, frozen=True):
    shipments: list[_FoundAnswer]


def _party(party: Party) -> dict[str, str | None]:
    return {
        "name": party.name,
        "email": party.email,
        "phone": party.phone,
        "line1": party.line1,
        "line2": party.line2,
        "city": party.city,
        "region": party.region,
        "postcode": party.postcode,
        "country": str(party.country),
    }


def _book_body(request: BookRequest) -> dict[str, object]:
    items: list[dict[str, object]] = []
    for item in request.items:
        items.append(
            {
                "description": item.description,
                "hs_code": item.hs_code,
                "origin": item.origin,
                "quantity": item.quantity,
                "value_minor": item.value.amount_minor,
                "currency": item.value.currency.value,
            }
        )
    parcel = request.parcel
    return {
        "reference": request.reference,
        "service": request.service,
        "shipper": _party(request.shipper),
        "receiver": _party(request.receiver),
        "parcel": {
            "weight_g": parcel.weight_g,
            "length_mm": parcel.length_mm,
            "width_mm": parcel.width_mm,
            "height_mm": parcel.height_mm,
        },
        "incoterm": request.incoterm.value,
        "items": items,
        "original_export_declaration_no": request.original_export_declaration_no,
    }


def _label(
    tracking_number: str,
    export_declaration_no: str,
    label_pdf: bytes,
    commercial_invoice_pdf: bytes,
) -> Label | UndecodableBody:
    if not tracking_number or not export_declaration_no:
        return UndecodableBody("a label without its numbers")
    if not label_pdf.startswith(PDF_MAGIC) or not commercial_invoice_pdf.startswith(
        PDF_MAGIC
    ):
        return UndecodableBody("a document that is not a PDF")
    return Label(
        tracking_number=TrackingNumber(tracking_number),
        export_declaration_no=ExportDeclarationNo(export_declaration_no),
        label_pdf=label_pdf,
        commercial_invoice_pdf=commercial_invoice_pdf,
    )


async def book(
    http: httpx2.AsyncClient, account: CarrierAccount, request: BookRequest
) -> BookResult:
    """A 422 is a refusal by the carrier: nothing was booked."""
    try:
        async with asyncio.timeout(account.timeout.total_seconds()):
            response = await http.post(
                account.base_url + "/shipments",
                json=_book_body(request),
                headers={"Idempotency-Key": request.key},
            )
    except httpx2.ConnectError as error:
        return Unavailable(repr(error))
    except (TimeoutError, httpx2.TransportError) as error:
        return OutcomeUnknown(repr(error))
    if response.status_code >= 500:
        return OutcomeUnknown(f"status {response.status_code}")
    if response.status_code == 422:
        try:
            error = msgspec.json.decode(response.content, type=_Error)
        except msgspec.DecodeError:
            return UndecodableBody("422 without an error body")
        match error.error:
            case "address_refused":
                return BookRefused(BookRefusal.ADDRESS, error.detail)
            case "customs_refused":
                return BookRefused(BookRefusal.CUSTOMS, error.detail)
            case _:
                return BookRefused(BookRefusal.OTHER, f"{error.error}: {error.detail}")
    if response.status_code != 201:
        return UndecodableBody(f"status {response.status_code}")
    try:
        answer = msgspec.json.decode(response.content, type=_LabelAnswer)
    except msgspec.DecodeError as error:
        return UndecodableBody(str(error))
    return _label(
        answer.tracking_number,
        answer.export_declaration_no,
        answer.label_pdf,
        answer.commercial_invoice_pdf,
    )


async def find_by_reference(
    http: httpx2.AsyncClient, account: CarrierAccount, reference: str
) -> FindResult:
    try:
        async with asyncio.timeout(account.timeout.total_seconds()):
            response = await http.get(
                account.base_url + "/shipments", params={"reference": reference}
            )
    except httpx2.ConnectError as error:
        return Unavailable(repr(error))
    except (TimeoutError, httpx2.TransportError) as error:
        return OutcomeUnknown(repr(error))
    if response.status_code >= 500:
        return OutcomeUnknown(f"status {response.status_code}")
    if response.status_code != 200:
        return UndecodableBody(f"status {response.status_code}")
    try:
        answer = msgspec.json.decode(response.content, type=_FindAnswer)
    except msgspec.DecodeError as error:
        return UndecodableBody(str(error))
    found: list[FoundLabel] = []
    for shipment in answer.shipments:
        label = _label(
            shipment.tracking_number,
            shipment.export_declaration_no,
            shipment.label_pdf,
            shipment.commercial_invoice_pdf,
        )
        if isinstance(label, UndecodableBody):
            return label
        match shipment.state:
            case "live":
                state = LabelState.LIVE
            case "cancelled":
                state = LabelState.CANCELLED
        found.append(FoundLabel(label, state))
    return Found(tuple(found))


async def cancel(
    http: httpx2.AsyncClient, account: CarrierAccount, tracking_number: TrackingNumber
) -> CancelResult:
    try:
        async with asyncio.timeout(account.timeout.total_seconds()):
            response = await http.post(
                f"{account.base_url}/shipments/{tracking_number}/cancel"
            )
    except httpx2.ConnectError as error:
        return Unavailable(repr(error))
    except (TimeoutError, httpx2.TransportError) as error:
        return OutcomeUnknown(repr(error))
    if response.status_code >= 500:
        return OutcomeUnknown(f"status {response.status_code}")
    if response.status_code == 409:
        try:
            error = msgspec.json.decode(response.content, type=_Error)
        except msgspec.DecodeError:
            return UndecodableBody("409 without an error body")
        if error.error == "not_cancellable":
            return NotCancellable(error.detail)
    if response.status_code != 200:
        return UndecodableBody(f"status {response.status_code}")
    try:
        # A proxy's page is a 200 too, and a buyer is refunded on this answer.
        msgspec.json.decode(response.content, type=_CancelAnswer)
    except msgspec.DecodeError as error:
        return UndecodableBody(str(error))
    return Cancelled()


# --- tracking ---------------------------------------------------------------

SIGNATURE_HEADER = "Carrier-Signature"

# The fake's event codes in our words (`SCRIPTS` in mor.dev_vendors.carrier). Out
# for delivery is still in transit; a corrected delivery withdraws one.
EVENT_KINDS: Final = MappingProxyType[str, ShipmentEventKind](
    {
        "picked_up": ShipmentEventKind.PICKED_UP,
        "in_transit": ShipmentEventKind.IN_TRANSIT,
        "customs_hold": ShipmentEventKind.HELD_AT_CUSTOMS,
        "customs_released": ShipmentEventKind.CUSTOMS_RELEASED,
        "out_for_delivery": ShipmentEventKind.IN_TRANSIT,
        "delivered": ShipmentEventKind.DELIVERED,
        "delivery_corrected": ShipmentEventKind.DELIVERY_WITHDRAWN,
        "lost": ShipmentEventKind.LOST,
        "destroyed": ShipmentEventKind.DESTROYED,
        "return_started": ShipmentEventKind.RETURNING,
        "returned": ShipmentEventKind.RETURNED,
    }
)


class _TrackEvent(msgspec.Struct, frozen=True, kw_only=True):
    id: str
    tracking_number: str
    code: str
    occurred_at: AwareDatetime


class _Events(msgspec.Struct, frozen=True):
    """A fat webhook, or a tracking page (which also names its tracking
    number)."""

    events: list[_TrackEvent]


class _Thin(msgspec.Struct, frozen=True):
    id: str
    tracking_number: str


def verify_webhook(account: CarrierAccount, body: bytes, signature: str | None) -> bool:
    return hmac_sha256_signed(account.webhook_secret, body, signature)


async def fetch_events(
    http: httpx2.AsyncClient, account: CarrierAccount, tracking_number: TrackingNumber
) -> FetchResult:
    """Every event of one label, raw: stored like a webhook and decoded on
    the same path."""
    try:
        async with asyncio.timeout(account.timeout.total_seconds()):
            response = await http.get(
                f"{account.base_url}/tracking",
                params={"tracking_number": tracking_number},
            )
    except httpx2.ConnectError as error:
        return Unavailable(repr(error))
    except (TimeoutError, httpx2.TransportError) as error:
        return OutcomeUnknown(repr(error))
    if response.status_code != 200:
        return OutcomeUnknown(f"status {response.status_code}")
    return Page(response.content)


def decode_events(body: bytes) -> tuple[CarrierEvent, ...] | UndecodableBody:
    try:
        decoded = msgspec.json.decode(body, type=_Events)
    except msgspec.DecodeError as error:
        return UndecodableBody(str(error))
    events: list[CarrierEvent] = []
    for raw in decoded.events:
        events.append(
            CarrierEvent(
                carrier_event_id=CarrierEventId(raw.id),
                tracking_number=TrackingNumber(raw.tracking_number),
                kind=EVENT_KINDS.get(raw.code, ShipmentEventKind.OTHER),
                carrier_code=raw.code,
                occurred_at=to_utc(raw.occurred_at),
            )
        )
    return tuple(events)


def decode_thin_webhook(body: bytes) -> ThinNotice | UndecodableBody:
    try:
        thin = msgspec.json.decode(body, type=_Thin)
    except msgspec.DecodeError as error:
        return UndecodableBody(str(error))
    return ThinNotice(CarrierEventId(thin.id), TrackingNumber(thin.tracking_number))


# --- invoices ---------------------------------------------------------------

# The codes of the extra charges on its invoices (mor.dev_vendors.carrier_invoices).
CHARGE_GROUPS: Final = MappingProxyType[str, ChargeGroup](
    {
        "FF": ChargeGroup.CARRIAGE,  # fuel
        "SD": ChargeGroup.CARRIAGE,  # demand
        "OO": ChargeGroup.CARRIAGE,  # remote area
        "DD": ChargeGroup.DUTY_PAID_FEE,
        "XB": ChargeGroup.BORDER,  # import duty
        "XX": ChargeGroup.BORDER,  # import tax
    }
)
# The columns read, whatever their order: the portal lets a customer leave
# columns out and move them.
READ_COLUMNS: tuple[str, ...] = (
    "Line Type",
    "Invoice Number",
    "Original Invoice Number",
    "Invoice Date",
    "Due Date",
    "Shipment Number",
    "Product Name",
    "Weight (kg)",
    "Currency",
    "Total amount (incl. VAT)",
    "Total Tax",
    "Invoice Fee",
    "Weight Charge",
    "Weight Tax (VAT)",
)
READ_EXTRA_FIELDS = ("Name", "Charge", "Tax", "Discount", "Total")
MAX_WEIGHT_G = 2**31 - 1  # what a PostgreSQL integer holds
# Bounded, so that no cell is a number of a million digits.
_DECIMAL = re.compile(r"-?[0-9]{1,15}(\.[0-9]{1,6})?")


@dataclass(frozen=True, kw_only=True)
class _InvoiceHead:
    """What every row of one invoice repeats."""

    vendor_invoice_no: CarrierInvoiceNo
    original_invoice_no: CarrierInvoiceNo | None
    currency: Currency
    invoiced_on: date
    due_on: date


@dataclass(frozen=True)
class _OpenInvoice:
    """An invoice whose rows are being read."""

    head: _InvoiceHead
    stated_totals: list[Fraction]  # one, once read
    lines: list[CarrierInvoiceLine]


def _decimal(text: str) -> Fraction | UndecodableBody:
    """An empty cell is zero."""
    if text == "":
        return Fraction(0)
    if _DECIMAL.fullmatch(text) is None:
        return UndecodableBody(f"amount {text!r}")
    return Fraction(text)


def _minor(text: str, currency: Currency) -> Fraction | UndecodableBody:
    """An amount in major units as our minor units, exact."""
    major = _decimal(text)
    if isinstance(major, UndecodableBody):
        return major
    return major * 10 ** exponent(currency)


def _head(cells: dict[str, str]) -> _InvoiceHead | UndecodableBody:
    number = cells["Invoice Number"]
    if number == "":
        return UndecodableBody("a row without an invoice number")
    currency = _currency(cells["Currency"])
    if currency is None:
        return UndecodableBody(f"unknown currency {cells['Currency']!r}")
    invoiced_on = parse_iso_day(cells["Invoice Date"])
    due_on = parse_iso_day(cells["Due Date"])
    if invoiced_on is None or due_on is None:
        return UndecodableBody(
            f"dates {cells['Invoice Date']!r} and {cells['Due Date']!r}"
        )
    original = cells["Original Invoice Number"]
    return _InvoiceHead(
        vendor_invoice_no=CarrierInvoiceNo(number),
        original_invoice_no=CarrierInvoiceNo(original) if original else None,
        currency=currency,
        invoiced_on=invoiced_on,
        due_on=due_on,
    )


def _extra_charge(
    cells: dict[str, str], column: str, tax: Fraction, currency: Currency
) -> CarrierCharge | UndecodableBody:
    """`column` is the charge's place in the row: `XC1`."""
    net = _minor(cells[f"{column} Charge"], currency)
    if isinstance(net, UndecodableBody):
        return net
    discount = _minor(cells[f"{column} Discount"], currency)
    if isinstance(discount, UndecodableBody):
        return discount
    total = _minor(cells[f"{column} Total"], currency)
    if isinstance(total, UndecodableBody):
        return total
    if net - discount + tax != total:
        return UndecodableBody(f"{column} does not come to its total")
    code = cells[f"{column} Code"]
    return carrier_charge(
        CHARGE_GROUPS.get(code, ChargeGroup.OTHER),
        CarrierChargeCode(code),
        cells[f"{column} Name"],
        total,
        tax,
    )


def _invoice_line(
    cells: dict[str, str], line_no: int, extra_columns: list[str], currency: Currency
) -> CarrierInvoiceLine | UndecodableBody:
    """A row whose charges do not come to its own total is one we do not
    read whole (`Other Charges`, a discount): refused, never booked short."""
    charges: list[CarrierCharge] = []
    taxes = Fraction(0)
    if cells["Weight Charge"]:
        net = _minor(cells["Weight Charge"], currency)
        if isinstance(net, UndecodableBody):
            return net
        tax = _minor(cells["Weight Tax (VAT)"], currency)
        if isinstance(tax, UndecodableBody):
            return tax
        taxes += tax
        charges.append(
            carrier_charge(
                ChargeGroup.CARRIAGE,
                CarrierChargeCode("Weight Charge"),
                "Weight Charge",
                net + tax,
                tax,
            )
        )
    if cells["Invoice Fee"]:
        fee = _minor(cells["Invoice Fee"], currency)
        if isinstance(fee, UndecodableBody):
            return fee
        charges.append(
            carrier_charge(
                ChargeGroup.OTHER,
                CarrierChargeCode("Invoice Fee"),
                "Invoice Fee",
                fee,
                Fraction(0),
            )
        )
    for column in extra_columns:
        if not cells[f"{column} Code"]:
            continue
        tax = _minor(cells[f"{column} Tax"], currency)
        if isinstance(tax, UndecodableBody):
            return tax
        charge = _extra_charge(cells, column, tax, currency)
        if isinstance(charge, UndecodableBody):
            return charge
        taxes += tax
        charges.append(charge)
    billed = Fraction(0)
    for charge in charges:
        billed += charge.exact
    total = _minor(cells["Total amount (incl. VAT)"], currency)
    if isinstance(total, UndecodableBody):
        return total
    total_tax = _minor(cells["Total Tax"], currency)
    if isinstance(total_tax, UndecodableBody):
        return total_tax
    if billed != total or taxes != total_tax:
        return UndecodableBody(f"line {line_no} does not come to its total")
    billed_weight_g: int | None = None
    if cells["Weight (kg)"]:
        kilos = _decimal(cells["Weight (kg)"])
        if isinstance(kilos, UndecodableBody):
            return kilos
        billed_weight_g = round_fraction(kilos * 1000, RoundingMode.HALF_EVEN)
        if not 0 <= billed_weight_g <= MAX_WEIGHT_G:
            return UndecodableBody(f"a weight of {cells['Weight (kg)']!r} kg")
    tracking_number = cells["Shipment Number"]
    return CarrierInvoiceLine(
        line_no=line_no,
        tracking_number=TrackingNumber(tracking_number) if tracking_number else None,
        billed_weight_g=billed_weight_g,
        description=cells["Product Name"],
        charges=tuple(charges),
    )


def _extra_columns(header: list[str]) -> list[str]:
    """`XC1`, `XC2`, … as far as the header has them."""
    found: list[str] = []
    while f"XC{len(found) + 1} Code" in header:
        found.append(f"XC{len(found) + 1}")
    return found


def decode_invoices(body: bytes) -> tuple[CarrierInvoice, ...] | UndecodableBody:
    """The invoices in a file, in its order. One file holds one or several,
    their rows in any mix; a line's number is its place among its own
    invoice's lines, so an invoice reads the same whatever file holds it."""
    if b"\x00" in body:
        return UndecodableBody("a NUL byte")  # PostgreSQL stores none in text
    try:
        rows = list(
            csv.reader(io.StringIO(body.decode("utf-8"), newline=""), strict=True)
        )
    except (UnicodeDecodeError, csv.Error) as error:
        return UndecodableBody(str(error))
    if len(rows) < 2:
        return UndecodableBody("no rows")
    header = rows[0]
    if len(set(header)) != len(header):
        return UndecodableBody("a column twice")
    extra_columns = _extra_columns(header)
    needed = list(READ_COLUMNS)
    for column in extra_columns:
        for field in READ_EXTRA_FIELDS:
            needed.append(f"{column} {field}")
    for name in needed:
        if name not in header:
            return UndecodableBody(f"no column {name!r}")
    invoices: dict[CarrierInvoiceNo, _OpenInvoice] = {}
    for row in rows[1:]:
        if len(row) != len(header):
            return UndecodableBody(f"a row of {len(row)} cells")
        cells = dict(zip(header, row, strict=True))
        head = _head(cells)
        if isinstance(head, UndecodableBody):
            return head
        number = head.vendor_invoice_no
        if number not in invoices:
            invoices[number] = _OpenInvoice(head, [], [])
        bill = invoices[number]
        if head != bill.head:
            return UndecodableBody(f"two rows of invoice {number!r} disagree")
        match cells["Line Type"]:
            case "I":
                total = _minor(cells["Total amount (incl. VAT)"], head.currency)
                if isinstance(total, UndecodableBody):
                    return total
                bill.stated_totals.append(total)
            case "S":
                line = _invoice_line(
                    cells, len(bill.lines) + 1, extra_columns, head.currency
                )
                if isinstance(line, UndecodableBody):
                    return line
                bill.lines.append(line)
            case _:
                return UndecodableBody(f"line type {cells['Line Type']!r}")
    decoded: list[CarrierInvoice] = []
    for number, bill in invoices.items():
        if len(bill.stated_totals) != 1:
            return UndecodableBody(
                f"invoice {number!r} states {len(bill.stated_totals)} totals"
            )
        whole = carrier_invoice(
            CarrierInvoice(
                vendor_invoice_no=number,
                original_invoice_no=bill.head.original_invoice_no,
                currency=bill.head.currency,
                stated_total=bill.stated_totals[0],
                invoiced_on=bill.head.invoiced_on,
                due_on=bill.head.due_on,
                lines=tuple(bill.lines),
            )
        )
        if isinstance(whole, UndecodableBody):
            return whole
        decoded.append(whole)
    return tuple(decoded)

"""The carrier port: `quote_rate`, a live price (docs/design-quote.md §4,
4c-2); booking a label: `book`, `find_by_reference` and `cancel`
(docs/design-shipments.md §6); and tracking: what a carrier's webhook or
tracking page says, decoded into our events (docs/design-shipments.md §7).
Last, what it bills: an invoice's lines and their charges
(docs/design-carrier-invoices.md §3). Our records and result unions, no
carrier words.

A carrier's rate call (DHL Express `/mydhlapi/rates`, FedEx
`rate/v1/rates/quotes`) takes the service, origin, destination and a
parcel's weight and box, and returns a total with its parts. We never send
the goods value: duty and tax are ours to price.

A booking sends our shipment id as the shipper reference, so
`find_by_reference` lists every label made for it, and our request's key
as the idempotency key where the carrier keeps one (`book_guard`).
"""

from dataclasses import dataclass
from datetime import date, datetime
from enum import StrEnum
from fractions import Fraction

from mor.carriers.records import Parcel, PricePart
from mor.ids import (
    CarrierChargeCode,
    CarrierEventId,
    CarrierIdempotencyKey,
    CarrierInvoiceNo,
    CountryCode,
    ExportDeclarationNo,
    HsCode,
    ServiceCode,
    TrackingNumber,
)
from mor.money.amount import MAX_MINOR, Money
from mor.money.currency import Currency
from mor.money.rounding import RoundingMode, round_fraction
from mor.vendor_failures import (
    CallFailure,
    OutcomeUnknown,
    Unavailable,
    UndecodableBody,
)


@dataclass(frozen=True, kw_only=True)
class CarrierPrice:
    currency: Currency
    total_minor: int
    parts: tuple[PricePart, ...]  # they sum to the total (`carrier_price`)
    valid_until: datetime | None  # when the carrier says so


@dataclass(frozen=True)
class NotServed:
    """The carrier does not carry this service, lane or parcel: a
    documented refusal."""

    detail: str


type QuoteRateResult = CarrierPrice | NotServed | CallFailure


def carrier_price(
    currency: Currency,
    total_minor: int,
    parts: tuple[PricePart, ...],
    valid_until: datetime | None,
) -> CarrierPrice | UndecodableBody:
    """A decoded answer, refused unless its parts sum to its total and none
    is negative: every provider module ends its decoding here."""
    summed = 0
    for part in parts:
        if part.amount_minor < 0:
            return UndecodableBody(f"part {part.name} is negative")
        summed += part.amount_minor
    if summed != total_minor:
        return UndecodableBody(f"parts sum to {summed}, the total is {total_minor}")
    return CarrierPrice(
        currency=currency, total_minor=total_minor, parts=parts, valid_until=valid_until
    )


# --- booking ----------------------------------------------------------------


class Incoterm(StrEnum):
    """Who pays what is due at the border; matches `incoterm`. `ddp`: the
    carrier pays it and bills us; `dap`: the buyer pays it at the door."""

    DDP = "ddp"
    DAP = "dap"


@dataclass(frozen=True, kw_only=True)
class Party:
    """The shipper or the receiver, as the label prints them. Personal
    data: never logged."""

    name: str
    email: str
    phone: str  # dial code and number: `+6591234567`
    line1: str
    line2: str | None
    city: str
    region: str | None
    postcode: str | None
    country: CountryCode


@dataclass(frozen=True, kw_only=True)
class CustomsItem:
    description: str
    hs_code: HsCode  # ours, never the merchant's
    origin: CountryCode
    quantity: int
    value: Money  # the line's whole value


@dataclass(frozen=True, kw_only=True)
class BookRequest:
    reference: str  # our shipment id, the shipper reference
    key: CarrierIdempotencyKey
    service: ServiceCode
    shipper: Party
    receiver: Party
    parcel: Parcel
    incoterm: Incoterm
    items: tuple[CustomsItem, ...]
    # Of the parcel a return brings back, which frees it of duty where the law says so.
    original_export_declaration_no: ExportDeclarationNo | None


@dataclass(frozen=True, kw_only=True)
class Label:
    """A label the carrier made, with the documents to hand over: both
    PDFs."""

    tracking_number: TrackingNumber
    export_declaration_no: ExportDeclarationNo
    label_pdf: bytes
    commercial_invoice_pdf: bytes


class BookRefusal(StrEnum):
    """Why a carrier refused a booking, as far as we tell them apart."""

    ADDRESS = "address"
    CUSTOMS = "customs"
    OTHER = "other"


@dataclass(frozen=True)
class BookRefused:
    """A documented refusal: nothing was booked."""

    refusal: BookRefusal
    detail: str


type BookResult = Label | BookRefused | CallFailure


class LabelState(StrEnum):
    LIVE = "live"
    CANCELLED = "cancelled"


@dataclass(frozen=True)
class FoundLabel:
    label: Label
    state: LabelState


@dataclass(frozen=True)
class Found:
    """Every label the carrier holds for a reference, oldest first."""

    labels: tuple[FoundLabel, ...]


type FindResult = Found | CallFailure


@dataclass(frozen=True)
class Cancelled:
    """The label is cancelled, now or before: cancelling twice is safe."""


@dataclass(frozen=True)
class NotCancellable:
    """A documented refusal: the carrier has the parcel. The label stays live."""

    detail: str


type CancelResult = Cancelled | NotCancellable | CallFailure


# --- tracking ---------------------------------------------------------------


class ShipmentEventKind(StrEnum):
    """What a carrier event says happened to a parcel, in our words. Each
    provider module maps its carrier's codes onto these; a code it does not
    know is `other`, kept with the carrier's own code, so a carrier adding
    a code never stops the events beside it."""

    PICKED_UP = "picked_up"
    IN_TRANSIT = "in_transit"
    HELD_AT_CUSTOMS = "held_at_customs"
    CUSTOMS_RELEASED = "customs_released"
    DELIVERED = "delivered"
    DELIVERY_WITHDRAWN = "delivery_withdrawn"  # a delivery scan corrected
    RETURNING = "returning"
    RETURNED = "returned"
    LOST = "lost"
    DESTROYED = "destroyed"  # by the carrier, as it could not be delivered
    OTHER = "other"


@dataclass(frozen=True, kw_only=True)
class CarrierEvent:
    """One event about one label, as a fat webhook or a tracking page
    carries it. The carrier's id is the guard against recording it
    twice."""

    carrier_event_id: CarrierEventId
    tracking_number: TrackingNumber
    kind: ShipmentEventKind
    carrier_code: str  # as the carrier names it
    occurred_at: datetime


@dataclass(frozen=True)
class Page:
    """A fetched page of a label's events, stored raw like a webhook."""

    body: bytes


# A read, so asking again is always safe.
type FetchResult = Page | Unavailable | OutcomeUnknown


@dataclass(frozen=True)
class ThinNotice:
    """A thin webhook: which label has news, and the id of the event it
    announces. Its events are fetched by tracking number."""

    carrier_event_id: CarrierEventId
    tracking_number: TrackingNumber


# --- what it bills ----------------------------------------------------------


class ChargeGroup(StrEnum):
    """What a charge is for, in our words. Each provider module maps its
    carrier's codes onto these; a code it does not know is `other`, kept with
    the carrier's own code."""

    CARRIAGE = "carriage"  # freight, fuel, surcharges
    DUTY_PAID_FEE = "duty_paid_fee"  # the carrier's fee for paying duties
    BORDER = "border"  # duty, import tax, customs fees
    OTHER = "other"


MAX_INVOICE_NO = 100  # characters; it is part of a ledger key and an index

# A carrier may count finer than we do (hundredths of a dong): each charge is
# rounded once, by this mode, and its exact amount kept.
CHARGE_ROUNDING = RoundingMode.HALF_EVEN


@dataclass(frozen=True, kw_only=True)
class CarrierCharge:
    """One charge of a line, in its invoice's currency, made by
    `carrier_charge`. A credit is negative."""

    group: ChargeGroup
    charge_code: CarrierChargeCode
    name: str  # as the carrier names it
    exact: Fraction  # the amount, tax included, in our minor units
    amount_minor: int  # `exact`, rounded
    tax_minor: int  # the part of it that is tax on the carrier's service


@dataclass(frozen=True, kw_only=True)
class CarrierInvoiceLine:
    """A line is named by its place on its invoice, from 1: carriers give it
    no id."""

    line_no: int
    tracking_number: TrackingNumber | None  # None: billed for no parcel
    billed_weight_g: int | None
    description: str
    charges: tuple[CarrierCharge, ...]


@dataclass(frozen=True, kw_only=True)
class CarrierInvoice:
    """`stated_total` is what the carrier says it all comes to, exact, in our
    minor units; `total_gap` compares it with the lines."""

    vendor_invoice_no: CarrierInvoiceNo
    original_invoice_no: CarrierInvoiceNo | None  # the one it corrects
    currency: Currency
    stated_total: Fraction
    invoiced_on: date
    due_on: date
    lines: tuple[CarrierInvoiceLine, ...]


def carrier_charge(
    group: ChargeGroup,
    charge_code: CarrierChargeCode,
    name: str,
    exact: Fraction,
    exact_tax: Fraction,
) -> CarrierCharge:
    return CarrierCharge(
        group=group,
        charge_code=charge_code,
        name=name,
        exact=exact,
        amount_minor=round_fraction(exact, CHARGE_ROUNDING),
        tax_minor=round_fraction(exact_tax, CHARGE_ROUNDING),
    )


def carrier_invoice(bill: CarrierInvoice) -> CarrierInvoice | UndecodableBody:
    """A decoded invoice, refused if it has no line, if its number is too long
    to be one, or if it comes to more than we can store, however its amounts are
    summed: every provider module ends its decoding here. A total that is not
    the sum of its lines is no reason to refuse it."""
    if len(bill.vendor_invoice_no) > MAX_INVOICE_NO:
        return UndecodableBody(
            f"an invoice number of {len(bill.vendor_invoice_no)} characters"
        )
    if not bill.lines:
        return UndecodableBody(f"invoice {bill.vendor_invoice_no!r} has no line")
    size = Fraction(0)
    for line in bill.lines:
        for charge in line.charges:
            size += abs(charge.amount_minor) + abs(charge.tax_minor)
    if max(size, abs(bill.stated_total)) > MAX_MINOR:
        return UndecodableBody(f"invoice {bill.vendor_invoice_no!r} is too large")
    return bill


def total_gap(bill: CarrierInvoice) -> Fraction:
    """The stated total less the lines' exact sum, in our minor units: not
    zero, and a person has to look. Never the rounded sum, which may differ
    from a correct total by our rounding alone."""
    gap = bill.stated_total
    for line in bill.lines:
        for charge in line.charges:
            gap -= charge.exact
    return gap

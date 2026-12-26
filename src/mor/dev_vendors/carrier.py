"""The fake carrier: answers a live price for one parcel and books
labels, the way a carrier's rate and shipment calls would
(docs/design-quote.md §4, 4c-2; docs/design-shipments.md §3).

A made-up API in three flavours, one per duplicate guard, with
carrier-side accounts as a path segment
(`A` = /_fake/carrier/{flavour}/{account}):

    POST A/rates                {"service", "origin", "destination",
                                 "weight_g", "length_mm", "width_mm",
                                 "height_mm"}
         200 {"currency", "total_minor", "valid_until",
              "parts": [{"kind", "name", "amount_minor"}]}
         404 {"error": "not_served", "detail"}
    POST A/shipments            book a label: {"reference", "service",
                                 "shipper", "receiver", "parcel",
                                 "incoterm", "items",
                                 "original_export_declaration_no"?}, Idempotency-Key;
                                 the last for a parcel sent back
         201 {"tracking_number", "export_declaration_no", "label_pdf",
              "commercial_invoice_pdf"} (the PDFs in base64)
         422 {"error": "address_refused" | "customs_refused", "detail"}
    GET  A/shipments?reference  every label for our reference, oldest
                                 first, each with its "state"
    POST A/shipments/{tn}/cancel   not `plain`, whose API has no such call (405)
         409 {"error": "not_cancellable"}: the carrier has the parcel, as an
         event of the label was released
    POST A/shipments/{tn}/cancel-by-phone   what its staff do when a person
                                 asks them: the same, in every flavour
    POST /_fake/carrier/rates   {"service", "destination", "currency",
                                 "base_minor", "per_kg_minor", "fuel_bp",
                                 "surcharge_minor", "valid_until"}: set a price
    POST /_fake/carrier/faults  {"fault", "operation"}: script the next
                                 call of an operation to fail
    POST A/webhooks             {"url", "secret", "payload": fat|thin}:
                                 subscribe the account to pushed events
    POST A/events/release       {"tracking_number", "step"?, "all"?,
                                 "push"?: once|twice|bad_signature}
         200 {"released": [{"event", "push"}]}: the label's next event, a
         named later step (out of order), or the rest of its script; each
         pushed signed at once if the account is subscribed
         409 {"error": "script_done" | "already_released"}
         A cancelled label is scanned like any other, when its parcel is
         handed over all the same.
    POST A/events/redeliver     {"all"?}: push again the events whose push
                                 failed (or every event), newest first
    GET  A/tracking?tracking_number   {"tracking_number", "events"}: every
                                 released event of a label, in release order
    POST A/invoices, GET A/invoices/{number}
                                 mor.dev_vendors.carrier_invoices

Flavours: `keyed` books once per Idempotency-Key, for good, and answers a
repeat with the first label; `cancellable` books every request; `plain`
books every request too, and its API cancels nothing. A label cancelled twice
stays cancelled.

The scenario comes from values in the request: a receiver whose first
address line starts with `REFUSE` is a refused address, an item whose
description starts with `REFUSE` refused customs data. The first address
line also picks the script of tracking events the label plays (`SCRIPTS`): `LOST`,
`FOUND` (lost, then delivered), `DESTROY` (as it could not be delivered), `RETURN`
or `WITHDRAW` (a delivery corrected, then delivered again), anything else
delivered. A step occurred between booking and its release, in script order
(`occurred_when`), so a step released out of turn arrives out of order.
`dated_ahead` dates a release `AHEAD` later than it occurred, as a mistaken time
zone, the carrier's or ours, would. Events are released by a call, never by a
timer. A fat push carries the event, a thin one its id and tracking number, signed
with HMAC-SHA256 over the body in `Carrier-Signature`.

The billed weight is the greater of the actual and the volumetric weight
(L x W x H / 5000 in cm³), rounded up to the next half kilo. Every rate
call that does work is logged in `carrier_call`, every label in
`carrier_shipment`: the count per reference is the fuzzer's proof that
nothing was booked twice. Its state is its own (schema `fake_vendor`, its
own connections), as a third party's would be. Its PDFs are one-page
WeasyPrint renders of its own markup.
"""

import hashlib
import hmac
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from types import MappingProxyType
from typing import Final, Literal

import httpx2
import msgspec
from conventions_core.dates import rfc3339_seconds
from html_builder import (
    Child,
    Html,
    body,
    br,
    document,
    h1,
    h2,
    html,
    p,
    strong,
    table,
    td,
    tr,
)
from postgresql_kit.connection import Connect, transaction
from postgresql_kit.rows import fetch_all, fetch_one, has_row, maybe_value, one_value
from psycopg.rows import class_row
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import Route
from weasyprint import HTML
from weasyprint.urls import URLFetcher

from mor.dev_vendors.answers import json_answer
from mor.dev_vendors.bank import iso_exponent
from mor.dev_vendors.connection import FakeConnection
from mor.dev_vendors.hang import Hang


type Flavour = Literal["keyed", "cancellable", "plain"]
FLAVOURS: tuple[Flavour, ...] = ("keyed", "cancellable", "plain")
type Operation = Literal["rate", "book", "find", "cancel", "track"]
type Fault = Literal[
    "fail_500",
    "fail_500_after_work",
    "timeout_after_work",
    "not_served",
    "undecodable",
    "parts_mismatch",
    "other_currency",
    "already_expired",
]
FAULTS: tuple[Fault, ...] = (
    "fail_500",
    "fail_500_after_work",
    "timeout_after_work",
    "not_served",
    "undecodable",
    "parts_mismatch",
    "other_currency",
    "already_expired",
)
# What each operation can be scripted to do; a rate call's answer can
# also be wrong in the ways its client must refuse.
OPERATION_FAULTS: Final = MappingProxyType[Operation, tuple[Fault, ...]](
    {
        "rate": (
            "fail_500",
            "timeout_after_work",
            "not_served",
            "undecodable",
            "parts_mismatch",
            "other_currency",
            "already_expired",
        ),
        "book": ("fail_500", "fail_500_after_work", "timeout_after_work"),
        "find": ("fail_500", "timeout_after_work"),
        "cancel": (
            "fail_500",
            "fail_500_after_work",
            "timeout_after_work",
            "undecodable",
        ),
        "track": ("fail_500", "timeout_after_work"),
    }
)
REFUSE = "REFUSE"

type Script = Literal["delivered", "lost", "found", "destroyed", "return", "withdrawn"]
# The carrier's own event codes, not our event kinds: our provider module
# maps them (`EVENT_KINDS` in mor.carriers.dev_client).
type EventCode = Literal[
    "picked_up",
    "in_transit",
    "customs_hold",
    "customs_released",
    "out_for_delivery",
    "delivered",
    "delivery_corrected",
    "lost",
    "destroyed",
    "return_started",
    "returned",
]
SCRIPTS: Final = MappingProxyType[Script, tuple[EventCode, ...]](
    {
        "delivered": (
            "picked_up",
            "in_transit",
            "customs_hold",
            "customs_released",
            "out_for_delivery",
            "delivered",
        ),
        "lost": ("picked_up", "in_transit", "lost"),
        "found": ("picked_up", "in_transit", "lost", "delivered"),
        "destroyed": ("picked_up", "in_transit", "out_for_delivery", "destroyed"),
        "return": (
            "picked_up",
            "in_transit",
            "customs_hold",
            "return_started",
            "returned",
        ),
        "withdrawn": (
            "picked_up",
            "in_transit",
            "delivered",
            "delivery_corrected",
            "out_for_delivery",
            "delivered",
        ),
    }
)


@dataclass(frozen=True)
class ScriptPrefix:
    """The address line prefix that picks a script other than `delivered`."""

    prefix: str
    script: Script


SCRIPT_PREFIXES: tuple[ScriptPrefix, ...] = (
    ScriptPrefix("LOST", "lost"),
    ScriptPrefix("FOUND", "found"),
    ScriptPrefix("DESTROY", "destroyed"),
    ScriptPrefix("RETURN", "return"),
    ScriptPrefix("WITHDRAW", "withdrawn"),
)
# A `dated_ahead` event's date: Singapore's local time read as UTC.
AHEAD = timedelta(hours=8)
SIGNATURE_HEADER = "Carrier-Signature"
type PushHow = Literal["once", "twice", "bad_signature"]
type Push = Literal["not_subscribed", "delivered", "failed"]

VOLUMETRIC_DIVISOR = 5000  # cm³ per kg
LONG_PAST = datetime(2000, 1, 1, tzinfo=UTC)
VND_PER_US_CENT = 250  # `other_currency`: roughly 25,000 VND to the dollar
# The carrier's own round exchange rates, dong per major unit: what it charges at
# the border is worked out from the goods' value.
VND_PER_UNIT: Final = MappingProxyType[str, int](
    {
        "VND": 1,
        "IDR": 2,
        "KRW": 18,
        "JPY": 170,
        "PHP": 450,
        "THB": 750,
        "MYR": 6_000,
        "NZD": 15_000,
        "AUD": 17_000,
        "CAD": 18_000,
        "SGD": 19_500,
        "USD": 25_000,
        "EUR": 29_000,
        "CHF": 31_000,
        "GBP": 33_000,
    }
)


@dataclass(frozen=True, kw_only=True)
class FakeRate:
    currency: str
    base_minor: int
    per_kg_minor: int
    fuel_bp: int
    surcharge_minor: int
    valid_until: datetime | None


DEFAULT_RATE = FakeRate(
    currency="VND",
    base_minor=300_000,
    per_kg_minor=150_000,
    fuel_bp=3_000,
    surcharge_minor=20_000,
    valid_until=None,
)


class AskBody(msgspec.Struct, frozen=True, forbid_unknown_fields=True, kw_only=True):
    service: str
    origin: str
    destination: str
    weight_g: int
    length_mm: int
    width_mm: int
    height_mm: int


class RateBody(msgspec.Struct, frozen=True, forbid_unknown_fields=True, kw_only=True):
    service: str
    destination: str
    currency: str
    base_minor: int
    per_kg_minor: int
    fuel_bp: int
    surcharge_minor: int
    valid_until: datetime | None = None


class FaultBody(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    fault: Fault
    operation: Operation = "rate"


class PartyBody(msgspec.Struct, frozen=True, forbid_unknown_fields=True, kw_only=True):
    name: str
    email: str
    phone: str
    line1: str
    line2: str | None
    city: str
    region: str | None
    postcode: str | None
    country: str


class ParcelBody(msgspec.Struct, frozen=True, forbid_unknown_fields=True, kw_only=True):
    weight_g: int
    length_mm: int
    width_mm: int
    height_mm: int


class ItemBody(msgspec.Struct, frozen=True, forbid_unknown_fields=True, kw_only=True):
    description: str
    hs_code: str
    origin: str
    quantity: int
    value_minor: int
    currency: str


class BookBody(msgspec.Struct, frozen=True, forbid_unknown_fields=True, kw_only=True):
    reference: str
    service: str
    shipper: PartyBody
    receiver: PartyBody
    parcel: ParcelBody
    incoterm: Literal["ddp", "dap"]
    items: list[ItemBody]
    original_export_declaration_no: str | None = None


class PriceLine(msgspec.Struct, frozen=True):
    kind: str
    name: str
    amount_minor: int


class PriceAnswer(msgspec.Struct, frozen=True, kw_only=True):
    currency: str
    total_minor: int
    parts: list[PriceLine]
    valid_until: str | None


class LabelAnswer(msgspec.Struct, frozen=True, kw_only=True):
    tracking_number: str
    export_declaration_no: str
    label_pdf: bytes
    commercial_invoice_pdf: bytes


class FoundAnswer(msgspec.Struct, frozen=True, kw_only=True):
    tracking_number: str
    export_declaration_no: str
    state: Literal["live", "cancelled"]
    label_pdf: bytes
    commercial_invoice_pdf: bytes


class FindAnswer(msgspec.Struct, frozen=True):
    shipments: list[FoundAnswer]


class CancelAnswer(msgspec.Struct, frozen=True):
    state: Literal["cancelled"]


class WebhookBody(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    url: str
    secret: str
    payload: Literal["fat", "thin"]


class ReleaseBody(
    msgspec.Struct, frozen=True, forbid_unknown_fields=True, kw_only=True
):
    tracking_number: str
    step: int | None = None
    all: bool = False
    push: PushHow = "once"
    dated_ahead: bool = False


class RedeliverBody(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    all: bool = False


class TrackEvent(msgspec.Struct, frozen=True, kw_only=True):
    id: str
    tracking_number: str
    reference: str
    code: str
    occurred_at: datetime


class FatWebhook(msgspec.Struct, frozen=True):
    events: list[TrackEvent]


class ThinWebhook(msgspec.Struct, frozen=True):
    id: str
    tracking_number: str


class Released(msgspec.Struct, frozen=True):
    event: TrackEvent
    push: Push


class ReleaseAnswer(msgspec.Struct, frozen=True):
    released: list[Released]


class TrackingAnswer(msgspec.Struct, frozen=True):
    tracking_number: str
    events: list[TrackEvent]


class RedeliverAnswer(msgspec.Struct, frozen=True):
    redelivered: int


class ErrorAnswer(msgspec.Struct, frozen=True):
    error: str
    detail: str


def sign(secret: str, payload: bytes) -> str:
    """The signature the fake sends, HMAC-SHA256 over the raw body, hex."""
    return hmac.new(secret.encode("utf-8"), payload, hashlib.sha256).hexdigest()


def script_of(receiver_line1: str) -> Script:
    for picked in SCRIPT_PREFIXES:
        if receiver_line1.startswith(picked.prefix):
            return picked.script
    return "delivered"


def error_answer(status: int, code: str, detail: str = "") -> Response:
    return json_answer(ErrorAnswer(code, detail), status)


def flavour_of(request: Request) -> Flavour | None:
    raw = request.path_params["flavour"]
    for flavour in FLAVOURS:
        if raw == flavour:
            return flavour
    return None


async def _take_fault(conn: FakeConnection, operation: Operation) -> Fault | None:
    taken = await maybe_value(
        conn,
        """
        DELETE FROM carrier_fault
        WHERE seq = (SELECT min(seq) FROM carrier_fault WHERE operation = %(operation)s)
        RETURNING fault::text
        """,
        {"operation": operation},
        str,
    )
    if taken is None:
        return None
    for fault in FAULTS:
        if fault == taken:
            return fault
    raise AssertionError(f"unknown fault {taken!r}")


async def rate_for(conn: FakeConnection, service: str, destination: str) -> FakeRate:
    rate = await fetch_one(
        conn,
        """
        SELECT currency, base_minor, per_kg_minor, fuel_bp, surcharge_minor,
               valid_until
        FROM carrier_rate
        WHERE service = %(service)s AND destination = %(destination)s
        """,
        {"service": service, "destination": destination},
        FakeRate,
    )
    if rate is None:
        return DEFAULT_RATE
    return rate


def volumetric_g(length_mm: int, width_mm: int, height_mm: int) -> int:
    return -(-length_mm * width_mm * height_mm // VOLUMETRIC_DIVISOR)


def billed_half_kilos(weight_g: int, volumetric_weight_g: int) -> int:
    """The billed weight in half kilos, rounded up."""
    return -(-max(weight_g, volumetric_weight_g) // 500)


def goods_value_vnd(items: list[ItemBody]) -> int | None:
    """What the items are worth in dong, or None for a currency the carrier
    does not exchange."""
    value = 0
    for item in items:
        per_unit = VND_PER_UNIT.get(item.currency)
        if per_unit is None:
            return None
        value += item.value_minor * per_unit // 10 ** iso_exponent(item.currency)
    return value


def price_parts(rate: FakeRate, half_kilos: int) -> list[PriceLine]:
    freight = rate.base_minor + rate.per_kg_minor * half_kilos // 2
    parts = [PriceLine("freight", "freight", freight)]
    parts.append(PriceLine("fuel", "fuel surcharge", freight * rate.fuel_bp // 10_000))
    if rate.surcharge_minor:
        parts.append(PriceLine("surcharge", "demand surcharge", rate.surcharge_minor))
    return parts


async def handle_ask(
    request: Request,
    database_url: str,
    open_connection: Connect,
    clock: Callable[[], datetime],
    hang: Hang,
) -> Response:
    if flavour_of(request) is None:
        return error_answer(404, "unknown_flavour")
    try:
        asked = msgspec.json.decode(await request.body(), type=AskBody)
    except msgspec.DecodeError:
        return error_answer(400, "invalid_body")
    async with await open_connection(database_url) as conn, transaction(conn):
        fault = await _take_fault(conn, "rate")
        if fault == "fail_500":
            return error_answer(500, "internal_error")
        await conn.execute(
            """
            INSERT INTO carrier_call
              (account, service, origin, destination, weight_g, length_mm,
               width_mm, height_mm, called_at)
            VALUES (%(account)s, %(service)s, %(origin)s, %(destination)s,
                    %(weight_g)s, %(length_mm)s, %(width_mm)s,
                    %(height_mm)s, %(called_at)s)
            """,
            {
                "account": request.path_params["account"],
                "service": asked.service,
                "origin": asked.origin,
                "destination": asked.destination,
                "weight_g": asked.weight_g,
                "length_mm": asked.length_mm,
                "width_mm": asked.width_mm,
                "height_mm": asked.height_mm,
                "called_at": clock(),
            },
        )
        rate = await rate_for(conn, asked.service, asked.destination)
    currency = rate.currency
    parts = price_parts(
        rate,
        billed_half_kilos(
            asked.weight_g,
            volumetric_g(asked.length_mm, asked.width_mm, asked.height_mm),
        ),
    )
    valid_until = rate.valid_until
    match fault:
        case "timeout_after_work":
            await hang()
        case "not_served":
            return error_answer(404, "not_served", f"no {asked.service} to here")
        case "undecodable":
            return Response(b"<html>maintenance</html>", status_code=200)
        case "other_currency":
            currency = "USD"
            converted: list[PriceLine] = []
            for part in parts:
                cents = part.amount_minor // VND_PER_US_CENT
                converted.append(PriceLine(part.kind, part.name, cents))
            parts = converted
        case "already_expired":
            valid_until = LONG_PAST
        case "parts_mismatch" | "fail_500_after_work" | None:
            pass
    total = 0
    for part in parts:
        total += part.amount_minor
    if fault == "parts_mismatch":
        total += 1
    until = None if valid_until is None else rfc3339_seconds(valid_until)
    return json_answer(
        PriceAnswer(
            currency=currency, total_minor=total, parts=parts, valid_until=until
        )
    )


async def handle_set_rate(
    request: Request, database_url: str, open_connection: Connect
) -> Response:
    try:
        asked = msgspec.json.decode(await request.body(), type=RateBody)
    except msgspec.DecodeError:
        return error_answer(400, "invalid_body")
    if asked.currency not in VND_PER_UNIT:
        return error_answer(400, "unknown_currency")
    async with await open_connection(database_url) as conn, transaction(conn):
        await conn.execute(
            """
            INSERT INTO carrier_rate
              (service, destination, currency, base_minor, per_kg_minor,
               fuel_bp, surcharge_minor, valid_until)
            VALUES (%(service)s, %(destination)s, %(currency)s,
                    %(base_minor)s, %(per_kg_minor)s, %(fuel_bp)s, %(surcharge_minor)s,
                    %(valid_until)s)
            ON CONFLICT (service, destination)
            DO UPDATE SET currency = excluded.currency,
                          base_minor = excluded.base_minor,
                          per_kg_minor = excluded.per_kg_minor,
                          fuel_bp = excluded.fuel_bp,
                          surcharge_minor = excluded.surcharge_minor,
                          valid_until = excluded.valid_until
            """,
            {
                "service": asked.service,
                "destination": asked.destination,
                "currency": asked.currency,
                "base_minor": asked.base_minor,
                "per_kg_minor": asked.per_kg_minor,
                "fuel_bp": asked.fuel_bp,
                "surcharge_minor": asked.surcharge_minor,
                "valid_until": asked.valid_until,
            },
        )
    return Response(status_code=204)


async def handle_script_fault(
    request: Request, database_url: str, open_connection: Connect
) -> Response:
    try:
        asked = msgspec.json.decode(await request.body(), type=FaultBody)
    except msgspec.DecodeError:
        return error_answer(400, "invalid_body")
    if asked.fault not in OPERATION_FAULTS[asked.operation]:
        return error_answer(400, "fault_not_for_operation")
    async with await open_connection(database_url) as conn, transaction(conn):
        await conn.execute(
            "INSERT INTO carrier_fault (fault, operation) VALUES (%(fault)s, "
            "%(operation)s)",
            {"fault": asked.fault, "operation": asked.operation},
        )
    return Response(status_code=204)


# --- booking --------------------------------------------------------------


def _render(page: Html) -> bytes:
    """One page as a PDF. Nothing in it may make WeasyPrint fetch a URL or
    read a file. Both pages are small (13 ms), so they render on the event
    loop."""
    no_fetching = URLFetcher(allowed_protocols=())
    return HTML(string=document(page).markup, url_fetcher=no_fetching).write_pdf(
        stylesheets=[]
    )


def _party(title: str, party: PartyBody) -> Html:
    lines: list[Child] = [strong({}, title), br({}), party.name, br({})]
    lines.extend([party.line1, br({})])
    if party.line2:
        lines.extend([party.line2, br({})])
    lines.extend([party.postcode or "", " ", party.city, br({})])
    lines.extend([party.region or "", " ", party.country])
    return p({}, lines)


def label_page(booking: BookBody, tracking_number: str) -> Html:
    return html(
        {},
        body(
            {},
            h1({}, "FAKE CARRIER"),
            p({}, f"{booking.service} · {booking.incoterm.upper()}"),
            h2({}, tracking_number),
            _party("From", booking.shipper),
            _party("To", booking.receiver),
            p({}, f"Ref {booking.reference} · {booking.parcel.weight_g} g"),
        ),
    )


def invoice_page(booking: BookBody, export_declaration_no: str) -> Html:
    original = booking.original_export_declaration_no
    rows: list[Child] = []
    for item in booking.items:
        rows.append(
            tr(
                {},
                td({}, item.description),
                td({}, item.hs_code),
                td({}, item.origin),
                td({}, str(item.quantity)),
                td({}, f"{item.value_minor} {item.currency}"),
            )
        )
    return html(
        {},
        body(
            {},
            h1({}, "Commercial invoice"),
            p({}, f"Export declaration {export_declaration_no}"),
            None
            if original is None
            else p({}, f"Goods returned, sent under {original}"),
            _party("Exporter", booking.shipper),
            _party("Consignee", booking.receiver),
            table({}, rows),
        ),
    )


async def new_id(conn: FakeConnection, prefix: str) -> str:
    """The fake's next number (`FK000000000042`): from a sequence, never at
    random, so a fuzzer's replay meets the same numbers in the same
    order."""
    number = await one_value(conn, "SELECT nextval('fake_id')", {}, int)
    return f"{prefix}{number:012d}"


def _refusal(booking: BookBody) -> Response | None:
    if booking.receiver.line1.startswith(REFUSE):
        return error_answer(422, "address_refused", "the receiver's address is unknown")
    for item in booking.items:
        if item.description.startswith(REFUSE):
            return error_answer(
                422, "customs_refused", f"{item.description!r} is vague"
            )
    return None


@dataclass(frozen=True, kw_only=True)
class _KeyedLabelRow:
    tracking_number: str
    export_declaration_no: str
    label: bytes
    commercial_invoice: bytes


@dataclass(frozen=True, kw_only=True)
class _FoundRow:
    tracking_number: str
    export_declaration_no: str
    state: str
    label: bytes
    commercial_invoice: bytes


async def _keyed_label(
    conn: FakeConnection, account: str, key: str
) -> LabelAnswer | None:
    row = await fetch_one(
        conn,
        """
        SELECT tracking_number, export_declaration_no, label, commercial_invoice
        FROM carrier_shipment
        WHERE flavour = 'keyed' AND account = %(account)s
          AND idempotency_key = %(key)s
        """,
        {"account": account, "key": key},
        _KeyedLabelRow,
    )
    if row is None:
        return None
    return LabelAnswer(
        tracking_number=row.tracking_number,
        export_declaration_no=row.export_declaration_no,
        label_pdf=row.label,
        commercial_invoice_pdf=row.commercial_invoice,
    )


async def handle_book(
    request: Request,
    database_url: str,
    open_connection: Connect,
    clock: Callable[[], datetime],
    hang: Hang,
) -> Response:
    flavour = flavour_of(request)
    if flavour is None:
        return error_answer(404, "unknown_flavour")
    account = request.path_params["account"]
    try:
        booking = msgspec.json.decode(await request.body(), type=BookBody)
    except msgspec.DecodeError:
        return error_answer(400, "invalid_body")
    goods_value = goods_value_vnd(booking.items)
    if goods_value is None:
        return error_answer(400, "unknown_currency")
    parcel = booking.parcel
    key = request.headers.get("idempotency-key")
    if flavour == "keyed" and not key:
        return error_answer(400, "idempotency_key_required")
    async with await open_connection(database_url) as conn, transaction(conn):
        fault = await _take_fault(conn, "book")
        if fault == "fail_500":
            return error_answer(500, "internal_error")
        if flavour == "keyed" and key is not None:
            earlier = await _keyed_label(conn, account, key)
            if earlier is not None:
                return json_answer(earlier, 201)
        refused = _refusal(booking)
        if refused is not None:
            return refused
        tracking_number = await new_id(conn, "FK")
        export_declaration_no = await new_id(conn, "EX")
        label_pdf = _render(label_page(booking, tracking_number))
        invoice_pdf = _render(invoice_page(booking, export_declaration_no))
        booked = await has_row(
            conn,
            """
            INSERT INTO carrier_shipment
              (tracking_number, flavour, account, reference, idempotency_key,
               service, origin, destination, export_declaration_no, state,
               script, label, commercial_invoice, created_at, weight_g,
               volumetric_weight_g, duties_paid, goods_value_vnd,
               original_export_declaration_no)
            VALUES (%(tracking_number)s, %(flavour)s, %(account)s, %(reference)s,
                    %(key)s, %(service)s, %(origin)s, %(destination)s,
                    %(export_declaration_no)s, 'live', %(script)s, %(label)s,
                    %(commercial_invoice)s, %(now)s, %(weight_g)s,
                    %(volumetric_weight_g)s, %(duties_paid)s, %(goods_value_vnd)s,
                    %(original_export_declaration_no)s)
            ON CONFLICT (account, idempotency_key) WHERE flavour = 'keyed'
            DO NOTHING
            RETURNING tracking_number
            """,
            {
                "tracking_number": tracking_number,
                "flavour": flavour,
                "account": account,
                "reference": booking.reference,
                "key": key if flavour == "keyed" else None,
                "service": booking.service,
                "origin": booking.shipper.country,
                "destination": booking.receiver.country,
                "export_declaration_no": export_declaration_no,
                "script": script_of(booking.receiver.line1),
                "label": label_pdf,
                "commercial_invoice": invoice_pdf,
                "now": clock(),
                "weight_g": parcel.weight_g,
                "volumetric_weight_g": volumetric_g(
                    parcel.length_mm, parcel.width_mm, parcel.height_mm
                ),
                "duties_paid": booking.incoterm == "ddp",
                "goods_value_vnd": goods_value,
                "original_export_declaration_no": (
                    booking.original_export_declaration_no
                ),
            },
        )
        answer = LabelAnswer(
            tracking_number=tracking_number,
            export_declaration_no=export_declaration_no,
            label_pdf=label_pdf,
            commercial_invoice_pdf=invoice_pdf,
        )
        if not booked:
            # The same key booked meanwhile: its label is the answer.
            assert key is not None
            earlier = await _keyed_label(conn, account, key)
            assert earlier is not None
            answer = earlier
    match fault:
        case "fail_500_after_work":
            return error_answer(500, "internal_error")
        case "timeout_after_work":
            await hang()
        case (
            "fail_500"
            | "not_served"
            | "undecodable"
            | "parts_mismatch"
            | "other_currency"
            | "already_expired"
            | None
        ):
            pass
    return json_answer(answer, 201)


async def handle_find(
    request: Request, database_url: str, open_connection: Connect, hang: Hang
) -> Response:
    flavour = flavour_of(request)
    if flavour is None:
        return error_answer(404, "unknown_flavour")
    reference = request.query_params.get("reference")
    if not reference:
        return error_answer(400, "reference_required")
    async with await open_connection(database_url) as conn:
        async with transaction(conn):
            fault = await _take_fault(conn, "find")
        if fault == "fail_500":
            return error_answer(500, "internal_error")
        rows = await fetch_all(
            conn,
            """
            SELECT tracking_number, export_declaration_no, state::text AS state, label,
                   commercial_invoice
            FROM carrier_shipment
            WHERE flavour = %(flavour)s AND account = %(account)s
              AND reference = %(reference)s
            ORDER BY created_at, tracking_number
            """,
            {
                "flavour": flavour,
                "account": request.path_params["account"],
                "reference": reference,
            },
            _FoundRow,
        )
    if fault == "timeout_after_work":
        await hang()
    found: list[FoundAnswer] = []
    for row in rows:
        found.append(
            FoundAnswer(
                tracking_number=row.tracking_number,
                export_declaration_no=row.export_declaration_no,
                state="cancelled" if row.state == "cancelled" else "live",
                label_pdf=row.label,
                commercial_invoice_pdf=row.commercial_invoice,
            )
        )
    return json_answer(FindAnswer(found))


@dataclass(frozen=True)
class _ToCancel:
    state: str
    has_events: bool


async def _cancel_label(
    conn: FakeConnection, flavour: Flavour, account: str, tracking_number: str
) -> Response | None:
    """None: the label is cancelled, now or before. Under its row lock, which a
    release takes too: a label is cancelled or picked up first, never both at
    once."""
    label = await fetch_one(
        conn,
        """
        SELECT s.state::text AS state,
               EXISTS (SELECT 1 FROM carrier_track_event e
                       WHERE e.tracking_number = s.tracking_number) AS has_events
        FROM carrier_shipment s
        WHERE s.flavour = %(flavour)s AND s.account = %(account)s
          AND s.tracking_number = %(tracking_number)s
        FOR UPDATE OF s
        """,
        {
            "flavour": flavour,
            "account": account,
            "tracking_number": tracking_number,
        },
        _ToCancel,
    )
    if label is None:
        return error_answer(404, "not_found")
    if label.state == "cancelled":
        return None
    if label.has_events:
        return error_answer(409, "not_cancellable", "we have the parcel")
    await conn.execute(
        "UPDATE carrier_shipment SET state = 'cancelled'"
        " WHERE tracking_number = %(tracking_number)s",
        {"tracking_number": tracking_number},
    )
    return None


async def handle_cancel_by_phone(
    request: Request, database_url: str, open_connection: Connect
) -> Response:
    flavour = flavour_of(request)
    if flavour is None:
        return error_answer(404, "unknown_flavour")
    async with await open_connection(database_url) as conn, transaction(conn):
        refused = await _cancel_label(
            conn,
            flavour,
            request.path_params["account"],
            request.path_params["tracking_number"],
        )
    return json_answer(CancelAnswer("cancelled")) if refused is None else refused


async def handle_cancel(
    request: Request, database_url: str, open_connection: Connect, hang: Hang
) -> Response:
    flavour = flavour_of(request)
    if flavour is None:
        return error_answer(404, "unknown_flavour")
    if flavour == "plain":
        return error_answer(405, "no_such_call")
    async with await open_connection(database_url) as conn, transaction(conn):
        fault = await _take_fault(conn, "cancel")
        if fault == "fail_500":
            return error_answer(500, "internal_error")
        refused = await _cancel_label(
            conn,
            flavour,
            request.path_params["account"],
            request.path_params["tracking_number"],
        )
    if refused is not None and refused.status_code == 404:
        return refused
    match fault:
        case "fail_500_after_work":
            return error_answer(500, "internal_error")
        case "timeout_after_work":
            await hang()
        case "undecodable":
            return Response(b"<html>maintenance</html>", status_code=200)
        case (
            "fail_500"
            | "not_served"
            | "parts_mismatch"
            | "other_currency"
            | "already_expired"
            | None
        ):
            pass
    return json_answer(CancelAnswer("cancelled")) if refused is None else refused


# --- tracking -------------------------------------------------------------


async def handle_subscribe(
    request: Request, database_url: str, open_connection: Connect
) -> Response:
    flavour = flavour_of(request)
    if flavour is None:
        return error_answer(404, "unknown_flavour")
    try:
        asked = msgspec.json.decode(await request.body(), type=WebhookBody)
    except msgspec.DecodeError:
        return error_answer(400, "invalid_body")
    async with await open_connection(database_url) as conn, transaction(conn):
        await conn.execute(
            """
            INSERT INTO carrier_webhook (flavour, account, url, secret, payload)
            VALUES (%(flavour)s, %(account)s, %(url)s, %(secret)s, %(payload)s)
            ON CONFLICT (flavour, account) DO UPDATE
            SET url = excluded.url, secret = excluded.secret,
                payload = excluded.payload
            """,
            {
                "flavour": flavour,
                "account": request.path_params["account"],
                "url": asked.url,
                "secret": asked.secret,
                "payload": asked.payload,
            },
        )
    return Response(status_code=204)


@dataclass(frozen=True)
class _WebhookRow:
    url: str
    secret: str
    payload: str


async def _webhook(
    conn: FakeConnection, flavour: Flavour, account: str
) -> _WebhookRow | None:
    async with conn.cursor(row_factory=class_row(_WebhookRow)) as cur:
        await cur.execute(
            """
            SELECT url, secret, payload::text AS payload FROM carrier_webhook
            WHERE flavour = %(flavour)s AND account = %(account)s
            """,
            {"flavour": flavour, "account": account},
        )
        return await cur.fetchone()


async def _push(
    webhook: _WebhookRow,
    event: TrackEvent,
    how: PushHow,
    outgoing: httpx2.AsyncClient,
) -> Push:
    if webhook.payload == "thin":
        payload = msgspec.json.encode(ThinWebhook(event.id, event.tracking_number))
    else:
        payload = msgspec.json.encode(FatWebhook([event]))
    signature = sign(webhook.secret, payload)
    if how == "bad_signature":
        signature = sign(webhook.secret + "-wrong", payload)
    delivered = True
    for _ in range(2 if how == "twice" else 1):
        try:
            response = await outgoing.post(
                webhook.url,
                content=payload,
                headers={
                    SIGNATURE_HEADER: signature,
                    "Content-Type": "application/json",
                },
            )
            if response.status_code != 200:
                delivered = False
        except httpx2.TransportError:
            delivered = False
    return "delivered" if delivered else "failed"


@dataclass(frozen=True, kw_only=True)
class _LabelRow:
    reference: str
    script: str
    created_at: datetime


def _script(text: str) -> Script:
    for script in SCRIPTS:
        if script == text:
            return script
    raise AssertionError(f"unknown script {text!r}")


TRACK_EVENT_COLUMNS = "e.id, e.tracking_number, s.reference, e.code, e.occurred_at"


@dataclass(frozen=True, kw_only=True)
class _EventRow:
    id: str
    tracking_number: str
    reference: str
    code: str
    occurred_at: datetime


def _event(row: _EventRow) -> TrackEvent:
    return TrackEvent(
        id=row.id,
        tracking_number=row.tracking_number,
        reference=row.reference,
        code=row.code,
        occurred_at=row.occurred_at,
    )


@dataclass(frozen=True)
class ReleasedStep:
    step: int
    occurred_at: datetime  # never after its release


def occurred_when(
    step: int,
    last_step: int,
    released: list[ReleasedStep],
    booked_at: datetime,
    now: datetime,
) -> datetime:
    """When `step`, released now, occurred: after every earlier step released
    and before every later one, between booking and now, in whole seconds as
    the carrier writes them. The steps up to `last_step`, the last of this
    release, share that time evenly. No time passed, no time between them."""
    before = ReleasedStep(-1, booked_at)
    after = ReleasedStep(last_step, now)
    for other in sorted(released, key=lambda one: one.step):
        if other.step < step:
            before = other
        elif other.step > step:
            after = other
            break
    if after.occurred_at <= before.occurred_at:
        return after.occurred_at.replace(microsecond=0)
    share = (after.occurred_at - before.occurred_at) * (step - before.step)
    return (before.occurred_at + share // (after.step - before.step)).replace(
        microsecond=0
    )


def _steps_to_release(
    asked: ReleaseBody, script: Script, released: list[int]
) -> list[int] | Response:
    """The script steps this release plays, in order, or why none."""
    unreleased: list[int] = []
    for step in range(len(SCRIPTS[script])):
        if step not in released:
            unreleased.append(step)
    if asked.step is not None:
        if asked.step < 0 or asked.step >= len(SCRIPTS[script]):
            return error_answer(400, "no_such_step")
        if asked.step in released:
            return error_answer(409, "already_released")
        return [asked.step]
    if not unreleased:
        return error_answer(409, "script_done")
    if asked.all:
        return unreleased
    return [unreleased[0]]


async def handle_release(
    request: Request,
    database_url: str,
    open_connection: Connect,
    clock: Callable[[], datetime],
    outgoing: httpx2.AsyncClient,
) -> Response:
    """Release events and commit them before pushing, so a thin push's
    fetch finds them."""
    flavour = flavour_of(request)
    if flavour is None:
        return error_answer(404, "unknown_flavour")
    account = request.path_params["account"]
    try:
        asked = msgspec.json.decode(await request.body(), type=ReleaseBody)
    except msgspec.DecodeError:
        return error_answer(400, "invalid_body")
    if asked.all and asked.step is not None:
        return error_answer(400, "step_or_all")
    async with await open_connection(database_url) as conn:
        async with transaction(conn):
            async with conn.cursor(row_factory=class_row(_LabelRow)) as cur:
                await cur.execute(
                    """
                    SELECT s.reference, s.script::text AS script, s.created_at
                    FROM carrier_shipment s
                    WHERE s.flavour = %(flavour)s AND s.account = %(account)s
                      AND s.tracking_number = %(tracking_number)s
                    FOR UPDATE
                    """,
                    {
                        "flavour": flavour,
                        "account": account,
                        "tracking_number": asked.tracking_number,
                    },
                )
                label = await cur.fetchone()
            if label is None:
                return error_answer(404, "unknown_tracking_number")
            script = _script(label.script)
            released_steps = await fetch_all(
                conn,
                """
                SELECT step, least(occurred_at, released_at) AS occurred_at
                FROM carrier_track_event
                WHERE tracking_number = %(tracking_number)s ORDER BY step
                """,
                {"tracking_number": asked.tracking_number},
                ReleasedStep,
            )
            steps = _steps_to_release(asked, script, [s.step for s in released_steps])
            if isinstance(steps, Response):
                return steps
            webhook = await _webhook(conn, flavour, account)
            now = clock()
            events: list[TrackEvent] = []
            for step in steps:
                occurred_at = occurred_when(
                    step, steps[-1], released_steps, label.created_at, now
                )
                released_steps.append(ReleasedStep(step, occurred_at))
                event = TrackEvent(
                    id=await new_id(conn, "TE"),
                    tracking_number=asked.tracking_number,
                    reference=label.reference,
                    code=SCRIPTS[script][step],
                    occurred_at=occurred_at + AHEAD
                    if asked.dated_ahead
                    else occurred_at,
                )
                # `failed` until pushed, so a crash before the push leaves
                # it to a redelivery.
                await conn.execute(
                    """
                    INSERT INTO carrier_track_event
                      (id, tracking_number, step, code, occurred_at, released_at,
                       push)
                    VALUES (%(id)s, %(tracking_number)s, %(step)s,
                            %(code)s, %(occurred_at)s, %(released_at)s, %(push)s)
                    """,
                    {
                        "id": event.id,
                        "tracking_number": event.tracking_number,
                        "step": step,
                        "code": event.code,
                        "occurred_at": event.occurred_at,
                        "released_at": now,
                        "push": "not_subscribed" if webhook is None else "failed",
                    },
                )
                events.append(event)
        released: list[Released] = []
        for event in events:
            push: Push = "not_subscribed"
            if webhook is not None:
                push = await _push(webhook, event, asked.push, outgoing)
                async with transaction(conn):
                    await conn.execute(
                        "UPDATE carrier_track_event SET push = %(push)s "
                        "WHERE id = %(event_id)s",
                        {"push": push, "event_id": event.id},
                    )
            released.append(Released(event, push))
    return json_answer(ReleaseAnswer(released))


async def handle_redeliver(
    request: Request,
    database_url: str,
    open_connection: Connect,
    outgoing: httpx2.AsyncClient,
) -> Response:
    flavour = flavour_of(request)
    if flavour is None:
        return error_answer(404, "unknown_flavour")
    account = request.path_params["account"]
    raw = await request.body()
    try:
        asked = msgspec.json.decode(raw or b"{}", type=RedeliverBody)
    except msgspec.DecodeError:
        return error_answer(400, "invalid_body")
    async with await open_connection(database_url) as conn:
        async with transaction(conn):
            webhook = await _webhook(conn, flavour, account)
            if webhook is None:
                return error_answer(409, "not_subscribed")
            async with conn.cursor(row_factory=class_row(_EventRow)) as cur:
                await cur.execute(
                    f"""
                    SELECT {TRACK_EVENT_COLUMNS}
                    FROM carrier_track_event e
                    JOIN carrier_shipment s USING (tracking_number)
                    WHERE s.flavour = %(flavour)s AND s.account = %(account)s
                      AND (%(all_events)s OR e.push = 'failed')
                    ORDER BY e.seq DESC
                    """,
                    {"flavour": flavour, "account": account, "all_events": asked.all},
                )
                rows = await cur.fetchall()
        delivered = 0
        # Newest first: an older event arrives after a newer one.
        for row in rows:
            push = await _push(webhook, _event(row), "once", outgoing)
            async with transaction(conn):
                await conn.execute(
                    "UPDATE carrier_track_event SET push = %(push)s "
                    "WHERE id = %(event_id)s",
                    {"push": push, "event_id": row.id},
                )
            if push == "delivered":
                delivered += 1
    return json_answer(RedeliverAnswer(delivered))


async def handle_tracking(
    request: Request, database_url: str, open_connection: Connect, hang: Hang
) -> Response:
    """Every released event of one label, in release order: the poll, and
    what a thin push points at."""
    flavour = flavour_of(request)
    if flavour is None:
        return error_answer(404, "unknown_flavour")
    tracking_number = request.query_params.get("tracking_number")
    if not tracking_number:
        return error_answer(400, "tracking_number_required")
    async with await open_connection(database_url) as conn:
        async with transaction(conn):
            fault = await _take_fault(conn, "track")
        if fault == "fail_500":
            return error_answer(500, "internal_error")
        known = await has_row(
            conn,
            """
            SELECT 1 FROM carrier_shipment
            WHERE flavour = %(flavour)s AND account = %(account)s
              AND tracking_number = %(tracking_number)s
            """,
            {
                "flavour": flavour,
                "account": request.path_params["account"],
                "tracking_number": tracking_number,
            },
        )
        if not known:
            return error_answer(404, "unknown_tracking_number")
        async with conn.cursor(row_factory=class_row(_EventRow)) as cur:
            await cur.execute(
                f"""
                SELECT {TRACK_EVENT_COLUMNS}
                FROM carrier_track_event e
                JOIN carrier_shipment s USING (tracking_number)
                WHERE e.tracking_number = %(tracking_number)s
                ORDER BY e.seq
                """,
                {"tracking_number": tracking_number},
            )
            rows = await cur.fetchall()
    events: list[TrackEvent] = []
    for row in rows:
        events.append(_event(row))
    if fault == "timeout_after_work":
        await hang()
    return json_answer(TrackingAnswer(tracking_number, events))


def make_app(
    database_url: str,
    open_connection: Connect,
    outgoing: httpx2.AsyncClient,
    clock: Callable[[], datetime],
    hang: Hang,
) -> Starlette:
    """`outgoing` carries its webhooks; `clock` is the vendor's own time,
    shared with tests as the other fakes'."""

    async def ask(request: Request) -> Response:
        return await handle_ask(request, database_url, open_connection, clock, hang)

    async def set_rate(request: Request) -> Response:
        return await handle_set_rate(request, database_url, open_connection)

    async def script_fault(request: Request) -> Response:
        return await handle_script_fault(request, database_url, open_connection)

    async def book(request: Request) -> Response:
        return await handle_book(request, database_url, open_connection, clock, hang)

    async def find(request: Request) -> Response:
        return await handle_find(request, database_url, open_connection, hang)

    async def cancel(request: Request) -> Response:
        return await handle_cancel(request, database_url, open_connection, hang)

    async def cancel_by_phone(request: Request) -> Response:
        return await handle_cancel_by_phone(request, database_url, open_connection)

    async def subscribe(request: Request) -> Response:
        return await handle_subscribe(request, database_url, open_connection)

    async def release(request: Request) -> Response:
        return await handle_release(
            request, database_url, open_connection, clock, outgoing
        )

    async def redeliver(request: Request) -> Response:
        return await handle_redeliver(request, database_url, open_connection, outgoing)

    async def tracking(request: Request) -> Response:
        return await handle_tracking(request, database_url, open_connection, hang)

    account = "/_fake/carrier/{flavour}/{account}"
    return Starlette(
        routes=[
            Route("/_fake/carrier/rates", set_rate, methods=["POST"]),
            Route("/_fake/carrier/faults", script_fault, methods=["POST"]),
            Route(f"{account}/rates", ask, methods=["POST"]),
            Route(f"{account}/shipments", book, methods=["POST"]),
            Route(f"{account}/shipments", find, methods=["GET"]),
            Route(
                f"{account}/shipments/{{tracking_number}}/cancel-by-phone",
                cancel_by_phone,
                methods=["POST"],
            ),
            Route(
                f"{account}/shipments/{{tracking_number}}/cancel",
                cancel,
                methods=["POST"],
            ),
            Route(f"{account}/webhooks", subscribe, methods=["POST"]),
            Route(f"{account}/events/release", release, methods=["POST"]),
            Route(f"{account}/events/redeliver", redeliver, methods=["POST"]),
            Route(f"{account}/tracking", tracking, methods=["GET"]),
        ]
    )

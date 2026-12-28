"""The staff Shipments page (docs/design-shipments.md §6): every paid
order's shipment, those waiting on a person first. A shipment whose label
failed, or whose booking was lost on a carrier that promises nothing
about a resend, can be booked again: the next request to the carrier. One that never
reached its buyer waits for a person to confirm the refund, on its own page. One
whose polling stopped for want of news can be polled again. Beside them, what
may be wrong with the carriers' events (§7): dates that look misread, and
tracking numbers no shipment has. One shipment's events and corrections are
`mor.web.staff_shipment`.

    GET  /staff/shipments                      the list
    POST /staff/shipments/{shipment_id}/book   book again
    POST /staff/shipments/{shipment_id}/poll   poll again

Correcting the merchant's data waits for the merchant surfaces; until then
it is fixed with the carrier and the merchant by hand, then booked again.
Mounted outside prod only until staff sign-in exists, as the other staff
pages; until then the actor is this page, not a person.
"""

import random
from datetime import datetime, timedelta
from urllib.parse import urlencode

from conventions_core.dates import nato_minute
from html_builder import (
    Child,
    Html,
    a,
    button,
    div,
    form,
    h1,
    h2,
    p,
    strong,
    table,
    tbody,
    td,
    th,
    thead,
    tr,
)
from postgresql_kit.connection import Connect, transaction
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response

from mor.audit import Actor, ActorKind
from mor.carriers.records import CarrierTrackingMode
from mor.db.connect import connect
from mor.ids import ActorId
from mor.public_ids import order_public_id, parse_shipment_id, shipment_public_id
from mor.shipments.flow import (
    BookingRetried,
    NotRetryable,
    NotRetryableReason,
    book_again,
)
from mor.shipments.polling import PolledAgain, PollingNotStopped, poll_again
from mor.shipments.records import (
    BookingState,
    CancellationState,
    PollingState,
    TrackingStatus,
)
from mor.shipments.store import (
    CarrierDates,
    ShipmentSummary,
    UnmatchedLabel,
    carrier_dates,
    read_shipment,
    recent_shipments,
    unmatched_labels,
)
from mor.web.forms import same_origin
from mor.web.staff_layout import staff_page


PAGE = "/staff/shipments"
PERSON = Actor(ActorKind.STAFF, ActorId("staff-shipments-page"))
SHOWN = 100
DELAY_DAYS = 30  # how far back a carrier's shortest delay looks


async def page(
    request: Request, database_url: str, open_connection: Connect, now: datetime
) -> Response:
    async with await connect(database_url, open_connection=open_connection) as conn:
        shipments = await recent_shipments(conn, SHOWN)
        dates = await carrier_dates(conn, now - timedelta(days=DELAY_DAYS))
        unmatched = await unmatched_labels(conn, SHOWN)
    note = request.query_params.get("note")
    return HTMLResponse(render(shipments, dates, unmatched, note).markup)


def _back(note: str) -> Response:
    return RedirectResponse(f"{PAGE}?{urlencode({'note': note})}", status_code=303)


async def book(
    request: Request,
    database_url: str,
    open_connection: Connect,
    now: datetime,
    rng: random.Random,
) -> Response:
    if not same_origin(request):
        return Response("cross-site POST refused", status_code=403)
    shipment_id = parse_shipment_id(request.path_params["shipment_id"])
    if shipment_id is None:
        return Response("no such shipment", status_code=404)
    async with (
        await connect(database_url, open_connection=open_connection) as conn,
        transaction(conn),
    ):
        if await read_shipment(conn, shipment_id) is None:
            return Response("no such shipment", status_code=404)
        retried = await book_again(conn, shipment_id, PERSON, now, rng)
        match retried:
            case BookingRetried():
                return _back(f"{shipment_public_id(shipment_id)} is booked again")
            case NotRetryable(reason=reason):
                return _back(f"not booked again: {_not_retryable(reason)}")


async def poll(
    request: Request,
    database_url: str,
    open_connection: Connect,
    now: datetime,
    rng: random.Random,
) -> Response:
    if not same_origin(request):
        return Response("cross-site POST refused", status_code=403)
    shipment_id = parse_shipment_id(request.path_params["shipment_id"])
    if shipment_id is None:
        return Response("no such shipment", status_code=404)
    async with (
        await connect(database_url, open_connection=open_connection) as conn,
        transaction(conn),
    ):
        if await read_shipment(conn, shipment_id) is None:
            return Response("no such shipment", status_code=404)
        polled = await poll_again(conn, shipment_id, PERSON, now, rng)
        match polled:
            case PolledAgain():
                return _back(f"{shipment_public_id(shipment_id)} is polled again")
            case PollingNotStopped():
                return _back("not polled again: its polling has not stopped")


def _not_retryable(reason: NotRetryableReason) -> str:
    match reason:
        case "not_stuck":
            return "it is booking or booked already"
        case "cancel_asked":
            return "its order is to be cancelled"
        case "refunded_without":
            return "its buyer was refunded without sending the goods back"
        case "ship_from_elsewhere":
            return (
                "its ship-from is not where its service leaves from; book it"
                " with the carrier by hand"
            )
        case "no_carrier_account":
            return "its carrier has no account here yet"


def _action(shipment: ShipmentSummary) -> Html | None:
    if shipment.cancellation == CancellationState.BY_HAND:
        return a(
            {"href": f"{PAGE}/{shipment_public_id(shipment.id)}#cancelling"},
            "Say what the carrier answered",
        )
    if shipment.refund_unconfirmed:
        return a(
            {"href": f"{PAGE}/{shipment_public_id(shipment.id)}#undelivered"},
            "Refund the buyer",
        )
    match shipment.booking_state:
        case BookingState.LABEL_FAILED | BookingState.NEEDS_PERSON:
            if shipment.refunded_without:
                return None
            return form(
                {
                    "method": "post",
                    "action": f"{PAGE}/{shipment_public_id(shipment.id)}/book",
                },
                button({"type": "submit"}, "Book again"),
            )
        case (
            BookingState.BOOKING | BookingState.DEDUPLICATING | BookingState.CANCELLING
        ):
            return None
        case BookingState.LABELLED | BookingState.CANCELLED:
            pass
    match shipment.polling_state:
        case PollingState.STOPPED:
            return form(
                {
                    "method": "post",
                    "action": f"{PAGE}/{shipment_public_id(shipment.id)}/poll",
                },
                button({"type": "submit"}, "Poll again"),
            )
        case PollingState.NOT_POLLED | PollingState.POLLING | PollingState.OVER:
            return None


def _why(shipment: ShipmentSummary) -> str:
    parts: list[str] = []
    if shipment.failure is not None:
        parts.append(shipment.failure.value)
    if shipment.detail is not None:
        parts.append(shipment.detail)
    if shipment.polling_state == PollingState.STOPPED:
        parts.append("no news from the carrier for long, no longer polled")
    if shipment.cancellation == CancellationState.BY_HAND:
        parts.append("to be cancelled: ask the carrier")
    if (
        shipment.booking_state == BookingState.CANCELLED
        and shipment.tracking_status != TrackingStatus.NONE
        and shipment.waits_for_person
    ):
        parts.append("the carrier has the parcel though its label is cancelled")
    if shipment.refund_unconfirmed:
        parts.append("the buyer has no parcel and is not refunded yet")
    if shipment.turned_up:
        parts.append("delivered after its buyer was refunded for it")
    if shipment.refunded_without:
        parts.append(_not_retryable("refunded_without"))
    return ": ".join(parts)


def _table(shipments: list[ShipmentSummary]) -> Html:
    if not shipments:
        return p({"class": "muted"}, "No shipments yet.")
    rows: list[Child] = []
    for shipment in shipments:
        rows.append(
            tr(
                {},
                td(
                    {},
                    a(
                        {"href": f"{PAGE}/{shipment_public_id(shipment.id)}"},
                        shipment_public_id(shipment.id),
                    ),
                ),
                td({}, order_public_id(shipment.order_id)),
                td({}, shipment.merchant_name),
                td({}, f"{shipment.carrier} {shipment.service}"),
                td({}, shipment.incoterm.value.upper()),
                td({}, shipment.booking_state.value),
                td({}, _why(shipment)),
                td({}, shipment.tracking_number or ""),
                td({}, shipment.tracking_status.value),
                td({"class": "num"}, str(shipment.book_requests)),
                td({}, nato_minute(shipment.updated_at)),
                td({}, _action(shipment)),
            )
        )
    return div(
        {"class": "scroll"},
        table(
            {"class": "grid"},
            thead(
                {},
                tr(
                    {},
                    th({}, "Shipment"),
                    th({}, "Order"),
                    th({}, "Merchant"),
                    th({}, "Service"),
                    th({}, "Incoterm"),
                    th({}, "Booking"),
                    th({}, "Why"),
                    th({}, "Tracking number"),
                    th({}, "Tracking"),
                    th({}, "Book requests"),
                    th({}, "Changed"),
                    th({}, ""),
                ),
            ),
            tbody({}, rows),
        ),
    )


def _hours(span: timedelta) -> str:
    minutes = span // timedelta(minutes=1)
    return f"{minutes // 60} h {minutes % 60} min"


def _shortest_delay(carrier: CarrierDates) -> str:
    """A polled event also waited for its poll, so its delay says little."""
    match carrier.tracking_mode:
        case CarrierTrackingMode.POLL:
            return "polled"
        case CarrierTrackingMode.PUSH_FAT | CarrierTrackingMode.PUSH_THIN:
            if carrier.shortest_delay is None:
                return "no event"
            return _hours(carrier.shortest_delay)


def _dates(carriers: list[CarrierDates]) -> list[Child]:
    if not carriers:
        return []
    ahead = False
    rows: list[Child] = []
    for carrier in carriers:
        furthest = ""
        if carrier.furthest_ahead is not None:
            ahead = True
            furthest = _hours(carrier.furthest_ahead)
        rows.append(
            tr(
                {},
                td({}, carrier.carrier),
                td({"class": "num"}, str(carrier.events)),
                td({"class": "num"}, str(carrier.dated_ahead)),
                td({"class": "num"}, furthest),
                td({"class": "num"}, _shortest_delay(carrier)),
            )
        )
    return [
        h2({}, "Event dates by carrier"),
        p(
            {},
            strong({}, "Some events are dated in the future."),
            " They count from when we received them. Whole hours, on every event,"
            " mean we misread the carrier's time zone.",
        )
        if ahead
        else None,
        p(
            {"class": "muted"},
            "A pushed event comes within minutes of its date. A shortest delay of"
            " whole hours means we read the carrier's dates too early.",
        ),
        div(
            {"class": "scroll"},
            table(
                {"class": "grid"},
                thead(
                    {},
                    tr(
                        {},
                        th({}, "Carrier"),
                        th({}, "Events"),
                        th({}, "Dated ahead"),
                        th({}, "Furthest ahead"),
                        th({}, f"Shortest delay, last {DELAY_DAYS} days"),
                    ),
                ),
                tbody({}, rows),
            ),
        ),
    ]


def _unmatched(labels: list[UnmatchedLabel]) -> list[Child]:
    if not labels:
        return []
    rows: list[Child] = []
    for label in labels:
        rows.append(
            tr(
                {},
                td({}, label.carrier),
                td({}, label.tracking_number),
                td({}, "extra label we cancel" if label.extra_label else "unknown"),
                td({"class": "num"}, str(label.events)),
                td({}, nato_minute(label.first_received_at)),
                td({}, nato_minute(label.last_received_at)),
            )
        )
    return [
        h2({}, "Events of no shipment"),
        p(
            {"class": "muted"},
            "Tracking numbers our carriers sent events for that no booked shipment"
            f" has, the newest {SHOWN}, unknown ones first. An unknown one may be"
            " a label whose booking is not finished yet: its events are matched"
            " once it is. If it stays, ask the carrier whose it is.",
        ),
        div(
            {"class": "scroll"},
            table(
                {"class": "grid"},
                thead(
                    {},
                    tr(
                        {},
                        th({}, "Carrier"),
                        th({}, "Tracking number"),
                        th({}, "What it is"),
                        th({}, "Events"),
                        th({}, "First received"),
                        th({}, "Last received"),
                    ),
                ),
                tbody({}, rows),
            ),
        ),
    ]


def render(
    shipments: list[ShipmentSummary],
    dates: list[CarrierDates],
    unmatched: list[UnmatchedLabel],
    note: str | None,
) -> Html:
    return staff_page(
        "Shipments",
        PAGE,
        ("table_filter.js",),
        h1({}, "Shipments"),
        p({"role": "status"}, strong({}, note)) if note else None,
        p(
            {"class": "muted"},
            "Each paid order's shipment and each return's, those waiting on a person"
            f" first, then the newest {SHOWN}. Book again sends the next request to the"
            " carrier. A shipment that needs a person lost its answer on a"
            " carrier that keeps no keys: check with the carrier first, as it"
            " may hold a label already. A parcel its carrier has said nothing"
            " new about for long is no longer polled: ask the carrier where it"
            " is, then poll it again. A shipment's own page shows what its"
            " carrier said, and corrects it. A parcel that never arrived is"
            " refunded there, once a person confirms it.",
        ),
        _dates(dates),
        _unmatched(unmatched),
        _table(shipments),
    )

"""The staff Shipments page (docs/plan-shipments.md §6): every paid
order's shipment, those waiting on a person first. A shipment whose label
failed, or whose booking was lost on a carrier that promises nothing
about a resend, can be booked again: the next request to the carrier. One
whose polling stopped for want of news can be polled again.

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
from mor.shipments.records import BookingState, PollingState
from mor.shipments.store import (
    DatedAhead,
    ShipmentSummary,
    carriers_dating_ahead,
    recent_shipments,
)
from mor.web.forms import same_origin
from mor.web.staff_layout import staff_page


PAGE = "/staff/shipments"
PERSON = Actor(ActorKind.STAFF, ActorId("staff-shipments-page"))
SHOWN = 100


async def page(
    request: Request, database_url: str, open_connection: Connect
) -> Response:
    async with await connect(database_url, open_connection=open_connection) as conn:
        shipments = await recent_shipments(conn, SHOWN)
        ahead = await carriers_dating_ahead(conn)
    note = request.query_params.get("note")
    return HTMLResponse(render(shipments, ahead, note).markup)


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
        case "ship_from_elsewhere":
            return (
                "its ship-from is not where its service leaves from; book it"
                " with the carrier by hand"
            )
        case "no_carrier_account":
            return "its carrier has no account here yet"


def _action(shipment: ShipmentSummary) -> Html | None:
    match shipment.booking_state:
        case BookingState.LABEL_FAILED | BookingState.NEEDS_PERSON:
            return form(
                {
                    "method": "post",
                    "action": f"{PAGE}/{shipment_public_id(shipment.id)}/book",
                },
                button({"type": "submit"}, "Book again"),
            )
        case BookingState.BOOKING | BookingState.DEDUPLICATING:
            return None
        case BookingState.LABELLED:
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
    return ": ".join(parts)


def _table(shipments: list[ShipmentSummary]) -> Html:
    if not shipments:
        return p({"class": "muted"}, "No shipments yet.")
    rows: list[Child] = []
    for shipment in shipments:
        rows.append(
            tr(
                {},
                td({}, shipment_public_id(shipment.id)),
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
            {"class": "data"},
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


def _ahead(carriers: list[DatedAhead]) -> list[Child]:
    if not carriers:
        return []
    rows: list[Child] = []
    for carrier in carriers:
        minutes = carrier.furthest // timedelta(minutes=1)
        rows.append(
            tr(
                {},
                td({}, carrier.carrier),
                td({"class": "num"}, str(carrier.dated_ahead)),
                td({"class": "num"}, str(carrier.events)),
                td({"class": "num"}, f"{minutes // 60} h {minutes % 60} min"),
            )
        )
    return [
        h2({}, "Events dated in the future"),
        p(
            {"class": "muted"},
            "These carriers dated events after we received them, which counts them"
            " from when we did. Whole hours, on every event, mean we misread the"
            " carrier's time zone.",
        ),
        div(
            {"class": "scroll"},
            table(
                {"class": "data"},
                thead(
                    {},
                    tr(
                        {},
                        th({}, "Carrier"),
                        th({}, "Dated ahead"),
                        th({}, "Events"),
                        th({}, "Furthest"),
                    ),
                ),
                tbody({}, rows),
            ),
        ),
    ]


def render(
    shipments: list[ShipmentSummary], ahead: list[DatedAhead], note: str | None
) -> Html:
    return staff_page(
        "Shipments",
        PAGE,
        ("table_filter.js",),
        h1({}, "Shipments"),
        p({"role": "status"}, strong({}, note)) if note else None,
        p(
            {"class": "muted"},
            "Each paid order's shipment, those waiting on a person first, then"
            f" the newest {SHOWN}. Book again sends the next request to the"
            " carrier. A shipment that needs a person lost its answer on a"
            " carrier that keeps no keys: check with the carrier first, as it"
            " may hold a label already. A parcel its carrier has said nothing"
            " new about for long is no longer polled: ask the carrier where it"
            " is, then poll it again.",
        ),
        _ahead(ahead),
        _table(shipments),
    )

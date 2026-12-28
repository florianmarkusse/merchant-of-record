"""The staff page of one shipment (docs/design-shipments.md §7, Corrections):
what its carrier said, with the bytes each event came from, what a person
corrected, and what the shipment went through. A person corrects it here, after
seeing what that changes.

    GET  /staff/shipments/{shipment_id}           the shipment
    GET  /staff/shipments/{shipment_id}/correct   what a correction would change
    POST /staff/shipments/{shipment_id}/correct   correct it
    POST /staff/shipments/{shipment_id}/cancel    cancel its order, or say what the
                                                  carrier answered a person
    POST /staff/shipments/{shipment_id}/refund    refund an order whose parcel never
                                                  reached its buyer

Mounted outside prod only until staff sign-in exists, as the other staff pages.
"""

import random
from dataclasses import dataclass
from datetime import datetime
from typing import Literal
from urllib.parse import urlencode

import msgspec
from conventions_core.dates import nato_minute
from html_builder import (
    Child,
    Html,
    a,
    button,
    details,
    div,
    form,
    h1,
    h2,
    input_,
    label,
    li,
    option,
    p,
    pre,
    section,
    select,
    span,
    strong,
    summary,
    table,
    tbody,
    td,
    th,
    thead,
    tr,
    ul,
)
from postgresql_kit.connection import Connect, transaction
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response

from mor.audit import ActorKind
from mor.carriers.port import ShipmentEventKind
from mor.dates import parse_utc_minute, utc_minute_text
from mor.db.connect import Connection, connect
from mor.ids import CarrierEventId, CorrectionNumber, ShipmentId
from mor.markets.records import UndeliverableOutcome
from mor.markets.store import market_in_force
from mor.public_ids import (
    order_public_id,
    parse_shipment_id,
    return_public_id,
    shipment_public_id,
)
from mor.quote.returning import undeliverable_outcome
from mor.refunds.records import RefundReason
from mor.refunds.requests import NotRefundable, RefundMade
from mor.refunds.undelivered import (
    NothingLeft,
    NotUndelivered,
    UndeliveredReason,
    UndeliveredRefunds,
    reasons_for,
    refund_undelivered,
    undelivered,
    undelivered_refunds,
)
from mor.shipments.cancellations import read_cancellation
from mor.shipments.cancelling import (
    CancelEnded,
    IsAReturn,
    NotByHand,
    OnItsWay,
    ask_cancel,
    cancel_offered,
    carrier_has_it,
    confirm_cancelled,
)
from mor.shipments.correction_store import shipment_corrections
from mor.shipments.corrections import (
    STATABLE,
    Corrected,
    NotCorrectable,
    NotCorrectableReason,
    Outcome,
    correct,
    preview_correction,
    shown_as,
    target_of,
)
from mor.shipments.flow import receiver_of
from mor.shipments.history import (
    RecordedEvent,
    StoredBody,
    recorded_events,
    stored_bodies,
)
from mor.shipments.records import (
    BookingState,
    Cancellation,
    CancellationState,
    CarrierTarget,
    Change,
    Correction,
    CorrectionAction,
    CountAgain,
    Disregard,
    OfReturn,
    PollingState,
    ReachedMilestone,
    RuleRun,
    Shipment,
    State,
    StatedTarget,
    Target,
    ToBuyer,
    TrackingStatus,
    label_of,
)
from mor.shipments.store import reached_milestones, read_shipment, shipment_events
from mor.shipments.tracking import events_in_force
from mor.web.forms import read_form, same_origin
from mor.web.staff_layout import money_text, staff_page
from mor.web.staff_shipments import PAGE, PERSON


class CorrectionForm(
    msgspec.Struct, frozen=True, forbid_unknown_fields=True, kw_only=True
):
    """What a person wants corrected: `kind` and `occurred_at` of an event
    stated, else the event it is about, by one of its two ids. `reason` and
    `shown` come with the confirmation."""

    action: CorrectionAction
    kind: str = ""
    occurred_at: str = ""
    carrier_event_id: CarrierEventId = CarrierEventId("")
    stated_number: str = ""
    reason: str = ""
    shown: str = ""


def _target(sent: CorrectionForm) -> Target | None:
    if sent.carrier_event_id:
        return CarrierTarget(sent.carrier_event_id)
    # No more digits than the column holds.
    if len(sent.stated_number) <= 9 and sent.stated_number.isdecimal():
        return StatedTarget(CorrectionNumber(int(sent.stated_number)))
    return None


def _change(sent: CorrectionForm) -> Change | None:
    match sent.action:
        case CorrectionAction.STATE:
            occurred_at = parse_utc_minute(sent.occurred_at)
            for kind in STATABLE:
                if kind.value == sent.kind and occurred_at is not None:
                    return State(kind, occurred_at)
            return None
        case CorrectionAction.DISREGARD:
            target = _target(sent)
            return None if target is None else Disregard(target)
        case CorrectionAction.COUNT_AGAIN:
            target = _target(sent)
            return None if target is None else CountAgain(target)
        case CorrectionAction.RULE_RUN:
            return None  # by the command alone (mor.shipments.rule_run)


# --- handlers -----------------------------------------------------------------


@dataclass(frozen=True, kw_only=True)
class ShipmentHistory:
    shipment: Shipment
    events: list[RecordedEvent]
    bodies: list[StoredBody]
    corrections: list[Correction]
    in_force: frozenset[Target]
    reached: list[ReachedMilestone]
    cancellation: Cancellation | None
    refunds: UndeliveredRefunds
    if_undeliverable: UndeliverableOutcome  # as the market data has it today


async def _if_undeliverable(
    conn: Connection, shipment: Shipment
) -> UndeliverableOutcome:
    market = await market_in_force(conn)
    if market is None:
        return UndeliverableOutcome.UNKNOWN
    receiver = await receiver_of(conn, shipment)
    return undeliverable_outcome(market, shipment.service, receiver.country)


async def page(
    request: Request, database_url: str, open_connection: Connect, now: datetime
) -> Response:
    shipment_id = parse_shipment_id(request.path_params["shipment_id"])
    if shipment_id is None:
        return Response("no such shipment", status_code=404)
    async with await connect(database_url, open_connection=open_connection) as conn:
        shipment = await read_shipment(conn, shipment_id)
        if shipment is None:
            return Response("no such shipment", status_code=404)
        corrections = await shipment_corrections(conn, shipment_id)
        in_force: set[Target] = set()
        for event in events_in_force(
            await shipment_events(conn, shipment_id), corrections
        ):
            in_force.add(target_of(event))
        history = ShipmentHistory(
            shipment=shipment,
            events=await recorded_events(conn, shipment_id),
            bodies=await stored_bodies(conn, shipment_id),
            corrections=corrections,
            in_force=frozenset(in_force),
            reached=await reached_milestones(conn, shipment_id),
            cancellation=await read_cancellation(conn, shipment_id),
            refunds=await undelivered_refunds(conn, shipment),
            if_undeliverable=await _if_undeliverable(conn, shipment),
        )
    note = request.query_params.get("note")
    return HTMLResponse(render_shipment(history, note, now).markup)


def _back(shipment_id: ShipmentId, note: str) -> Response:
    return RedirectResponse(
        f"{_address(shipment_id)}?{urlencode({'note': note})}", status_code=303
    )


async def preview(
    request: Request, database_url: str, open_connection: Connect, now: datetime
) -> Response:
    shipment_id = parse_shipment_id(request.path_params["shipment_id"])
    if shipment_id is None:
        return Response("no such shipment", status_code=404)
    try:
        sent = msgspec.convert(dict(request.query_params), CorrectionForm)
    except msgspec.ValidationError:
        return Response("bad form", status_code=400)
    change = _change(sent)
    if change is None:
        return _back(shipment_id, "not corrected: say what happened, and when")
    async with await connect(database_url, open_connection=open_connection) as conn:
        shipment = await read_shipment(conn, shipment_id)
        if shipment is None:
            return Response("no such shipment", status_code=404)
        outcome = await preview_correction(conn, shipment, change, PERSON, now)
    match outcome:
        case NotCorrectable(reason=reason):
            return _back(shipment_id, f"not corrected: {_not_correctable(reason)}")
        case Outcome():
            return HTMLResponse(render_preview(shipment, sent, change, outcome).markup)


async def post_correction(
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
    sent = await read_form(request, CorrectionForm)
    if sent is None:
        return Response("bad form", status_code=400)
    change = _change(sent)
    if change is None:
        return Response("bad form", status_code=400)
    reason = sent.reason.strip()
    if not reason:
        return _back(shipment_id, "not corrected: say why")
    async with (
        await connect(database_url, open_connection=open_connection) as conn,
        transaction(conn),
    ):
        if await read_shipment(conn, shipment_id) is None:
            return Response("no such shipment", status_code=404)
        corrected = await correct(
            conn, shipment_id, change, reason, sent.shown, PERSON, now, rng
        )
        match corrected:
            case Corrected(number=number):
                return _back(shipment_id, f"correction {number} made")
            case NotCorrectable(reason=refused):
                return _back(shipment_id, f"not corrected: {_not_correctable(refused)}")


class CancelForm(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """`ask`: cancel the order. The others: what the carrier told a person."""

    step: Literal["ask", "cancelled", "carrier_has_it"]


def _asked_note(asked: Cancellation | OnItsWay | IsAReturn) -> str:
    match asked:
        case IsAReturn():
            return "not cancelled: this parcel is a return"
        case OnItsWay():
            return "not cancelled: the carrier has the parcel"
        case Cancellation(state=state):
            return _cancellation(state)


def _ended_note(ended: CancelEnded | NotByHand) -> str:
    match ended:
        case CancelEnded():
            return "the carrier's answer is recorded"
        case NotByHand():
            return "not recorded: no such answer is waited for any more"


async def post_cancel(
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
    sent = await read_form(request, CancelForm)
    if sent is None:
        return Response("bad form", status_code=400)
    async with (
        await connect(database_url, open_connection=open_connection) as conn,
        transaction(conn),
    ):
        if await read_shipment(conn, shipment_id) is None:
            return Response("no such shipment", status_code=404)
        match sent.step:
            case "ask":
                note = _asked_note(
                    await ask_cancel(conn, shipment_id, PERSON, now, rng)
                )
            case "cancelled":
                note = _ended_note(
                    await confirm_cancelled(conn, shipment_id, PERSON, now, rng)
                )
            case "carrier_has_it":
                note = _ended_note(
                    await carrier_has_it(conn, shipment_id, PERSON, now, rng)
                )
    return _back(shipment_id, note)


class UndeliveredForm(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """`seen`: the status the person decided on."""

    seen: TrackingStatus
    reason: RefundReason


def _of_undelivered(reason: RefundReason) -> UndeliveredReason | None:
    match reason:
        case RefundReason.LOST | RefundReason.UNDELIVERABLE:
            return reason
        case (
            RefundReason.WITHDRAWAL
            | RefundReason.DEFECTIVE
            | RefundReason.NOT_AS_DESCRIBED
            | RefundReason.CANCELLED
            | RefundReason.OUT_OF_STOCK
            | RefundReason.SECOND_CAPTURE
        ):
            return None


def _refund_note(
    refunded: RefundMade | NotRefundable | NotUndelivered | NothingLeft,
) -> str:
    match refunded:
        case RefundMade(amount=amount):
            return f"{money_text(amount)} goes back to the buyer"
        case NothingLeft():
            return "not refunded: nothing is left to give back"
        case NotUndelivered(status=status):
            return (
                f"not refunded: the parcel is {_status(status)} now; look again before"
                " you decide"
            )
        case NotRefundable(reason=reason):
            return f"not refunded: {reason.replace('_', ' ')}"


async def post_refund(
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
    sent = await read_form(request, UndeliveredForm)
    reason = None if sent is None else _of_undelivered(sent.reason)
    if sent is None or reason is None:
        return Response("bad form", status_code=400)
    async with (
        await connect(database_url, open_connection=open_connection) as conn,
        transaction(conn),
    ):
        if await read_shipment(conn, shipment_id) is None:
            return Response("no such shipment", status_code=404)
        refunded = await refund_undelivered(
            conn, shipment_id, sent.seen, reason, PERSON, now, rng
        )
    return _back(shipment_id, _refund_note(refunded))


# --- the pages ----------------------------------------------------------------


def _address(shipment_id: ShipmentId) -> str:
    return f"{PAGE}/{shipment_public_id(shipment_id)}"


def _not_correctable(reason: NotCorrectableReason) -> str:
    match reason:
        case "not_labelled":
            return "it has no label"
        case "not_statable":
            return "a person cannot state that"
        case "in_the_future":
            return "that moment has not come yet"
        case "before_the_shipment":
            return "that is before the shipment was made"
        case "no_such_event":
            return "it has no such event"
        case "disregarded_already":
            return "that event is disregarded already"
        case "counts_already":
            return "that event counts already"
        case "outcome_changed":
            return (
                "something else changed the shipment meanwhile, or this form was"
                " sent before; look again"
            )


def _kind(kind: ShipmentEventKind) -> str:
    return kind.value.replace("_", " ")


def _about(target: Target) -> str:
    match target:
        case CarrierTarget(carrier_event_id=carrier_event_id):
            return f"the carrier's event {carrier_event_id}"
        case StatedTarget(number=number):
            return f"what correction {number} stated"


def _what(change: Change | RuleRun) -> str:
    match change:
        case State(kind=kind, occurred_at=occurred_at):
            return f"State: {_kind(kind)}, {nato_minute(occurred_at)}"
        case Disregard(target=target):
            return f"Disregard {_about(target)}"
        case CountAgain(target=target):
            return f"Count {_about(target)} again"
        case RuleRun():
            return "A changed rule, run again"


def _grid(headings: tuple[str, ...], rows: list[Child]) -> Html:
    heads: list[Child] = []
    for heading in headings:
        heads.append(th({}, heading))
    return div(
        {"class": "scroll"},
        table({"class": "grid"}, thead({}, tr({}, heads)), tbody({}, rows)),
    )


def _turn_link(shipment: Shipment, target: Target, counts: bool) -> Html:
    """To the preview of disregarding an event, or of counting it again."""
    action = CorrectionAction.DISREGARD if counts else CorrectionAction.COUNT_AGAIN
    query = {"action": action.value}
    match target:
        case CarrierTarget(carrier_event_id=carrier_event_id):
            query["carrier_event_id"] = str(carrier_event_id)
        case StatedTarget(number=number):
            query["stated_number"] = str(number)
    text = "Disregard" if counts else "Count again"
    return a(
        {
            "href": f"{_address(shipment.id)}/correct?{urlencode(query)}",
            "aria-label": f"{text}: {_about(target)}",
        },
        text,
    )


def _events(history: ShipmentHistory) -> Html:
    if not history.events:
        return p({"class": "muted"}, "The carrier has said nothing yet.")
    rows: list[Child] = []
    for event in history.events:
        target = CarrierTarget(event.carrier_event_id)
        counts = target in history.in_force
        kind = _kind(event.kind)
        if event.read_by is not None:
            kind = f"{kind} (read again by correction {event.read_by})"
        rows.append(
            tr(
                {},
                td({}, event.carrier_event_id),
                td({}, kind),
                td({}, event.carrier_code),
                td({}, nato_minute(event.occurred_at)),
                td({}, nato_minute(event.received_at)),
                td({}, "yes" if counts else "no, disregarded"),
                td({}, _turn_link(history.shipment, target, counts)),
            )
        )
    return _grid(
        (
            "Carrier's id",
            "What happened",
            "Carrier's code",
            "Carrier's date",
            "Received",
            "Counts",
            "Correct",
        ),
        rows,
    )


def _corrections(history: ShipmentHistory) -> Html:
    if not history.corrections:
        return p({"class": "muted"}, "None.")
    rows: list[Child] = []
    for correction in history.corrections:
        counts = ""
        link: Child = None
        if isinstance(correction.change, State):
            target = StatedTarget(correction.number)
            in_force = target in history.in_force
            counts = "yes" if in_force else "no, disregarded"
            link = _turn_link(history.shipment, target, in_force)
        rows.append(
            tr(
                {},
                td({"class": "num"}, str(correction.number)),
                td({}, _what(correction.change)),
                td({}, correction.reason),
                td({}, correction.actor.id),
                td({}, nato_minute(correction.created_at)),
                td({}, counts),
                td({}, link),
            )
        )
    return _grid(
        ("Number", "What", "Why", "Who", "When", "Counts", "Correct"),
        rows,
    )


def _milestones(history: ShipmentHistory) -> Html:
    if not history.reached:
        return p({"class": "muted"}, "None yet.")
    rows: list[Child] = []
    for reached in history.reached:
        cause = "the carrier's event"
        if reached.correction_number is not None:
            cause = f"correction {reached.correction_number}"
        rows.append(
            tr(
                {},
                td({}, reached.milestone.value.replace("_", " ")),
                td({"class": "num"}, str(reached.number)),
                td({}, nato_minute(reached.occurred_at)),
                td({}, cause),
            )
        )
    return _grid(("Milestone", "How often", "Date", "Brought by"), rows)


def _bodies(history: ShipmentHistory) -> list[Child]:
    shown: list[Child] = []
    for stored in history.bodies:
        ids: list[str] = []
        for event in history.events:
            if event.inbox_id == stored.id:
                ids.append(str(event.carrier_event_id))
        shown.append(
            details(
                {},
                summary(
                    {},
                    f"{nato_minute(stored.received_at)}, {stored.mode.value}:"
                    f" {', '.join(ids)}",
                ),
                div(
                    {"class": "scroll"},
                    pre({}, stored.body.decode("utf-8", errors="replace")),
                ),
            )
        )
    if not shown:
        shown.append(p({"class": "muted"}, "Nothing."))
    return shown


def _cancellation(state: CancellationState) -> str:
    match state:
        case CancellationState.ASKED:
            return "the order is being cancelled"
        case CancellationState.BY_HAND:
            return "the order is to be cancelled: ask the carrier"
        case CancellationState.CANCELLED:
            return "the order is cancelled"
        case CancellationState.TOO_LATE:
            return "not cancelled: the carrier has the parcel"


def _asker(kind: ActorKind) -> str:
    match kind:
        case ActorKind.BUYER:
            return "the buyer"
        case ActorKind.MERCHANT_API_KEY | ActorKind.MERCHANT_SHOP:
            return "the merchant"
        case ActorKind.STAFF:
            return "staff"
        case ActorKind.SYSTEM:
            return "the system"


def _cancel_step(shipment: Shipment, step: str, text: str) -> Html:
    return form(
        {
            "class": "order",
            "method": "post",
            "action": f"{_address(shipment.id)}/cancel",
        },
        input_({"type": "hidden", "name": "step", "value": step}),
        p({}, button({"type": "submit"}, text)),
    )


def _cancel_section(shipment: Shipment, asked: Cancellation | None) -> list[Child]:
    if asked is None:
        if not cancel_offered(shipment, asked):
            return [p({"class": "muted"}, "Too late: the carrier has the parcel.")]
        return [
            p(
                {"class": "muted"},
                "Its label is cancelled with the carrier first. Then the buyer gets"
                " back all that is left of the order, for good.",
            ),
            _cancel_step(shipment, "ask", "Cancel the order"),
        ]
    said = f"{_asker(asked.asked_by.kind)}, {nato_minute(asked.asked_at)}"
    shown: list[Child] = [
        p({}, strong({}, _cancellation(asked.state).capitalize()), "."),
        p({"class": "muted"}, f"Asked by {said}."),
    ]
    if asked.state != CancellationState.BY_HAND:
        return shown
    if shipment.booking_state == BookingState.CANCELLING:
        shown.append(
            p({}, f"Ask {shipment.carrier} to cancel {shipment.tracking_number}.")
        )
        shown.append(_cancel_step(shipment, "cancelled", "The carrier cancelled it"))
        shown.append(
            _cancel_step(shipment, "carrier_has_it", "The carrier has the parcel")
        )
        return shown
    shown.append(
        p(
            {},
            f"Ask {shipment.carrier} for any label with reference {shipment.id}, and"
            " have each cancelled.",
        )
    )
    shown.append(_cancel_step(shipment, "cancelled", "No label is left"))
    return shown


def _of_order_or_return(history: ShipmentHistory) -> Html:
    """Only the parcel to the buyer is cancelled, with its order."""
    shipment = history.shipment
    match shipment.journey:
        case ToBuyer():
            return section(
                {"id": "cancelling"},
                h2({}, "Cancelling the order"),
                _cancel_section(shipment, history.cancellation),
            )
        case OfReturn(return_id=return_id):
            name = return_public_id(return_id)
            return section(
                {},
                h2({}, "A buyer's return"),
                p(
                    {},
                    "This parcel goes from the buyer to the merchant's return address,"
                    " for ",
                    a({"href": f"/staff/returns/{name}"}, name),
                    ".",
                ),
            )


def _status(status: TrackingStatus) -> str:
    return status.value.replace("_", " ")


def _whose(reason: UndeliveredReason) -> str:
    match reason:
        case RefundReason.LOST:
            return "The carrier's fault: we bear it"
        case RefundReason.UNDELIVERABLE:
            return "Not the carrier's fault: the merchant bears it"


def _undelivered_section(history: ShipmentHistory) -> Html | None:
    """Only where a parcel never reached its buyer, or did after their refund."""
    shipment = history.shipment
    refunds = history.refunds
    shown: list[Child] = []
    ended = undelivered(shipment)
    if ended is None:
        if not (
            refunds.confirmed and shipment.tracking_status == TrackingStatus.DELIVERED
        ):
            return None
        shown.append(
            p(
                {},
                strong({}, "Delivered after its buyer was refunded for it."),
                " Nothing is taken back from the buyer.",
            )
        )
    elif refunds.left.amount_minor == 0:
        shown.append(p({}, "All the buyer paid is given back."))
    else:
        options: list[Child] = []
        for reason in reasons_for(ended):
            options.append(option({"value": reason.value}, _whose(reason)))
        shown.append(
            p(
                {},
                f"The parcel is {_status(ended)}, and the buyer is still owed ",
                strong({}, money_text(refunds.left)),
                ".",
            )
        )
        if ended == TrackingStatus.LOST:
            shown.append(
                p(
                    {"class": "muted"},
                    "A lost parcel may still turn up. Once refunded, nothing is taken"
                    " back from the buyer if it does.",
                )
            )
        shown.append(
            form(
                {
                    "class": "order",
                    "method": "post",
                    "action": f"{_address(shipment.id)}/refund",
                },
                input_({"type": "hidden", "name": "seen", "value": ended.value}),
                label(
                    {"class": "field"},
                    span({"class": "label"}, "Whose cost"),
                    select({"name": "reason"}, options),
                ),
                p({}, button({"type": "submit"}, "Refund the buyer")),
            )
        )
    return section({"id": "undelivered"}, h2({}, "A parcel that never arrived"), shown)


def _undeliverable(outcome: UndeliverableOutcome) -> str:
    match outcome:
        case UndeliverableOutcome.RETURNED:
            return "the carrier brings it back"
        case UndeliverableOutcome.DESTROYED:
            return "the carrier destroys it"
        case UndeliverableOutcome.UNKNOWN:
            return "unknown, ask the carrier"


def _state_form(shipment: Shipment, now: datetime) -> Child:
    if label_of(shipment) is None:
        return p({"class": "muted"}, "It has no label.")
    options: list[Child] = []
    for kind in STATABLE:
        options.append(option({"value": kind.value}, _kind(kind)))
    return form(
        {
            "class": "order",
            "method": "get",
            "action": f"{_address(shipment.id)}/correct",
        },
        input_({"type": "hidden", "name": "action", "value": "state"}),
        div(
            {"class": "fields"},
            label(
                {"class": "field"},
                span({"class": "label"}, "What happened"),
                select({"name": "kind"}, options),
            ),
            label(
                {"class": "field wide"},
                span({"class": "label"}, "When, in UTC"),
                input_(
                    {
                        "type": "datetime-local",
                        "name": "occurred_at",
                        "required": True,
                        "max": utc_minute_text(now),
                    }
                ),
            ),
        ),
        p({}, button({"type": "submit"}, "See what it changes")),
    )


def _window(ends_at: datetime | None) -> str:
    return "none" if ends_at is None else f"closes {nato_minute(ends_at)}"


def _polling(state: PollingState) -> str:
    match state:
        case PollingState.NOT_POLLED:
            return "not polled"
        case PollingState.POLLING:
            return "polled"
        case PollingState.OVER:
            return "polled no more: nothing left to hear"
        case PollingState.STOPPED:
            return "polled no more: no news for long"


def render_shipment(history: ShipmentHistory, note: str | None, now: datetime) -> Html:
    shipment = history.shipment
    name = str(shipment_public_id(shipment.id))
    return staff_page(
        name,
        PAGE,
        (),
        p({}, a({"href": PAGE}, "All shipments")),
        h1({}, f"Shipment {name}"),
        p({"role": "status"}, strong({}, note)) if note else None,
        ul(
            {},
            li({}, f"Order {order_public_id(shipment.order_id)}"),
            li(
                {},
                f"{shipment.carrier} {shipment.service},"
                f" tracking number {shipment.tracking_number or 'none yet'}",
            ),
            li({}, f"Booking: {shipment.booking_state.value}"),
            li({}, "Status: ", strong({}, shipment.tracking_status.value)),
            li({}, f"If undeliverable: {_undeliverable(history.if_undeliverable)}"),
            li({}, f"Return window: {_window(shipment.return_window_ends_at)}"),
            li({}, f"Polling: {_polling(shipment.polling_state)}"),
        ),
        _undelivered_section(history),
        _of_order_or_return(history),
        section(
            {},
            h2({}, "What the carrier said"),
            p(
                {"class": "muted"},
                "The status follows from the events that count. A date after its"
                " receipt counts from the receipt.",
            ),
            _events(history),
        ),
        section(
            {},
            h2({}, "State what happened"),
            p(
                {"class": "muted"},
                "For what the carrier told you and did not send. To undo an event,"
                " disregard it in the list. You see what changes before it does.",
            ),
            _state_form(shipment, now),
        ),
        section({}, h2({}, "Corrections"), _corrections(history)),
        section({}, h2({}, "Milestones, in the order reached"), _milestones(history)),
        section({}, h2({}, "What the events were read from"), _bodies(history)),
    )


def _changes(outcome: Outcome) -> list[Child]:
    changes: list[Child] = []
    if outcome.status == outcome.status_before:
        changes.append(li({}, f"The status stays {outcome.status.value}."))
    else:
        changes.append(
            li(
                {},
                f"The status goes from {outcome.status_before.value} to ",
                strong({}, outcome.status.value),
                ".",
            )
        )
    if outcome.window_ends_at != outcome.window_ends_at_before:
        changes.append(
            li(
                {},
                f"The return window: {_window(outcome.window_ends_at)}"
                f" (now: {_window(outcome.window_ends_at_before)}).",
            )
        )
    for milestone in outcome.milestones:
        changes.append(
            li(
                {},
                f"The buyer and the merchant see: {milestone.value.replace('_', ' ')}.",
            )
        )
    if outcome.polls_now:
        changes.append(li({}, "The carrier is asked again at once."))
    return changes


def render_preview(
    shipment: Shipment, sent: CorrectionForm, change: Change, outcome: Outcome
) -> Html:
    address = _address(shipment.id)
    hidden: list[Child] = []
    for name, value in (
        ("action", sent.action.value),
        ("kind", sent.kind),
        ("occurred_at", sent.occurred_at),
        ("carrier_event_id", str(sent.carrier_event_id)),
        ("stated_number", sent.stated_number),
        ("shown", shown_as(outcome)),
    ):
        hidden.append(input_({"type": "hidden", "name": name, "value": value}))
    return staff_page(
        "Correct a shipment",
        PAGE,
        (),
        p({}, a({"href": address}, "Back to the shipment")),
        h1({}, f"Correct {shipment_public_id(shipment.id)}"),
        p({}, strong({}, _what(change))),
        section({}, h2({}, "What it changes"), ul({}, _changes(outcome))),
        form(
            {"class": "order", "method": "post", "action": f"{address}/correct"},
            hidden,
            label(
                {"class": "field"},
                span({"class": "label"}, "Why (kept with the correction)"),
                input_({"type": "text", "name": "reason", "required": True}),
            ),
            p({}, button({"type": "submit"}, "Correct it")),
        ),
    )

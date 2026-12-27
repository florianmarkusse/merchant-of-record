"""The staff Returns pages (docs/design-refunds.md §9): every return, those that wait
for a person first, and one with where its parcel and its money are. A person judges a
claim the merchant let pass, or earlier for a merchant who asks; refunds a buyer whose
label cannot be booked, who then keeps the goods; and opens again a return that closed,
such as one sent too late.

    GET  /staff/returns               the list
    GET  /staff/returns/{return_id}   one return
    POST /staff/returns/{return_id}   what a person decided

Mounted outside prod only until staff sign-in exists, as the other staff pages; until
then the actor is this page, not a person.
"""

import random
from datetime import datetime
from typing import Annotated, Literal
from urllib.parse import urlencode

import msgspec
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
    input_,
    label,
    p,
    section,
    span,
    strong,
    table,
    tbody,
    td,
    th,
    thead,
    tr,
)
from msgspec import Meta
from postgresql_kit.connection import Connect, transaction
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response

from mor.audit import Actor, ActorKind
from mor.checkout.records import SoldLine
from mor.checkout.sessions import session_by_id
from mor.db.connect import Connection, connect
from mor.ids import ActorId, ReturnRequestId
from mor.public_ids import (
    order_public_id,
    parse_return_id,
    refund_public_id,
    return_public_id,
    shipment_public_id,
)
from mor.refunds.requests import RefundMade
from mor.returns.records import ReturnState
from mor.returns.requests import (
    ClaimDecided,
    ClaimNotDecided,
    NotRefundedWithout,
    NotReopened,
    ReturnReopened,
    approve_claim,
    refund_without_return,
    reject_claim,
    reopen_return,
)
from mor.returns.review import ReturnSeen, one_return, recent_returns
from mor.shipments.records import TrackingStatus
from mor.web.forms import read_form, same_origin
from mor.web.staff_layout import money_text, staff_page


PAGE = "/staff/returns"
PERSON = Actor(ActorKind.STAFF, ActorId("staff-returns-page"))
SHOWN = 100


class DecisionForm(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """`because`: of a rejection, what the buyer reads; no NUL, which PostgreSQL stores
    in no text."""

    step: Literal["approve", "reject", "refund", "reopen"]
    because: Annotated[str, Meta(pattern=r"^[^\x00]*$", max_length=2000)] = ""


def _address(return_id: ReturnRequestId) -> str:
    return f"{PAGE}/{return_public_id(return_id)}"


def _where(seen: ReturnSeen) -> str:
    """Where the goods are."""
    if not seen.goes_back:
        return "the buyer keeps them"
    if seen.parcel is None:
        return "with the buyer, no label"
    if seen.parcel.tracking == TrackingStatus.NONE:
        booking = seen.parcel.booking.value.replace("_", " ")
        return f"with the buyer, booking: {booking}"
    return seen.parcel.tracking.value.replace("_", " ")


def _never_came(seen: ReturnSeen) -> bool:
    if seen.parcel is None:
        return False
    match seen.parcel.tracking:
        case TrackingStatus.LOST | TrackingStatus.RETURNED | TrackingStatus.DESTROYED:
            return True
        case (
            TrackingStatus.NONE
            | TrackingStatus.PICKED_UP
            | TrackingStatus.IN_TRANSIT
            | TrackingStatus.HELD_AT_CUSTOMS
            | TrackingStatus.DELIVERED
            | TrackingStatus.RETURNING
        ):
            return False


def _why(seen: ReturnSeen) -> str:
    parts: list[str] = []
    if seen.answer_overdue:
        parts.append("the merchant did not answer in time: judge the claim")
    if seen.no_label:
        parts.append("no label could be booked: book it again, or refund the buyer")
    if seen.sent_after_close:
        parts.append("sent after it closed, and the buyer is still owed its goods")
    if _never_came(seen):
        parts.append("the parcel never came back: claim it from the carrier")
    return ". ".join(parts)


# --- the list ------------------------------------------------------------------------


def render_list(returns: list[ReturnSeen]) -> Html:
    rows: list[Child] = []
    for seen in returns:
        refund = "" if seen.refund_id is None else str(refund_public_id(seen.refund_id))
        rows.append(
            tr(
                {},
                td({}, a({"href": _address(seen.id)}, return_public_id(seen.id))),
                td({}, order_public_id(seen.order_id)),
                td({}, seen.merchant_name),
                td({}, seen.reason.value.replace("_", " ")),
                td({}, seen.state.value),
                td({}, _why(seen)),
                td({}, _where(seen)),
                td({}, refund),
                td({}, nato_minute(seen.requested_at)),
            )
        )
    listing: Child = p({"class": "muted"}, "No returns yet.")
    if rows:
        listing = div(
            {"class": "scroll"},
            table(
                {"class": "grid"},
                thead(
                    {},
                    tr(
                        {},
                        th({}, "Return"),
                        th({}, "Order"),
                        th({}, "Merchant"),
                        th({}, "Reason"),
                        th({}, "State"),
                        th({}, "Why"),
                        th({}, "The goods"),
                        th({}, "Refund"),
                        th({}, "Asked"),
                    ),
                ),
                tbody({}, rows),
            ),
        )
    return staff_page(
        "Returns",
        PAGE,
        ("table_filter.js",),
        h1({}, "Returns"),
        p(
            {"class": "muted"},
            "What buyers send back or claim. Those that wait for a person come first,"
            " the oldest first, then those whose parcel never came back, then the"
            f" newest {SHOWN}. A person decides on a return's own page.",
        ),
        listing,
    )


# --- one return ----------------------------------------------------------------------


def _fact(name: str, value: Child) -> Html:
    return tr({}, th({}, name), td({}, value))


def _facts(seen: ReturnSeen) -> Html:
    parcel: Child = "none"
    if seen.parcel is not None:
        shipment_id = shipment_public_id(seen.parcel.id)
        parcel = [
            a({"href": f"/staff/shipments/{shipment_id}"}, shipment_id),
            f", {seen.parcel.carrier},"
            f" tracking number {seen.parcel.tracking_number or 'none yet'}",
        ]
    refund: Child = "none"
    if seen.refund_id is not None:
        refund_id = refund_public_id(seen.refund_id)
        refund = a({"href": f"/staff/refunds/{refund_id}"}, refund_id)
    elif not seen.owed:
        refund = "none of its own: its units were refunded otherwise"
    rows: list[Child] = [
        _fact("State", seen.state.value),
        _fact("Order", f"{order_public_id(seen.order_id)}, return {seen.number}"),
        _fact("Merchant", seen.merchant_name),
        _fact("Reason", seen.reason.value.replace("_", " ")),
        _fact("The buyer's words", seen.explanation or "none"),
        _fact("Asked", f"{nato_minute(seen.requested_at)} by {seen.asked_by.value}"),
        _fact("The goods", _where(seen)),
        _fact("Parcel", parcel),
        _fact("Refund", refund),
    ]
    if seen.answer_due_at is not None:
        rows.append(
            _fact("The merchant's time to answer", nato_minute(seen.answer_due_at))
        )
    if seen.decided_at is not None:
        rows.append(
            _fact("Decided", f"{nato_minute(seen.decided_at)} by {seen.decided_by}")
        )
    if seen.rejected_because is not None:
        rows.append(_fact("Rejected because", seen.rejected_because))
    if seen.closes_at is not None:
        rows.append(_fact("Last moment to send it", nato_minute(seen.closes_at)))
    return div({"class": "scroll"}, table({"class": "grid"}, tbody({}, rows)))


def _units(seen: ReturnSeen, sold: tuple[SoldLine, ...]) -> Html:
    rows: list[Child] = []
    for units in seen.units:
        rows.append(
            tr(
                {},
                td({}, sold[units.line].name),
                td({"class": "num"}, str(units.quantity)),
            )
        )
    return div(
        {"class": "scroll"},
        table(
            {"class": "grid"},
            thead({}, tr({}, th({}, "What"), th({}, "Units"))),
            tbody({}, rows),
        ),
    )


def _step(seen: ReturnSeen, step: str, text: str, *fields: Child) -> Html:
    return form(
        {"class": "order", "method": "post", "action": _address(seen.id)},
        input_({"type": "hidden", "name": "step", "value": step}),
        fields,
        p({}, button({"type": "submit"}, text)),
    )


def _judging(seen: ReturnSeen) -> list[Child]:
    assert seen.answer_due_at is not None, seen.id  # only a claim is `requested`
    who = "The merchant did not answer in time: it is ours to decide."
    if not seen.answer_overdue:
        who = (
            f"The merchant can answer until {nato_minute(seen.answer_due_at)}. Decide"
            " before that only if it asks you to."
        )
    approve: Child = p({}, "Its units were refunded already: it can only be rejected.")
    if seen.owed:
        approve = _step(seen, "approve", "Approve the claim")
    return [
        p({}, who),
        approve,
        _step(
            seen,
            "reject",
            "Reject the claim",
            label(
                {"class": "field"},
                span({"class": "label"}, "Why (the buyer reads it)"),
                input_(
                    {
                        "type": "text",
                        "name": "because",
                        "required": True,
                        "maxlength": "2000",
                    }
                ),
            ),
        ),
    ]


def _without_label(seen: ReturnSeen) -> list[Child]:
    assert seen.parcel is not None, seen.id  # its booking failed
    shown: list[Child] = [
        p(
            {},
            "No label could be booked. Its shipment says why, and is booked again from"
            " here once that is solved.",
        ),
        form(
            {
                "method": "post",
                "action": f"/staff/shipments/{shipment_public_id(seen.parcel.id)}/book",
            },
            button({"type": "submit"}, "Book again"),
        ),
    ]
    if seen.owed:
        shown.append(
            p(
                {},
                "Or refund the buyer, who then keeps the goods. No label is booked"
                " after that.",
            )
        )
        shown.append(_step(seen, "refund", "Refund without a return"))
    return shown


def _closed(seen: ReturnSeen) -> list[Child]:
    if not seen.owed:
        return [p({}, "Its units were refunded since, so it is not opened again.")]
    what = "The buyer gets 30 more days to send it with the same label."
    if seen.sent_after_close:
        what = (
            "The buyer sent it after it closed. Opened again, it is refunded as any"
            " other return."
        )
    return [p({}, what), _step(seen, "reopen", "Open it again")]


def _to_decide(seen: ReturnSeen) -> Html | None:
    shown: list[Child]
    match seen.state:
        case ReturnState.REQUESTED:
            shown = _judging(seen)
        case ReturnState.APPROVED:
            if not seen.no_label:
                return None
            shown = _without_label(seen)
        case ReturnState.CLOSED:
            shown = _closed(seen)
        case ReturnState.REJECTED:
            return None
    return section({}, h2({}, "To decide"), shown)


def render_return(
    seen: ReturnSeen, sold: tuple[SoldLine, ...], note: str | None
) -> Html:
    name = str(return_public_id(seen.id))
    why = _why(seen)
    return staff_page(
        name,
        PAGE,
        (),
        p({}, a({"href": PAGE}, "All returns")),
        h1({}, f"Return {name}"),
        p({"role": "status"}, strong({}, note)) if note else None,
        p({}, strong({}, f"{why[0].upper()}{why[1:]}.")) if why else None,
        _facts(seen),
        _to_decide(seen),
        section({}, h2({}, "What it is about"), _units(seen, sold)),
    )


# --- handlers ------------------------------------------------------------------------


async def page(database_url: str, open_connection: Connect, now: datetime) -> Response:
    async with await connect(database_url, open_connection=open_connection) as conn:
        returns = await recent_returns(conn, now, SHOWN)
    return HTMLResponse(render_list(returns).markup)


async def return_page(
    request: Request, database_url: str, open_connection: Connect, now: datetime
) -> Response:
    return_id = parse_return_id(request.path_params["return_id"])
    if return_id is None:
        return Response("no such return", status_code=404)
    async with await connect(database_url, open_connection=open_connection) as conn:
        seen = await one_return(conn, return_id, now)
        if seen is None:
            return Response("no such return", status_code=404)
        session = await session_by_id(conn, seen.session_id)
    assert session is not None, return_id  # the order's foreign key
    note = request.query_params.get("note")
    return HTMLResponse(render_return(seen, session.lines, note).markup)


def _judged_note(judged: ClaimDecided | ClaimNotDecided, done: str) -> str:
    match judged:
        case ClaimDecided():
            return done
        case ClaimNotDecided(reason=reason):
            match reason:
                case "decided_before":
                    return "not decided: it was decided before"
                case "refunded":
                    return "not approved: its units were refunded already"
                case "reason_missing":
                    return "not rejected: say why, as the buyer reads it"
                case "staff_decide":
                    raise AssertionError("only a merchant's time runs out")


def _refunded_note(refunded: RefundMade | NotRefundedWithout) -> str:
    match refunded:
        case RefundMade(amount=amount):
            return f"{money_text(amount)} goes back to the buyer, who keeps the goods"
        case NotRefundedWithout(reason=reason):
            match reason:
                case "not_approved":
                    return "not refunded: it is not an approved return to send back"
                case "refunded":
                    return "not refunded: its buyer was refunded already"
                case "has_label":
                    return "not refunded: it has a label, or may get one yet"
                case "disputed":
                    return "not refunded: a dispute of the payment is open"
                case "taken_by_dispute":
                    return "not refunded: the buyer got the money through their bank"


def _reopened_note(reopened: ReturnReopened | NotReopened) -> str:
    match reopened:
        case ReturnReopened(closes_at=closes_at):
            return f"open again until {nato_minute(closes_at)}"
        case NotReopened(reason=reason):
            match reason:
                case "not_closed":
                    return "not opened again: it is not closed"
                case "units_gone":
                    return (
                        "not opened again: some of its units were refunded since, or"
                        " are in another return"
                    )


async def _decide(
    conn: Connection,
    return_id: ReturnRequestId,
    sent: DecisionForm,
    now: datetime,
    rng: random.Random,
) -> str:
    match sent.step:
        case "approve":
            judged = await approve_claim(conn, return_id, PERSON, now, rng)
            return _judged_note(judged, "the claim is approved")
        case "reject":
            judged = await reject_claim(conn, return_id, sent.because, PERSON, now, rng)
            return _judged_note(judged, "the claim is rejected")
        case "refund":
            return _refunded_note(
                await refund_without_return(conn, return_id, PERSON, now, rng)
            )
        case "reopen":
            return _reopened_note(
                await reopen_return(conn, return_id, PERSON, now, rng)
            )


async def decide(
    request: Request,
    database_url: str,
    open_connection: Connect,
    now: datetime,
    rng: random.Random,
) -> Response:
    if not same_origin(request):
        return Response("cross-site POST refused", status_code=403)
    return_id = parse_return_id(request.path_params["return_id"])
    if return_id is None:
        return Response("no such return", status_code=404)
    sent = await read_form(request, DecisionForm)
    if sent is None:
        return Response("bad form", status_code=400)
    async with (
        await connect(database_url, open_connection=open_connection) as conn,
        transaction(conn),
    ):
        if await one_return(conn, return_id, now) is None:
            return Response("no such return", status_code=404)
        note = await _decide(conn, return_id, sent, now, rng)
    return RedirectResponse(
        f"{_address(return_id)}?{urlencode({'note': note})}", status_code=303
    )

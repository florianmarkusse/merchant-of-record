"""The staff Refunds pages (docs/design-refunds.md §9): every refund, those that
failed or wait first, and one with its whole history: what it gives back, its tries
at the PSP, what the PSP said and what it settled. A refund that failed, or whose
answer was lost, is tried again from its own page, where a person sees what became
of the tries before.

    GET  /staff/refunds                     the list
    GET  /staff/refunds/{refund_id}         one refund
    POST /staff/refunds/{refund_id}/again   try again

No refund starts here: a merchant asks for one through the API. Mounted outside prod
only until staff sign-in exists, as the other staff pages; until then the actor is
this page, not a person.
"""

import random
from datetime import datetime
from typing import Annotated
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
    p,
    section,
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
from mor.db.connect import connect
from mor.ids import ActorId, RefundId
from mor.money.amount import Money
from mor.public_ids import order_public_id, parse_refund_id, refund_public_id
from mor.refunds.records import RefundBearer, RefundReason, RefundState
from mor.refunds.requests import (
    DisputeOpen,
    NotStuck,
    TriedAgain,
    TriedSince,
    try_again,
)
from mor.refunds.review import (
    RefundFacts,
    RefundHistory,
    RefundSummary,
    recent_refunds,
    refund_history,
)
from mor.settlement.review import RefundLineRow, settled_of_refund
from mor.web.forms import read_form, same_origin
from mor.web.staff_layout import money_text, staff_page


PAGE = "/staff/refunds"
PERSON = Actor(ActorKind.STAFF, ActorId("staff-refunds-page"))
SHOWN = 100


class AgainForm(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    seen: Annotated[str, Meta(pattern="^[0-9]{1,9}$")]  # the newest try shown


def _address(refund_id: RefundId) -> str:
    return f"{PAGE}/{refund_public_id(refund_id)}"


def _words(value: RefundReason | RefundState) -> str:
    return value.value.replace("_", " ")


def _bearer(bearer: RefundBearer | None) -> str:
    match bearer:
        case RefundBearer.MERCHANT:
            return "the merchant"
        case RefundBearer.OURS:
            return "we"
        case None:
            return "nobody"  # the money of a second capture was never ours


def _grid(headings: tuple[str, ...], rows: list[Child]) -> Html:
    heads: list[Child] = []
    for heading in headings:
        heads.append(th({}, heading))
    return div(
        {"class": "scroll"},
        table({"class": "grid"}, thead({}, tr({}, heads)), tbody({}, rows)),
    )


# --- the list ------------------------------------------------------------------------


def render_list(refunds: list[RefundSummary]) -> Html:
    rows: list[Child] = []
    for refund in refunds:
        order = "none, a second capture"
        if refund.order_id is not None:
            order = order_public_id(refund.order_id)
        rows.append(
            tr(
                {},
                td({}, a({"href": _address(refund.id)}, refund_public_id(refund.id))),
                td({}, order),
                td({}, refund.merchant_name),
                td({}, _words(refund.reason)),
                td({}, _bearer(refund.bearer)),
                td(
                    {"class": "num"},
                    money_text(Money(refund.amount_minor, refund.currency)),
                ),
                td({}, _words(refund.state)),
                td({}, refund.detail or ""),
                td({"class": "num"}, str(refund.tries)),
                td({}, nato_minute(refund.requested_at)),
                td({}, nato_minute(refund.updated_at)),
            )
        )
    listing: Child = p({"class": "muted"}, "No refunds yet.")
    if rows:
        listing = _grid(
            (
                "Refund",
                "Order",
                "Merchant",
                "Reason",
                "Who bears it",
                "Amount",
                "State",
                "Why",
                "Tries",
                "Requested",
                "Changed",
            ),
            rows,
        )
    return staff_page(
        "Refunds",
        PAGE,
        ("table_filter.js",),
        h1({}, "Refunds"),
        p(
            {"class": "muted"},
            "What we owe buyers back. Those that failed or need a person come"
            " first, then those the PSP has not paid yet, the longest unchanged"
            f" first, then the newest: {SHOWN} in all. A refund's own page shows"
            " what happened to it, and tries it again.",
        ),
        listing,
    )


# --- one refund ----------------------------------------------------------------------


def _fact(name: str, value: str) -> Html:
    return tr({}, th({}, name), td({}, value))


def _facts(history: RefundHistory) -> Html:
    facts = history.facts
    order = "none: a second capture, refunded by itself"
    if facts.order_id is not None:
        order = order_public_id(facts.order_id)
    rows: list[Child] = [
        _fact("State", _words(facts.state)),
        _fact("Amount", money_text(Money(facts.amount_minor, facts.currency))),
        _fact("Reason", _words(facts.reason)),
        _fact("Who bears it", _bearer(facts.bearer)),
        _fact("Order", order),
        _fact("Merchant", facts.merchant_name),
        _fact("PSP account", facts.psp_account_name),
        _fact("PSP's payment", str(facts.provider_payment_id or "unknown")),
        _fact("Credit note", history.credit_note_number or "none"),
        _fact("Requested", f"{nato_minute(facts.requested_at)} by {facts.actor_id}"),
        _fact("Changed", nato_minute(facts.updated_at)),
    ]
    besides = _besides_goods(facts)
    if besides is not None:
        rows.append(_fact("The merchant bears besides the goods", besides))
    return div({"class": "scroll"}, table({"class": "grid"}, tbody({}, rows)))


def _besides_goods(facts: RefundFacts) -> str | None:
    if (
        facts.passed_on_minor is None
        or facts.merchant_amount_minor is None
        or facts.merchant_currency is None
    ):
        return None
    passed = money_text(Money(facts.passed_on_minor, facts.currency))
    if facts.merchant_currency == facts.currency:
        return passed
    theirs = Money(facts.merchant_amount_minor, facts.merchant_currency)
    return f"{passed}, as {money_text(theirs)}"


def _parts(history: RefundHistory) -> Html:
    if not history.parts:
        return p({"class": "muted"}, "The whole payment, which made no order.")
    currency = history.facts.currency
    rows: list[Child] = []
    for part in history.parts:
        what = "of no line"
        if part.line is not None:
            what = history.sold[part.line].name
        share = part.share
        cells: list[Child] = []
        for amount_minor in (
            share.goods,
            share.fees,
            share.conversion_fee,
            share.shipping,
            share.duty_paid_fee,
            share.border,
            share.tax,
        ):
            cells.append(
                td({"class": "num"}, money_text(Money(amount_minor, currency)))
            )
        units = "" if part.units is None else str(part.units)
        rows.append(tr({}, td({}, what), td({"class": "num"}, units), cells))
    return _grid(
        (
            "What",
            "Units",
            "Goods",
            "Our fees",
            "Conversion fee",
            "Shipping",
            "Duty-paid fee",
            "Paid at the border",
            "Tax we collected",
        ),
        rows,
    )


def _tries(history: RefundHistory) -> Html:
    rows: list[Child] = []
    for tried in history.tries:
        rows.append(
            tr(
                {},
                td({"class": "num"}, str(tried.number)),
                td({}, _words(tried.outcome)),
                td({}, tried.state.value.replace("_", " ")),
                td({}, tried.provider_refund_id or "unknown"),
                td({}, tried.detail or ""),
                td({}, nato_minute(tried.created_at)),
                td({}, tried.actor_id),
            )
        )
    return _grid(
        ("Try", "Outcome", "Request", "PSP's id", "Why", "Made", "By"),
        rows,
    )


def _events(history: RefundHistory) -> Html:
    if not history.events:
        return p({"class": "muted"}, "No event yet.")
    rows: list[Child] = []
    for event in history.events:
        rows.append(
            tr(
                {},
                td({}, event.vendor_event_id),
                td({}, event.provider_refund_id),
                td({}, event.kind.value),
                td(
                    {"class": "num"},
                    money_text(Money(event.amount_minor, event.currency)),
                ),
                td({}, event.failure or ""),
                td({}, nato_minute(event.occurred_at)),
                td({}, nato_minute(event.recorded_at)),
            )
        )
    return _grid(
        (
            "PSP's event id",
            "PSP's id",
            "What",
            "Amount",
            "Why",
            "PSP's date",
            "Received",
        ),
        rows,
    )


def _settled(history: RefundHistory, settled: list[RefundLineRow]) -> list[Child]:
    link = p(
        {},
        a(
            {"href": f"/staff/settlement/{history.facts.psp_account_id}"},
            f"Settlement of {history.facts.psp_account_name}",
        ),
    )
    if not settled:
        return [p({"class": "muted"}, "Not settled yet."), link]
    rows: list[Child] = []
    for line in settled:
        rows.append(
            tr(
                {},
                td({}, line.vendor_line_id),
                td({}, line.type.value.replace("_", " ")),
                td({}, line.provider_refund_id),
                td(
                    {"class": "num"},
                    money_text(Money(line.gross_minor, line.currency)),
                ),
                td({"class": "num"}, money_text(Money(line.fee_minor, line.currency))),
                td({}, nato_minute(line.settled_at)),
                td({}, line.state.value),
            )
        )
    return [
        _grid(
            ("PSP's line id", "What", "PSP's id", "Gross", "Fee", "Settled", "State"),
            rows,
        ),
        link,
    ]


def _again(history: RefundHistory) -> Html | None:
    match history.facts.state:
        case RefundState.REQUESTED | RefundState.PENDING | RefundState.SUCCEEDED:
            return None
        case RefundState.FAILED:
            advice = "The buyer is still owed this money. The next try is a new refund."
        case RefundState.NEEDS_PERSON:
            advice = (
                "Look this refund up at the PSP first, by our reference"
                f" {history.facts.id}: it may have paid already, and trying again"
                " would then pay the buyer twice."
            )
    return section(
        {},
        h2({}, "Try again"),
        p({}, advice),
        form(
            {"method": "post", "action": f"{_address(history.facts.id)}/again"},
            input_(
                {
                    "type": "hidden",
                    "name": "seen",
                    "value": str(history.tries[-1].number),
                }
            ),
            button({"type": "submit"}, "Try again"),
        ),
    )


def render_refund(
    history: RefundHistory, settled: list[RefundLineRow], note: str | None
) -> Html:
    name = str(refund_public_id(history.facts.id))
    return staff_page(
        name,
        PAGE,
        (),
        p({}, a({"href": PAGE}, "All refunds")),
        h1({}, f"Refund {name}"),
        p({"role": "status"}, strong({}, note)) if note else None,
        _facts(history),
        _again(history),
        section({}, h2({}, "What it gives back"), _parts(history)),
        section({}, h2({}, "Tries at the PSP"), _tries(history)),
        section({}, h2({}, "What the PSP said"), _events(history)),
        section({}, h2({}, "What the PSP settled"), _settled(history, settled)),
    )


# --- handlers ------------------------------------------------------------------------


async def page(database_url: str, open_connection: Connect) -> Response:
    async with await connect(database_url, open_connection=open_connection) as conn:
        refunds = await recent_refunds(conn, SHOWN)
    return HTMLResponse(render_list(refunds).markup)


async def refund_page(
    request: Request, database_url: str, open_connection: Connect
) -> Response:
    refund_id = parse_refund_id(request.path_params["refund_id"])
    if refund_id is None:
        return Response("no such refund", status_code=404)
    async with await connect(database_url, open_connection=open_connection) as conn:
        history = await refund_history(conn, refund_id)
        if history is None:
            return Response("no such refund", status_code=404)
        settled = await settled_of_refund(conn, refund_id)
    note = request.query_params.get("note")
    return HTMLResponse(render_refund(history, settled, note).markup)


async def again(
    request: Request,
    database_url: str,
    open_connection: Connect,
    now: datetime,
    rng: random.Random,
) -> Response:
    if not same_origin(request):
        return Response("cross-site POST refused", status_code=403)
    refund_id = parse_refund_id(request.path_params["refund_id"])
    if refund_id is None:
        return Response("no such refund", status_code=404)
    sent = await read_form(request, AgainForm)
    if sent is None:
        return Response("bad form", status_code=400)
    async with (
        await connect(database_url, open_connection=open_connection) as conn,
        transaction(conn),
    ):
        if await refund_history(conn, refund_id) is None:
            return Response("no such refund", status_code=404)
        tried = await try_again(conn, refund_id, int(sent.seen), PERSON, now, rng)
    match tried:
        case TriedAgain(number=number):
            note = f"try {number} is on its way"
        case NotStuck(state=state):
            note = f"not tried again: it is {_words(state)}"
        case TriedSince(number=number):
            note = (
                f"not tried again: try {number} was made since, see what became of it"
            )
        case DisputeOpen():
            note = "not tried again: a dispute of the payment is open"
    return RedirectResponse(
        f"{_address(refund_id)}?{urlencode({'note': note})}", status_code=303
    )

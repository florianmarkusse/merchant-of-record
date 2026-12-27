"""The staff Disputes pages (docs/design-disputes.md §4): every dispute, those that wait
for a person first, and one with what a person does about it. Evidence is written over a
draft of what we know; a dispute is accepted; and once one is lost, a person says who
bears it.

    GET  /staff/disputes                          the list, and what is left undone
    GET  /staff/disputes/{dispute_id}             one dispute
    POST /staff/disputes/{dispute_id}/evidence    send our evidence, for good
    POST /staff/disputes/{dispute_id}/accept      let the buyer keep the money, for good
    POST /staff/disputes/{dispute_id}/decide      who bears a lost one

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
    option,
    p,
    section,
    select,
    span,
    strong,
    table,
    tbody,
    td,
    textarea,
    th,
    thead,
    tr,
)
from msgspec import Meta
from postgresql_kit.connection import Connect, transaction
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response

from mor.audit import Actor, ActorKind
from mor.dates import parse_utc_minute, utc_minute_text
from mor.db.connect import connect
from mor.disputes.answers import (
    AnswerBlocker,
    AnswerDecided,
    AnswerNotDecided,
    DisputeAnswer,
    answer_blocker,
    decide_answer,
)
from mor.disputes.decisions import (
    DisputeDecided,
    DisputeNotDecided,
    DisputeVerdict,
    decide_dispute,
)
from mor.disputes.evidence import draft_evidence
from mor.disputes.records import DisputeAnswerOutcome, DisputeBearer, DisputeCause
from mor.disputes.review import (
    DisputeHistory,
    DisputeLineSeen,
    DisputeSeen,
    RefundLeftOut,
    dispute_history,
    one_dispute,
    recent_disputes,
    refunds_left_out,
    waiting_lines,
)
from mor.disputes.store import read_dispute
from mor.ids import ActorId, DisputeId, TrackingNumber
from mor.money.amount import Money
from mor.psp.port import DisputeEvidence, DisputeStatus
from mor.public_ids import (
    dispute_public_id,
    order_public_id,
    parse_dispute_id,
    return_public_id,
)
from mor.web.forms import read_form, same_origin
from mor.web.staff_layout import money_text, staff_page


PAGE = "/staff/disputes"
PERSON = Actor(ActorKind.STAFF, ActorId("staff-disputes-page"))
SHOWN = 100
EXPLANATION_MAX = 20_000

# No NUL, which PostgreSQL stores in no text.
type Line = Annotated[str, Meta(pattern=r"^[^\x00]*$", max_length=500)]
type Number = Annotated[str, Meta(pattern="^[0-9]{1,9}$")]


class EvidenceForm(
    msgspec.Struct, frozen=True, kw_only=True, forbid_unknown_fields=True
):
    number: Number  # the answer shown as the next
    explanation: Annotated[
        str, Meta(pattern=r"^[^\x00]*$", max_length=EXPLANATION_MAX)
    ] = ""
    invoice_number: Line = ""
    carrier_name: Line = ""
    tracking_number: Line = ""
    delivered_at: Line = ""
    delivery_address: Line = ""


class AcceptForm(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    number: Number
    sure: Literal["yes"]


class DecideForm(msgspec.Struct, frozen=True, kw_only=True, forbid_unknown_fields=True):
    number: Number  # the decision shown as the next
    bearer: DisputeBearer
    cause: DisputeCause
    note: Annotated[str, Meta(pattern=r"^[^\x00]*$", max_length=2000)] = ""


def _address(dispute_id: DisputeId) -> str:
    return f"{PAGE}/{dispute_public_id(dispute_id)}"


def _plain(value: str) -> str:
    return value.replace("_", " ")


def _bearer(bearer: DisputeBearer) -> str:
    match bearer:
        case DisputeBearer.MERCHANT:
            return "the merchant"
        case DisputeBearer.OURS:
            return "we"


def _grid(headings: tuple[str, ...], rows: list[Child]) -> Html:
    heads: list[Child] = []
    for heading in headings:
        heads.append(th({}, heading))
    return div(
        {"class": "scroll"},
        table({"class": "grid"}, thead({}, tr({}, heads)), tbody({}, rows)),
    )


def _amount(amount_minor: int, seen: DisputeSeen) -> str:
    return money_text(Money(amount_minor, seen.currency))


# --- why it waits -------------------------------------------------------------------


def _why(seen: DisputeSeen) -> str:
    parts: list[str] = []
    if seen.to_answer:
        parts.append(f"answer it before {nato_minute(seen.respond_by)}")
        match seen.answer_outcome:
            case DisputeAnswerOutcome.REFUSED:
                parts.append("the PSP refused our last answer")
            case DisputeAnswerOutcome.NEEDS_PERSON:
                parts.append("whether our last answer arrived is not known")
            case DisputeAnswerOutcome.ON_ITS_WAY | DisputeAnswerOutcome.TAKEN | None:
                pass
    if seen.to_decide:
        parts.append("lost, and ours until a person says who bears it")
    return "; ".join(parts)


# --- the list -----------------------------------------------------------------------


def _disputes(disputes: list[DisputeSeen]) -> Html:
    if not disputes:
        return p({"class": "muted"}, "No disputes yet.")
    rows: list[Child] = []
    for seen in disputes:
        order = "none, a second capture"
        if seen.order_id is not None:
            order = order_public_id(seen.order_id)
        bearer = ""
        if seen.decided_bearer is not None:
            bearer = _bearer(seen.decided_bearer)
        rows.append(
            tr(
                {},
                td({}, a({"href": _address(seen.id)}, dispute_public_id(seen.id))),
                td({}, order),
                td({}, seen.merchant_name),
                td({}, _plain(seen.reason.value)),
                td({"class": "num"}, _amount(seen.amount_minor, seen)),
                td({}, _plain(seen.state.value)),
                td({}, _why(seen)),
                td({}, nato_minute(seen.respond_by)),
                td({}, bearer),
                td({}, nato_minute(seen.recorded_at)),
            )
        )
    return _grid(
        (
            "Dispute",
            "Order",
            "Merchant",
            "The bank's reason",
            "Amount",
            "State",
            "Why",
            "Answer before",
            "Who bears it",
            "Heard of",
        ),
        rows,
    )


def _left_out(left_out: list[RefundLeftOut]) -> Html | None:
    if not left_out:
        return None
    rows: list[Child] = []
    for each in left_out:
        what = "the order was cancelled"
        if each.return_id is not None:
            name = return_public_id(each.return_id)
            what = a({"href": f"/staff/returns/{name}"}, f"return {name}")
        cells: list[Child] = []
        for amount_minor in (each.paid_minor, each.lost_minor, each.refunded_minor):
            cells.append(
                td({"class": "num"}, money_text(Money(amount_minor, each.currency)))
            )
        rows.append(
            tr(
                {},
                td({}, order_public_id(each.order_id)),
                td({}, each.merchant_name),
                td({}, what),
                cells,
            )
        )
    return section(
        {},
        h2({}, "Not refunded, as a dispute took the money"),
        p(
            {"class": "muted"},
            "What is owed for these no longer fits in what the lost dispute left of the"
            " payment, so nothing is refunded by itself, also not the part that is"
            " left. A later win of the dispute refunds them.",
        ),
        _grid(
            (
                "Order",
                "Merchant",
                "Owed for",
                "Paid",
                "Taken by disputes",
                "Refunded",
            ),
            rows,
        ),
    )


def _line_cells(line: DisputeLineSeen) -> list[Child]:
    return [
        td({}, line.id),
        td({}, _plain(line.type.value)),
        td({"class": "num"}, money_text(Money(line.gross_minor, line.currency))),
        td({"class": "num"}, money_text(Money(line.fee_minor, line.currency))),
        td({}, nato_minute(line.settled_at)),
    ]


def _waiting(lines: list[DisputeLineSeen]) -> Html | None:
    if not lines:
        return None
    rows: list[Child] = []
    for line in lines:
        rows.append(
            tr(
                {},
                td(
                    {},
                    a(
                        {"href": f"/staff/settlement/{line.account_id}"},
                        line.account_name,
                    ),
                ),
                td({}, line.provider_dispute_id),
                _line_cells(line),
            )
        )
    return section(
        {},
        h2({}, "Settled, but never told"),
        p(
            {"class": "muted"},
            "The PSP settled this money and did not tell us that it moved, so the line"
            " waits and its fee is not booked. We asked for its news once: one that"
            " stays here is looked up at the PSP.",
        ),
        _grid(
            ("PSP account", "PSP's dispute", "Line", "What", "Gross", "Fee", "Settled"),
            rows,
        ),
    )


def render_list(
    disputes: list[DisputeSeen],
    left_out: list[RefundLeftOut],
    waiting: list[DisputeLineSeen],
) -> Html:
    return staff_page(
        "Disputes",
        PAGE,
        ("table_filter.js",),
        h1({}, "Disputes"),
        p(
            {"class": "muted"},
            "Payments a buyer's bank asks about or takes back. Those to answer come"
            " first, the nearest deadline first, then lost ones nobody decided on, then"
            f" the newest {SHOWN}. A person answers and decides on a dispute's own"
            " page.",
        ),
        _disputes(disputes),
        _left_out(left_out),
        _waiting(waiting),
    )


# --- one dispute --------------------------------------------------------------------


def _fact(name: str, value: Child) -> Html:
    return tr({}, th({}, name), td({}, value))


def _facts(seen: DisputeSeen) -> Html:
    order = "none: a second capture"
    if seen.order_id is not None:
        order = order_public_id(seen.order_id)
    lost = "nothing"
    if seen.borne_minor > 0:
        lost = _amount(seen.borne_minor, seen)
        if seen.decided_bearer is None:
            lost += ", ours until a person decides"
        else:
            lost += f", {_bearer(seen.decided_bearer)} bear"
            lost += "s it" if seen.decided_bearer == DisputeBearer.MERCHANT else " it"
    rows: list[Child] = [
        _fact("State", _plain(seen.state.value)),
        _fact("Amount", _amount(seen.amount_minor, seen)),
        _fact(
            "The bank's reason",
            f"{_plain(seen.reason.value)} (the PSP says {seen.vendor_reason})",
        ),
        _fact("Answer before", nato_minute(seen.respond_by)),
        _fact("Lost", lost),
        _fact("Order", order),
        _fact("Merchant", seen.merchant_name),
        _fact("PSP account", seen.psp_account_name),
        _fact("PSP's dispute", str(seen.provider_dispute_id)),
        _fact("PSP's payment", str(seen.provider_payment_id or "unknown")),
        _fact("Heard of", nato_minute(seen.recorded_at)),
    ]
    return div({"class": "scroll"}, table({"class": "grid"}, tbody({}, rows)))


def _hidden_number(number: int) -> Html:
    return input_({"type": "hidden", "name": "number", "value": str(number)})


def _text_field(name: str, words: str, value: str | None) -> Html:
    return label(
        {"class": "field"},
        span({"class": "label"}, words),
        input_(
            {"type": "text", "name": name, "value": value or "", "maxlength": "500"}
        ),
    )


def _evidence_form(seen: DisputeSeen, number: int, draft: DisputeEvidence) -> Html:
    delivered = ""
    if draft.delivered_at is not None:
        delivered = utc_minute_text(draft.delivered_at)
    return form(
        {
            "class": "order",
            "method": "post",
            "action": f"{_address(seen.id)}/evidence",
        },
        _hidden_number(number),
        div(
            {"class": "fields"},
            label(
                {"class": "field full"},
                span({"class": "label"}, "Explanation (the buyer's bank reads it)"),
                textarea(
                    {
                        "name": "explanation",
                        "rows": "10",
                        "maxlength": str(EXPLANATION_MAX),
                        "required": True,
                    },
                    draft.explanation,
                ),
            ),
            _text_field("invoice_number", "Invoice", draft.invoice_number),
            _text_field("carrier_name", "Carrier", draft.carrier_name),
            _text_field(
                "tracking_number", "Tracking number", str(draft.tracking_number or "")
            ),
            label(
                {"class": "field"},
                span({"class": "label"}, "Delivered, in UTC"),
                input_(
                    {
                        "type": "datetime-local",
                        "name": "delivered_at",
                        "value": delivered,
                    }
                ),
            ),
            label(
                {"class": "field full"},
                span({"class": "label"}, "Delivery address"),
                input_(
                    {
                        "type": "text",
                        "name": "delivery_address",
                        "value": draft.delivery_address or "",
                        "maxlength": "500",
                    }
                ),
            ),
        ),
        p({}, button({"type": "submit"}, "Send this evidence, for good")),
    )


def _accept_form(seen: DisputeSeen, number: int) -> Html:
    return form(
        {"class": "order", "method": "post", "action": f"{_address(seen.id)}/accept"},
        _hidden_number(number),
        p(
            {},
            label(
                {},
                input_(
                    {
                        "type": "checkbox",
                        "name": "sure",
                        "value": "yes",
                        "required": True,
                    }
                ),
                " The buyer keeps the money, and this cannot be undone",
            ),
        ),
        p({}, button({"type": "submit"}, "Accept the dispute")),
    )


def _blocked(blocker: AnswerBlocker) -> str:
    match blocker:
        case "on_its_way":
            return "our answer is on its way to the PSP"
        case "over":
            return "it is over, for now"
        case "answered":
            return "it was answered, and the buyer's bank decides"
        case "nothing_to_accept":
            return "the bank only asks: there is nothing to accept"
        case "past_deadline":
            return "the time to answer is over"


def _to_answer(
    history: DisputeHistory, draft: DisputeEvidence, now: datetime
) -> Html | None:
    seen = history.seen
    blocker = answer_blocker(
        "evidence", seen.state, seen.respond_by, history.answers, now
    )
    if blocker == "over":
        return None
    heading = h2({}, "Our answer")
    if blocker is not None:
        words = _blocked(blocker)
        return section({}, heading, p({}, f"{words[0].upper()}{words[1:]}."))
    number = len(history.answers) + 1
    shown: list[Child] = []
    if seen.answer_outcome == DisputeAnswerOutcome.NEEDS_PERSON:
        shown.append(
            p(
                {"role": "status"},
                strong(
                    {},
                    "Look this dispute up at the PSP first: our last answer may have"
                    " arrived. If it did, the PSP refuses another.",
                ),
            )
        )
    shown.append(
        p(
            {},
            "Evidence is sent once and cannot be changed after. What we know is filled"
            " in: read it, and say why the payment is right.",
        )
    )
    shown.append(_evidence_form(seen, number, draft))
    if (
        answer_blocker("acceptance", seen.state, seen.respond_by, history.answers, now)
        is None
    ):
        shown.append(p({}, "Or let the buyer keep the money, without an answer."))
        shown.append(_accept_form(seen, number))
    return section({}, heading, shown)


def _to_decide(history: DisputeHistory) -> Html | None:
    seen = history.seen
    if seen.borne_minor == 0:
        return None
    bearers: list[Child] = []
    for bearer in DisputeBearer:
        bearers.append(
            option(
                {"value": bearer.value, "selected": bearer == seen.decided_bearer},
                _bearer(bearer),
            )
        )
    causes: list[Child] = []
    for cause in DisputeCause:
        causes.append(
            option(
                {"value": cause.value, "selected": cause == seen.decided_cause},
                _plain(cause.value),
            )
        )
    again = seen.decided_bearer is not None
    return section(
        {},
        h2({}, "Who bears it"),
        p(
            {},
            "Goods not received or not as described are the merchant's to bear, with"
            " the PSP's fee, unless the carrier lost the parcel. Fraud and unrecognised"
            " charges are ours. A new decision takes the one before back.",
        ),
        form(
            {
                "class": "order",
                "method": "post",
                "action": f"{_address(seen.id)}/decide",
            },
            _hidden_number(len(history.decisions) + 1),
            div(
                {"class": "fields"},
                label(
                    {"class": "field"},
                    span({"class": "label"}, "Who bears it"),
                    select({"name": "bearer", "required": True}, bearers),
                ),
                label(
                    {"class": "field"},
                    span({"class": "label"}, "Why it was lost"),
                    select({"name": "cause", "required": True}, causes),
                ),
                label(
                    {"class": "field wide"},
                    span({"class": "label"}, "Note (needed where the cause is other)"),
                    input_({"type": "text", "name": "note", "maxlength": "2000"}),
                ),
            ),
            p(
                {},
                button({"type": "submit"}, "Decide again" if again else "Decide"),
            ),
        ),
    )


def _statements(history: DisputeHistory) -> Html:
    if not history.statements:
        return p({"class": "muted"}, "Nothing yet.")
    rows: list[Child] = []
    for said in history.statements:
        rows.append(
            tr(
                {},
                td({}, nato_minute(said.sent_at)),
                td({"class": "written"}, said.text),
            )
        )
    return _grid(("Sent", "What it says"), rows)


def _sent(answer: DisputeAnswer) -> list[Child]:
    evidence = answer.evidence
    if evidence is None:
        return ["We accept the dispute."]
    shown: list[Child] = [p({"class": "written"}, evidence.explanation)]
    for name, value in (
        ("Invoice", evidence.invoice_number),
        ("Carrier", evidence.carrier_name),
        ("Tracking number", str(evidence.tracking_number or "")),
        (
            "Delivered",
            None
            if evidence.delivered_at is None
            else nato_minute(evidence.delivered_at),
        ),
        ("Delivery address", evidence.delivery_address),
    ):
        if value:
            shown.append(p({}, f"{name}: {value}"))
    return shown


def _answers(history: DisputeHistory) -> Html:
    if not history.answers:
        return p({"class": "muted"}, "None yet.")
    rows: list[Child] = []
    for answer in history.answers:
        rows.append(
            tr(
                {},
                td({"class": "num"}, str(answer.number)),
                td({}, _sent(answer)),
                td({}, _plain(answer.outcome.value)),
                td({}, _plain(answer.detail or "")),
                td({}, nato_minute(answer.created_at)),
                td({}, answer.actor_id),
            )
        )
    return _grid(("Answer", "What it says", "Outcome", "Why", "Made", "By"), rows)


def _decisions(history: DisputeHistory) -> Html:
    if not history.decisions:
        return p({"class": "muted"}, "None yet.")
    seen = history.seen
    rows: list[Child] = []
    for made in history.decisions:
        theirs = ""
        if made.merchant_amount_minor is not None:
            assert made.merchant_currency is not None, seen.id  # the table's CHECK
            theirs = money_text(
                Money(made.merchant_amount_minor, made.merchant_currency)
            )
        rows.append(
            tr(
                {},
                td({"class": "num"}, str(made.number)),
                td({"class": "num"}, str(made.loss)),
                td({}, _bearer(made.bearer)),
                td({}, _plain(made.cause.value)),
                td({}, made.note),
                td({"class": "num"}, _amount(made.lost_minor, seen)),
                td({"class": "num"}, theirs),
                td({}, nato_minute(made.decided_at)),
                td({}, made.actor_id),
            )
        )
    return _grid(
        (
            "Decision",
            "Of loss",
            "Who bears it",
            "Cause",
            "Note",
            "Lost",
            "The merchant bears",
            "Decided",
            "By",
        ),
        rows,
    )


def _events(history: DisputeHistory) -> Html:
    rows: list[Child] = []
    for event in history.events:
        rows.append(
            tr(
                {},
                td({}, event.vendor_event_id),
                td({}, _plain(event.kind.value)),
                td({"class": "num"}, _amount(event.amount_minor, history.seen)),
                td({}, event.vendor_reason),
                td({}, nato_minute(event.respond_by)),
                td({}, nato_minute(event.occurred_at)),
                td({}, nato_minute(event.recorded_at)),
            )
        )
    return _grid(
        (
            "PSP's event id",
            "What",
            "Amount",
            "The PSP's reason",
            "Answer before",
            "PSP's date",
            "Received",
        ),
        rows,
    )


def _settled(history: DisputeHistory) -> list[Child]:
    seen = history.seen
    link = p(
        {},
        a(
            {"href": f"/staff/settlement/{seen.psp_account_id}"},
            f"Settlement of {seen.psp_account_name}",
        ),
    )
    if not history.settled:
        return [p({"class": "muted"}, "Not settled yet."), link]
    rows: list[Child] = []
    for line in history.settled:
        rows.append(tr({}, _line_cells(line), td({}, line.state.value)))
    return [_grid(("Line", "What", "Gross", "Fee", "Settled", "State"), rows), link]


def render_dispute(
    history: DisputeHistory, draft: DisputeEvidence, note: str | None, now: datetime
) -> Html:
    seen = history.seen
    name = str(dispute_public_id(seen.id))
    why = _why(seen)
    kind = "Inquiry" if seen.state == DisputeStatus.INQUIRY else "Dispute"
    return staff_page(
        name,
        PAGE,
        (),
        p({}, a({"href": PAGE}, "All disputes")),
        h1({}, f"{kind} {name}"),
        p({"role": "status"}, strong({}, note)) if note else None,
        p({}, strong({}, f"{why[0].upper()}{why[1:]}.")) if why else None,
        _facts(seen),
        section({}, h2({}, "What the merchant tells us"), _statements(history)),
        _to_answer(history, draft, now),
        _to_decide(history),
        section({}, h2({}, "Answers we sent"), _answers(history)),
        section({}, h2({}, "Decisions"), _decisions(history)),
        section({}, h2({}, "What the PSP said"), _events(history)),
        section({}, h2({}, "What the PSP settled"), _settled(history)),
    )


# --- handlers -----------------------------------------------------------------------


async def page(database_url: str, open_connection: Connect, now: datetime) -> Response:
    async with await connect(database_url, open_connection=open_connection) as conn:
        disputes = await recent_disputes(conn, now, SHOWN)
        left_out = await refunds_left_out(conn, now)
        waiting = await waiting_lines(conn)
    return HTMLResponse(render_list(disputes, left_out, waiting).markup)


NO_SUCH_DISPUTE = "no such dispute"


async def dispute_page(
    request: Request, database_url: str, open_connection: Connect, now: datetime
) -> Response:
    dispute_id = parse_dispute_id(request.path_params["dispute_id"])
    if dispute_id is None:
        return Response(NO_SUCH_DISPUTE, status_code=404)
    async with await connect(database_url, open_connection=open_connection) as conn:
        history = await dispute_history(conn, dispute_id, now)
        if history is None:
            return Response(NO_SUCH_DISPUTE, status_code=404)
        draft = await draft_evidence(conn, await read_dispute(conn, dispute_id))
    note = request.query_params.get("note")
    return HTMLResponse(render_dispute(history, draft, note, now).markup)


def _answered_note(answered: AnswerDecided | AnswerNotDecided) -> str:
    match answered:
        case AnswerDecided(number=number):
            return f"answer {number} is on its way to the PSP"
        case AnswerNotDecided(reason=reason):
            match reason:
                case "answered_meanwhile":
                    why = "it was answered meanwhile, see what became of that"
                case "explanation_missing":
                    why = "evidence needs an explanation"
                case (
                    "on_its_way"
                    | "over"
                    | "answered"
                    | "nothing_to_accept"
                    | "past_deadline"
                ):
                    why = _blocked(reason)
            return f"not sent: {why}"


def _decided_note(decided: DisputeDecided | DisputeNotDecided) -> str:
    match decided:
        case DisputeDecided(borne=None):
            return "decided: we bear it"
        case DisputeDecided(borne=borne):
            assert borne is not None  # the case above
            return f"decided: the merchant bears {money_text(borne.merchant)}"
        case DisputeNotDecided(reason=reason):
            match reason:
                case "decided_meanwhile":
                    why = "it was decided meanwhile, see that decision"
                case "not_lost":
                    why = "nothing of it is lost now"
                case "note_missing":
                    why = "say in the note why it was lost"
                case "not_the_merchants_cause":
                    why = "a merchant does not bear this cause"
                case "no_order":
                    why = "it is of a second capture, which was never the merchant's"
                case "carrier_lost_it":
                    why = "the carrier lost the parcel, so it is ours"
                case "not_settled":
                    why = "the PSP's fee is known once the dispute is in its settlement"
            return f"not decided: {why}"


def _back(dispute_id: DisputeId, note: str) -> Response:
    return RedirectResponse(
        f"{_address(dispute_id)}?{urlencode({'note': note})}", status_code=303
    )


def _evidence(sent: EvidenceForm) -> DisputeEvidence | None:
    """None: its date is no date."""
    delivered_at: datetime | None = None
    if sent.delivered_at:
        delivered_at = parse_utc_minute(sent.delivered_at)
        if delivered_at is None:
            return None
    tracking_number: TrackingNumber | None = None
    if sent.tracking_number.strip():
        tracking_number = TrackingNumber(sent.tracking_number.strip())
    return DisputeEvidence(
        explanation=sent.explanation.strip(),
        invoice_number=sent.invoice_number.strip() or None,
        carrier_name=sent.carrier_name.strip() or None,
        tracking_number=tracking_number,
        delivered_at=delivered_at,
        delivery_address=sent.delivery_address.strip() or None,
    )


async def answer(
    request: Request,
    database_url: str,
    open_connection: Connect,
    record: type[EvidenceForm] | type[AcceptForm],
    now: datetime,
    rng: random.Random,
) -> Response:
    """Our evidence or that we accept, as the form's `record` says."""
    if not same_origin(request):
        return Response("cross-site POST refused", status_code=403)
    dispute_id = parse_dispute_id(request.path_params["dispute_id"])
    if dispute_id is None:
        return Response(NO_SUCH_DISPUTE, status_code=404)
    sent = await read_form(request, record)
    evidence: DisputeEvidence | None = None
    match sent:
        case None:
            return Response("bad form", status_code=400)
        case EvidenceForm():
            evidence = _evidence(sent)
            if evidence is None:
                return Response("bad form", status_code=400)
        case AcceptForm():
            pass
    async with (
        await connect(database_url, open_connection=open_connection) as conn,
        transaction(conn),
    ):
        if await one_dispute(conn, dispute_id, now) is None:
            return Response(NO_SUCH_DISPUTE, status_code=404)
        answered = await decide_answer(
            conn, dispute_id, int(sent.number), evidence, PERSON, now, rng
        )
    return _back(dispute_id, _answered_note(answered))


async def decide(
    request: Request,
    database_url: str,
    open_connection: Connect,
    now: datetime,
    rng: random.Random,
) -> Response:
    if not same_origin(request):
        return Response("cross-site POST refused", status_code=403)
    dispute_id = parse_dispute_id(request.path_params["dispute_id"])
    if dispute_id is None:
        return Response(NO_SUCH_DISPUTE, status_code=404)
    sent = await read_form(request, DecideForm)
    if sent is None:
        return Response("bad form", status_code=400)
    async with (
        await connect(database_url, open_connection=open_connection) as conn,
        transaction(conn),
    ):
        if await one_dispute(conn, dispute_id, now) is None:
            return Response(NO_SUCH_DISPUTE, status_code=404)
        decided = await decide_dispute(
            conn,
            dispute_id,
            int(sent.number),
            DisputeVerdict(sent.bearer, sent.cause, sent.note.strip()),
            PERSON,
            now,
            rng,
        )
    return _back(dispute_id, _decided_note(decided))

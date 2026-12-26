"""The staff pages on what a carrier's bill left (docs/design-carrier-invoices.md
§6, §7): the differences nobody decided, the largest first, with one form that
takes an invoice's small ones as ours; one difference, with what was decided on it
and the form to decide it, or decide it otherwise; and what buyers paid for that no
carrier billed.

    GET  /staff/carrier-differences            the open ones
    POST /staff/carrier-differences/small      {"of", "up_to", "cause", "note"}
    GET  /staff/carrier-differences/{case_id}  one
    POST /staff/carrier-differences/{case_id}  {"number", "bearer", "cause", "note"}
    GET  /staff/carrier-unbilled?days=45       held and never billed

Mounted outside prod only until staff sign-in exists, as the other staff pages.
"""

import random
import uuid
from datetime import datetime, timedelta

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
    th,
    thead,
    tr,
)
from postgresql_kit.connection import Connect, transaction
from starlette.requests import Request
from starlette.responses import HTMLResponse, Response

from mor.carrier_invoices.attribution import PassedOn
from mor.carrier_invoices.decisions import (
    Decided,
    DecidedSmall,
    MerchantShare,
    NotDecided,
    NotDecidedReason,
    Verdict,
    decide,
    decide_small,
    merchant_share,
    verdict_blocker,
)
from mor.carrier_invoices.records import VarianceBearer, VarianceCause
from mor.carrier_invoices.review import (
    CaseRow,
    DecisionRow,
    HeldRow,
    OpenGroup,
    case_decisions,
    held_unbilled,
    open_cases,
    open_groups,
    read_case,
    read_invoice,
)
from mor.carriers.port import ChargeGroup
from mor.db.connect import connect
from mor.ids import CarrierInvoiceId, ShipmentId, VarianceCaseId
from mor.money.amount import InvalidAmount, Money, parse_major
from mor.public_ids import shipment_public_id
from mor.shipments.store import lock_shipment, read_shipment
from mor.web.forms import read_form, same_origin
from mor.web.staff_carrier_forms import (
    CASES,
    INVOICES,
    PERSON,
    UNBILLED,
    back_to,
    case_address,
    cause_select,
    cause_text,
    group_text,
    invoice_address,
)
from mor.web.staff_layout import money_text, staff_page


SHOWN = 100
GROUPS_SHOWN = 200
UNBILLED_AFTER_DAYS = 45
MAX_DAYS = 3650


class SmallForm(msgspec.Struct, frozen=True, forbid_unknown_fields=True, kw_only=True):
    """`of`: an invoice's id and a group, as `_group_value` writes them."""

    of: str
    cause: VarianceCause
    up_to: str = ""
    note: str = ""


class DecisionForm(
    msgspec.Struct, frozen=True, forbid_unknown_fields=True, kw_only=True
):
    number: str
    bearer: VarianceBearer
    cause: VarianceCause
    note: str = ""


# --- the open ones ------------------------------------------------------------


def _shipment_link(shipment_id: ShipmentId) -> Html:
    shown = shipment_public_id(shipment_id)
    return a({"href": f"/staff/shipments/{shown}"}, shown)


def _weights(case: CaseRow) -> str:
    if case.billed_weight_g is None:
        return f"ours {case.our_weight_g} g"
    return f"{case.billed_weight_g} g (ours {case.our_weight_g} g)"


def _case_table(cases: list[CaseRow]) -> Html:
    if not cases:
        return p({"class": "muted"}, "Every difference is decided.")
    rows: list[Child] = []
    for case in cases:
        difference = money_text(Money(case.difference_minor, case.currency))
        rows.append(
            tr(
                {},
                td({"class": "num"}, a({"href": case_address(case.id)}, difference)),
                td({}, group_text(case.charge_group)),
                td({}, case.merchant_name),
                td({}, _shipment_link(case.shipment_id)),
                td({}, _weights(case)),
                td(
                    {},
                    a(
                        {"href": invoice_address(case.invoice_id)},
                        f"{case.carrier} {case.vendor_invoice_no}",
                    ),
                    f", line {case.line_no}",
                ),
                td({}, nato_minute(case.opened_at)),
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
                    th({"class": "num"}, "Difference"),
                    th({}, "Group"),
                    th({}, "Merchant"),
                    th({}, "Shipment"),
                    th({}, "Billed weight"),
                    th({}, "Invoice"),
                    th({}, "Opened"),
                ),
            ),
            tbody({}, rows),
        ),
    )


def _group_value(invoice_id: CarrierInvoiceId, group: ChargeGroup) -> str:
    return f"{invoice_id}:{group.value}"


def _small_form(groups: list[OpenGroup]) -> Html:
    options: list[Child] = []
    for group in groups:
        options.append(
            option(
                {"value": _group_value(group.invoice_id, group.charge_group)},
                f"{group.carrier} {group.vendor_invoice_no} ({group.currency}),"
                f" {group_text(group.charge_group)}: {group.cases} open",
            )
        )
    return form(
        {"class": "order", "method": "post", "action": f"{CASES}/small"},
        div(
            {"class": "fields"},
            label(
                {"class": "field wide"},
                span({"class": "label"}, "Invoice and group"),
                select({"name": "of"}, options),
            ),
            label(
                {"class": "field"},
                span({"class": "label"}, "Up to, in its currency"),
                input_(
                    {
                        "type": "text",
                        "name": "up_to",
                        "inputmode": "decimal",
                        "required": True,
                    }
                ),
            ),
            label(
                {"class": "field"},
                span({"class": "label"}, "Cause"),
                cause_select(tuple(VarianceCause)),
            ),
            label(
                {"class": "field"},
                span({"class": "label"}, "Note"),
                input_({"type": "text", "name": "note"}),
            ),
        ),
        p({}, button({"type": "submit"}, "Take them as ours")),
    )


def render_cases(
    cases: list[CaseRow], groups: list[OpenGroup], note: str | None
) -> Html:
    small: Child = None
    if groups:
        small = section(
            {},
            h2({}, "Take the small ones as ours"),
            p(
                {"class": "muted"},
                "Decides every open difference of one invoice and group up to the"
                " amount, whether billed too much or too little. It books nothing:"
                " an undecided difference is ours already.",
            ),
            _small_form(groups),
        )
    return staff_page(
        "Carrier differences",
        INVOICES,
        (),
        p({}, a({"href": INVOICES}, "All carrier invoices")),
        h1({}, "Differences to decide"),
        p({"role": "status"}, strong({}, note)) if note else None,
        p(
            {"class": "muted"},
            "What a carrier billed beyond what the buyer paid for it, or below it"
            f" (negative): the largest {SHOWN} nobody decided, by currency. Open"
            " one to decide who bears it.",
        ),
        _case_table(cases),
        small,
    )


async def cases_page(
    request: Request, database_url: str, open_connection: Connect
) -> Response:
    async with await connect(database_url, open_connection=open_connection) as conn:
        cases = await open_cases(conn, SHOWN)
        groups = await open_groups(conn, GROUPS_SHOWN)
    note = request.query_params.get("note")
    return HTMLResponse(render_cases(cases, groups, note).markup)


async def take_small(
    request: Request, database_url: str, open_connection: Connect, now: datetime
) -> Response:
    if not same_origin(request):
        return Response("cross-site POST refused", status_code=403)
    sent = await read_form(request, SmallForm)
    if sent is None:
        return Response("bad form", status_code=400)
    invoice_text, _, group_name = sent.of.partition(":")
    try:
        invoice_id = CarrierInvoiceId(uuid.UUID(invoice_text))
        group = ChargeGroup(group_name)
    except ValueError:
        return Response("bad form", status_code=400)
    async with (
        await connect(database_url, open_connection=open_connection) as conn,
        transaction(conn),
    ):
        bill = await read_invoice(conn, invoice_id)
        if bill is None:
            return Response("no such invoice", status_code=404)
        up_to = parse_major(sent.up_to.strip(), bill.currency)
        if isinstance(up_to, InvalidAmount) or up_to.amount_minor <= 0:
            return back_to(CASES, f"not decided: give an amount in {bill.currency}")
        decided = await decide_small(
            conn,
            invoice_id,
            group,
            up_to.amount_minor,
            sent.cause,
            sent.note.strip(),
            PERSON,
            now,
        )
    match decided:
        case DecidedSmall(cases=cases):
            return back_to(CASES, f"{cases} taken as ours")
        case "note_missing":
            return back_to(CASES, f"not decided: {_not_decided(decided)}")


# --- one of them --------------------------------------------------------------


def _not_decided(reason: NotDecidedReason) -> str:
    match reason:
        case "decided_meanwhile":
            return "it was decided meanwhile, or this form was sent before; look again"
        case "not_the_merchants_cause":
            return "the merchant bears only what its own data caused"
        case "note_missing":
            return "write what the cause is"
        case "credit_passed_on":
            return (
                "a credit given to the merchant rests on what this one charged;"
                " decide that credit again first"
            )
        case "nothing_charged":
            return (
                "the merchant was charged nothing for this shipment, so there is"
                " nothing to give back"
            )
        case "no_amount":
            return "it comes to no amount in the merchant's currency"


def _merchant_part(amount: Money) -> str:
    size = money_text(Money(abs(amount.amount_minor), amount.currency))
    return f"charged {size}" if amount.amount_minor > 0 else f"given back {size}"


def _what_it_does(case: CaseRow, share: MerchantShare) -> list[Child]:
    """What each answer would do now, by the rule that refuses one."""
    ours = verdict_blocker(
        Verdict(VarianceBearer.OURS, VarianceCause.CARRIER_ERROR, ""), share
    )
    merchants = verdict_blocker(
        Verdict(VarianceBearer.MERCHANT, VarianceCause.MERCHANT_WEIGHT, ""), share
    )
    if merchants is not None:
        then = f"Cannot be the merchant's: {_not_decided(merchants)}."
    else:
        assert isinstance(share.passed, PassedOn), "a blocker otherwise"
        then = f"If the merchant's, it is {_merchant_part(share.passed.merchant)}"
        if share.passed.of_difference.amount_minor == case.difference_minor:
            then += "."
        else:
            then += ", all it was charged for this shipment; the rest stays ours."
    parts: list[Child] = [
        p(
            {},
            f"{case.merchant_name} bears {money_text(share.charged)} of this"
            f" shipment's other differences. {then}",
        )
    ]
    if ours is not None:
        parts.append(p({}, f"Cannot be ours: {_not_decided(ours)}."))
    return parts


def _decision_table(decisions: list[DecisionRow]) -> Html:
    if not decisions:
        return p({"class": "muted"}, "Nobody decided it yet: until then it is ours.")
    rows: list[Child] = []
    for place, decision in enumerate(decisions):
        amount = ""
        if (
            decision.merchant_amount_minor is not None
            and decision.merchant_currency is not None
        ):
            amount = _merchant_part(
                Money(decision.merchant_amount_minor, decision.merchant_currency)
            )
        rows.append(
            tr(
                {},
                td({}, f"{decision.number}{', in force' if place == 0 else ''}"),
                td({}, decision.bearer.value),
                td({}, cause_text(decision.cause)),
                td({}, amount),
                td({}, decision.note),
                td({}, f"{nato_minute(decision.decided_at)}, {decision.actor_id}"),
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
                    th({}, "Decision"),
                    th({}, "Who bears it"),
                    th({}, "Cause"),
                    th({}, "The merchant is"),
                    th({}, "Note"),
                    th({}, "Decided"),
                ),
            ),
            tbody({}, rows),
        ),
    )


def _decision_form(case: CaseRow, number: int) -> Html:
    return form(
        {"class": "order", "method": "post", "action": case_address(case.id)},
        input_({"type": "hidden", "name": "number", "value": str(number)}),
        div(
            {"class": "fields"},
            label(
                {"class": "field"},
                span({"class": "label"}, "Who bears it"),
                select(
                    {"name": "bearer", "required": True},
                    option({"value": ""}, "choose"),
                    option({"value": VarianceBearer.OURS.value}, "ours"),
                    option({"value": VarianceBearer.MERCHANT.value}, "the merchant"),
                ),
            ),
            label(
                {"class": "field"},
                span({"class": "label"}, "Cause"),
                cause_select(tuple(VarianceCause)),
            ),
            label(
                {"class": "field wide"},
                span({"class": "label"}, "Note"),
                input_({"type": "text", "name": "note"}),
            ),
        ),
        p({}, button({"type": "submit"}, "Decide" if number == 1 else "Decide again")),
    )


def render_case(
    case: CaseRow,
    decisions: list[DecisionRow],
    share: MerchantShare,
    note: str | None,
) -> Html:
    difference = money_text(Money(case.difference_minor, case.currency))
    number = decisions[0].number + 1 if decisions else 1
    return staff_page(
        "Carrier difference",
        INVOICES,
        (),
        p({}, a({"href": CASES}, "All differences to decide")),
        h1({}, f"Difference of {difference}"),
        p({"role": "status"}, strong({}, note)) if note else None,
        p(
            {},
            f"{group_text(case.charge_group).capitalize()} on ",
            a(
                {"href": invoice_address(case.invoice_id)},
                f"{case.carrier} invoice {case.vendor_invoice_no}",
            ),
            f", line {case.line_no} ({case.description}), for ",
            _shipment_link(case.shipment_id),
            f" of {case.merchant_name}. Billed weight: {_weights(case)}.",
        ),
        section({}, h2({}, "Decided"), _decision_table(decisions)),
        section(
            {},
            h2({}, "Decide" if number == 1 else "Decide again"),
            p(
                {"class": "muted"},
                "The merchant can bear only what its own data caused, and is given"
                " back at most what it was charged for the shipment. Deciding"
                " again first reverses what the decision in force booked.",
            ),
            _what_it_does(case, share),
            _decision_form(case, number),
        ),
    )


def _case_id(request: Request) -> VarianceCaseId | None:
    try:
        return VarianceCaseId(uuid.UUID(request.path_params["case_id"]))
    except ValueError:
        return None


async def case_page(
    request: Request, database_url: str, open_connection: Connect
) -> Response:
    case_id = _case_id(request)
    if case_id is None:
        return Response("no such difference", status_code=404)
    async with await connect(database_url, open_connection=open_connection) as conn:
        case = await read_case(conn, case_id)
        if case is None:
            return Response("no such difference", status_code=404)
        decisions = await case_decisions(conn, case_id)
        shipment = await read_shipment(conn, case.shipment_id)
        assert shipment is not None, "a foreign key"
        share = await merchant_share(
            conn,
            shipment,
            case_id,
            Money(case.difference_minor, case.currency),
        )
    note = request.query_params.get("note")
    return HTMLResponse(render_case(case, decisions, share, note).markup)


async def decide_case(
    request: Request,
    database_url: str,
    open_connection: Connect,
    now: datetime,
    rng: random.Random,
) -> Response:
    if not same_origin(request):
        return Response("cross-site POST refused", status_code=403)
    case_id = _case_id(request)
    if case_id is None:
        return Response("no such difference", status_code=404)
    sent = await read_form(request, DecisionForm)
    # No more digits than the column holds.
    if sent is None or len(sent.number) > 9 or not sent.number.isdecimal():
        return Response("bad form", status_code=400)
    verdict = Verdict(sent.bearer, sent.cause, sent.note.strip())
    async with (
        await connect(database_url, open_connection=open_connection) as conn,
        transaction(conn),
    ):
        case = await read_case(conn, case_id)
        if case is None:
            return Response("no such difference", status_code=404)
        shipment = await lock_shipment(conn, case.shipment_id)
        result = await decide(
            conn, shipment, case_id, int(sent.number), verdict, PERSON, now, rng
        )
    address = case_address(case_id)
    match result:
        case Decided(passed=passed):
            if passed is None:
                return back_to(address, "decided: ours")
            part = _merchant_part(passed.merchant)
            return back_to(address, f"decided: the merchant is {part}")
        case NotDecided(reason=reason):
            return back_to(address, f"not decided: {_not_decided(reason)}")


# --- held and never billed ----------------------------------------------------


def render_unbilled(held: list[HeldRow], days: int) -> Html:
    rows: list[Child] = []
    for row in held:
        rows.append(
            tr(
                {},
                td({}, nato_minute(row.delivered_at)),
                td({}, _shipment_link(row.shipment_id)),
                td({}, row.merchant_name),
                td({}, row.carrier),
                td({}, group_text(row.charge_group)),
                td({"class": "num"}, money_text(Money(row.held_minor, row.currency))),
            )
        )
    listing: Child = p({"class": "muted"}, "None.")
    if rows:
        listing = div(
            {"class": "scroll"},
            table(
                {"class": "grid"},
                thead(
                    {},
                    tr(
                        {},
                        th({}, "Delivered"),
                        th({}, "Shipment"),
                        th({}, "Merchant"),
                        th({}, "Carrier"),
                        th({}, "Group"),
                        th({"class": "num"}, "The buyer paid"),
                    ),
                ),
                tbody({}, rows),
            ),
        )
    return staff_page(
        "Held and never billed",
        INVOICES,
        (),
        p({}, a({"href": INVOICES}, "All carrier invoices")),
        h1({}, "Held and never billed"),
        p(
            {"class": "muted"},
            "What buyers paid us for the carrier on parcels delivered longer ago"
            f" than this, and no line has billed: the first {SHOWN}. Listed only:"
            " it stays held.",
        ),
        form(
            {"class": "filters", "method": "get", "action": UNBILLED},
            label(
                {},
                "Delivered over ",
                input_(
                    {
                        "type": "number",
                        "name": "days",
                        "value": str(days),
                        "min": "0",
                        "max": str(MAX_DAYS),
                    }
                ),
                " days ago",
            ),
            button({"type": "submit"}, "Show"),
        ),
        listing,
    )


async def unbilled_page(
    request: Request, database_url: str, open_connection: Connect, now: datetime
) -> Response:
    asked = request.query_params.get("days", str(UNBILLED_AFTER_DAYS))
    if not (asked.isascii() and asked.isdecimal() and len(asked) <= 4):
        return Response("bad number of days", status_code=400)
    days = min(int(asked), MAX_DAYS)
    async with await connect(database_url, open_connection=open_connection) as conn:
        held = await held_unbilled(conn, now - timedelta(days=days), SHOWN)
    return HTMLResponse(render_unbilled(held, days).markup)

"""The staff page of one carrier invoice (docs/design-carrier-invoices.md §7): its
lines, each beside its shipment, what the buyer paid for each group and what was
billed, and our weight beside the carrier's. A line nothing explains is linked to
a shipment or taken as ours.

    GET  /staff/carrier-invoices/{invoice_id}                       the invoice
    POST /staff/carrier-invoices/{invoice_id}/lines/{line_id}/link  {"shipment"}
    POST /staff/carrier-invoices/{invoice_id}/lines/{line_id}/take  {"cause", "note"}

Mounted outside prod only until staff sign-in exists, as the other staff pages.
"""

import random
import uuid
from dataclasses import dataclass
from datetime import datetime

import msgspec
from conventions_core.dates import nato_date
from html_builder import (
    Child,
    Html,
    a,
    button,
    div,
    form,
    h1,
    input_,
    label,
    p,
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

from mor.carrier_invoices.matching import (
    LineLinked,
    LineTaken,
    NotLinked,
    NotLinkedReason,
    NotTaken,
    NotTakenReason,
    Prospect,
    link_line,
    prospects,
    take_line,
)
from mor.carrier_invoices.records import (
    VarianceBearer,
    VarianceCause,
    merchant_caused,
)
from mor.carrier_invoices.review import (
    GroupRow,
    InvoiceSummary,
    LineRow,
    invoice_lines,
    line_groups,
    read_invoice,
)
from mor.db.connect import Connection, connect
from mor.ids import CarrierInvoiceId, CarrierInvoiceLineId
from mor.money.amount import Money
from mor.money.currency import Currency
from mor.public_ids import parse_shipment_id, shipment_public_id
from mor.shipments.store import lock_shipment, read_shipment
from mor.web.forms import read_form, same_origin
from mor.web.staff_carrier_forms import (
    INVOICES,
    PERSON,
    back_to,
    case_address,
    cause_select,
    cause_text,
    group_text,
    invoice_address,
)
from mor.web.staff_layout import money_text, staff_page


LINES_SHOWN = 300


class LinkForm(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    shipment: str = ""


class TakeForm(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    cause: VarianceCause
    note: str = ""


@dataclass(frozen=True, kw_only=True)
class InvoiceView:
    bill: InvoiceSummary
    lines: list[LineRow]
    groups: dict[CarrierInvoiceLineId, list[GroupRow]]
    prospects: dict[CarrierInvoiceLineId, Prospect]  # of those unexplained


async def read_view(
    conn: Connection, invoice_id: CarrierInvoiceId
) -> InvoiceView | None:
    bill = await read_invoice(conn, invoice_id)
    if bill is None:
        return None
    lines = await invoice_lines(conn, invoice_id, LINES_SHOWN)
    shown: list[CarrierInvoiceLineId] = []
    unexplained: list[CarrierInvoiceLineId] = []
    groups: dict[CarrierInvoiceLineId, list[GroupRow]] = {}
    for line in lines:
        shown.append(line.id)
        groups[line.id] = []
        if line.shipment_id is None and line.taken_cause is None:
            unexplained.append(line.id)
    for group in await line_groups(conn, shown):
        groups[group.line_id].append(group)
    return InvoiceView(
        bill=bill,
        lines=lines,
        groups=groups,
        prospects=await prospects(conn, unexplained),
    )


# --- the page -----------------------------------------------------------------


def _weight(line: LineRow) -> str:
    ours = "" if line.our_weight_g is None else f"{line.our_weight_g} g"
    billed = "" if line.billed_weight_g is None else f"{line.billed_weight_g} g"
    if ours and billed:
        return f"{billed} (ours {ours})"
    return billed or ours


def _link_form(action: str) -> Html:
    return form(
        {"method": "post", "action": f"{action}/link"},
        label(
            {},
            "Is for shipment ",
            input_(
                {
                    "type": "text",
                    "name": "shipment",
                    "placeholder": "shp_…",
                    "required": True,
                }
            ),
        ),
        " ",
        button({"type": "submit"}, "Link"),
    )


def _take_form(action: str) -> Html:
    causes: list[VarianceCause] = []
    for cause in VarianceCause:
        if not merchant_caused(cause):
            causes.append(cause)
    return form(
        {"method": "post", "action": f"{action}/take"},
        label({}, "Or is ours, because of ", cause_select(causes)),
        " ",
        label({}, "Note ", input_({"type": "text", "name": "note"})),
        " ",
        button({"type": "submit", "class": "quiet"}, "Take as ours, for good"),
    )


def _explained(view: InvoiceView, line: LineRow) -> Child:
    if line.shipment_id is not None:
        shown = shipment_public_id(line.shipment_id)
        return [
            a({"href": f"/staff/shipments/{shown}"}, shown),
            f" ({line.matched_by})",
        ]
    if line.taken_cause is not None:
        why = cause_text(line.taken_cause)
        note = f": {line.taken_note}" if line.taken_note else ""
        return f"taken as ours, {why}{note} ({line.taken_by})"
    action = f"{invoice_address(view.bill.id)}/lines/{line.id}"
    match view.prospects.get(line.id):
        case "being_matched":
            return "names a label of ours: being matched"
        case "no_rate":
            return [
                p(
                    {},
                    "Names a label of ours, but no confirmed rate the buyer was"
                    f" quoted with links {view.bill.currency} to the buyer's"
                    " currency: it cannot be linked.",
                ),
                _take_form(action),
            ]
        case None:
            return [_link_form(action), _take_form(action)]


def _difference(group: GroupRow, currency: Currency) -> Child:
    if group.case_id is None or group.difference_minor is None:
        return ""
    text = money_text(Money(group.difference_minor, currency))
    match group.bearer:
        case None:
            state = "to decide"
        case VarianceBearer.OURS:
            state = "ours"
        case VarianceBearer.MERCHANT:
            state = "the merchant's"
    return a({"href": case_address(group.case_id)}, f"{text}, {state}")


def _held(group: GroupRow, currency: Currency) -> str:
    if (
        group.held_minor is None
        or group.held_currency is None
        or group.cleared_minor is None
    ):
        return ""
    held = money_text(Money(group.held_minor, group.held_currency))
    if group.held_currency == currency:
        return held
    return f"{money_text(Money(group.cleared_minor, currency))} ({held})"


def _undone(group: GroupRow) -> Child:
    """What it cleared is held no more: its label was cancelled since."""
    if group.undone_case_id is None:
        return None
    link = a({"href": case_address(group.undone_case_id)}, "undone: order cancelled")
    return span({"class": "muted"}, " ", link)


def _group_cells(group: GroupRow | None, currency: Currency) -> list[Child]:
    if group is None:
        return [td({}, "nothing"), td({}, ""), td({}, ""), td({}, "")]
    return [
        td({}, group_text(group.charge_group)),
        td({"class": "num"}, _held(group, currency), _undone(group)),
        td({"class": "num"}, money_text(Money(group.billed_minor, currency))),
        td({"class": "num"}, _difference(group, currency)),
    ]


def _line_rows(view: InvoiceView, line: LineRow) -> list[Child]:
    """A row per group it bills; the line's own cells span them."""
    groups = view.groups[line.id]
    spans = {"rowspan": str(max(len(groups), 1))}
    first = groups[0] if groups else None
    rows: list[Child] = [
        tr(
            {},
            td(spans, str(line.line_no)),
            td(spans, line.description),
            td(spans, line.tracking_number or "none"),
            td(spans, _weight(line)),
            _group_cells(first, view.bill.currency),
            td(spans, _explained(view, line)),
        )
    ]
    for group in groups[1:]:
        rows.append(tr({}, _group_cells(group, view.bill.currency)))
    return rows


def render(view: InvoiceView, note: str | None) -> Html:
    bill = view.bill
    rows: list[Child] = []
    for line in view.lines:
        rows.extend(_line_rows(view, line))
    billed = money_text(Money(bill.billed_minor, bill.currency))
    unexplained = money_text(Money(bill.unexplained_minor, bill.currency))
    heading = f"Carrier invoice {bill.vendor_invoice_no}"
    return staff_page(
        heading,
        INVOICES,
        (),
        p({}, a({"href": INVOICES}, "All carrier invoices")),
        h1({}, heading),
        p({"role": "status"}, strong({}, note)) if note else None,
        p(
            {},
            f"{bill.carrier}, dated {nato_date(bill.invoiced_on)}, due"
            f" {nato_date(bill.due_on)}. Its lines come to {billed};"
            f" {unexplained} on {bill.unexplained_lines} of {bill.lines} is not"
            " explained yet.",
        ),
        p(
            {"class": "muted"},
            "The first line to bill a group clears what the buyer paid for it; a"
            " line for a label we cancelled, a credit and a later bill clear"
            " nothing. What is left is a difference for a person to decide. Link"
            " a line that names no label of ours to its shipment, or take it as"
            " ours: neither can be undone.",
        ),
        p({}, f"The first {LINES_SHOWN} lines, those not explained first.")
        if bill.lines > LINES_SHOWN
        else None,
        div(
            {"class": "scroll"},
            table(
                {"class": "grid"},
                thead(
                    {},
                    tr(
                        {},
                        th({}, "Line"),
                        th({}, "What"),
                        th({}, "Tracking number"),
                        th({}, "Billed weight"),
                        th({}, "Group"),
                        th({"class": "num"}, "The buyer paid"),
                        th({"class": "num"}, "Billed"),
                        th({"class": "num"}, "Difference"),
                        th({}, "For"),
                    ),
                ),
                tbody({}, rows),
            ),
        ),
    )


async def page(
    request: Request, database_url: str, open_connection: Connect
) -> Response:
    invoice_id = _invoice_id(request)
    if invoice_id is None:
        return Response("no such invoice", status_code=404)
    async with await connect(database_url, open_connection=open_connection) as conn:
        view = await read_view(conn, invoice_id)
    if view is None:
        return Response("no such invoice", status_code=404)
    return HTMLResponse(render(view, request.query_params.get("note")).markup)


# --- a line nothing explains --------------------------------------------------


def _invoice_id(request: Request) -> CarrierInvoiceId | None:
    try:
        return CarrierInvoiceId(uuid.UUID(request.path_params["invoice_id"]))
    except ValueError:
        return None


@dataclass(frozen=True)
class _LineAddress:
    invoice_id: CarrierInvoiceId
    line_id: CarrierInvoiceLineId


def _line_address(request: Request) -> _LineAddress | None:
    invoice_id = _invoice_id(request)
    if invoice_id is None:
        return None
    try:
        line_id = CarrierInvoiceLineId(uuid.UUID(request.path_params["line_id"]))
    except ValueError:
        return None
    return _LineAddress(invoice_id, line_id)


def _not_linked(reason: NotLinkedReason) -> str:
    match reason:
        case "not_in_suspense":
            return "the line is explained already"
        case "being_matched":
            return "it names a label of ours and is matched by itself"
        case "no_rate":
            return (
                "no confirmed rate the buyer was quoted with links the invoice's"
                " currency to the buyer's"
            )
        case "another_carriers":
            return "that shipment did not go by this carrier account"
        case "still_booking":
            return "that shipment's label is still being booked; try again after it"
        case "being_cancelled":
            return "that shipment is being cancelled; try again once it is decided"
        case "anothers_label":
            return "its tracking number is an extra label of another shipment"


def _not_taken(reason: NotTakenReason) -> str:
    match reason:
        case "not_in_suspense":
            return "the line is explained already"
        case "being_matched":
            return "it names a label of ours and is matched by itself"
        case "a_merchants_cause":
            return "a line of no shipment has no merchant"
        case "note_missing":
            return "write what it is"


async def link(
    request: Request,
    database_url: str,
    open_connection: Connect,
    now: datetime,
    rng: random.Random,
) -> Response:
    if not same_origin(request):
        return Response("cross-site POST refused", status_code=403)
    at = _line_address(request)
    if at is None:
        return Response("no such line", status_code=404)
    sent = await read_form(request, LinkForm)
    if sent is None:
        return Response("bad form", status_code=400)
    address = invoice_address(at.invoice_id)
    shipment_id = parse_shipment_id(sent.shipment.strip())
    if shipment_id is None:
        return back_to(address, "not linked: give a shipment as shp_…")
    async with (
        await connect(database_url, open_connection=open_connection) as conn,
        transaction(conn),
    ):
        if await read_shipment(conn, shipment_id) is None:
            return back_to(address, "not linked: there is no such shipment")
        shipment = await lock_shipment(conn, shipment_id)
        result = await link_line(conn, shipment, at.line_id, PERSON, now, rng)
    match result:
        case LineLinked():
            return back_to(address, "linked")
        case NotLinked(reason=reason):
            return back_to(address, f"not linked: {_not_linked(reason)}")


async def take(
    request: Request,
    database_url: str,
    open_connection: Connect,
    now: datetime,
    rng: random.Random,
) -> Response:
    if not same_origin(request):
        return Response("cross-site POST refused", status_code=403)
    at = _line_address(request)
    if at is None:
        return Response("no such line", status_code=404)
    sent = await read_form(request, TakeForm)
    if sent is None:
        return Response("bad form", status_code=400)
    async with (
        await connect(database_url, open_connection=open_connection) as conn,
        transaction(conn),
    ):
        result = await take_line(
            conn, at.line_id, sent.cause, sent.note.strip(), PERSON, now, rng
        )
    address = invoice_address(at.invoice_id)
    match result:
        case LineTaken():
            return back_to(address, "taken as ours")
        case NotTaken(reason=reason):
            return back_to(address, f"not taken: {_not_taken(reason)}")

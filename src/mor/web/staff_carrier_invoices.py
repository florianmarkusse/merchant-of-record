"""The staff Carrier invoices page (docs/design-carrier-invoices.md §3, §7): a
person uploads a carrier's file; the page lists the invoices read from them
with what they come to and how much of it nothing explains, what we owe each
carrier, and the numbers that came again with other content.

    GET  /staff/carrier-invoices   the list
    POST /staff/carrier-invoices   a file, with the account it is of

A file is decoded here once to check it, so one we cannot read is refused with
the reason and nothing is stored. The worker then stores and books its invoices.
One invoice's lines are `mor.web.staff_carrier_invoice`, the differences they left
`mor.web.staff_carrier_cases`.

Mounted outside prod only until staff sign-in exists, as the other staff
pages; until then the actor is this page, not a person.
"""

import random
import uuid
from datetime import datetime
from fractions import Fraction

import msgspec
from conventions_core.dates import nato_date, nato_minute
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

from mor.carrier_invoices.inbound import store_inbox
from mor.carrier_invoices.review import (
    AccountChoice,
    CarrierBalance,
    ConflictRow,
    InvoiceSummary,
    carrier_balances,
    count_open_cases,
    invoicing_accounts,
    recent_conflicts,
    recent_invoices,
)
from mor.carriers import registry
from mor.carriers.accounts import read_carrier_account
from mor.db.connect import Connection, connect
from mor.ids import CarrierAccountId
from mor.money.amount import MAX_MINOR, Money
from mor.money.currency import Currency
from mor.vendor_failures import UndecodableBody
from mor.vendor_inbox import AlreadyStored, Stored
from mor.web.forms import FILE_FIELD, TooLarge, Upload, read_upload, same_origin
from mor.web.staff_carrier_forms import (
    CASES,
    INVOICES,
    PERSON,
    UNBILLED,
    back_to,
    invoice_address,
)
from mor.web.staff_layout import money_text, staff_page


SHOWN = 100
# Some 2,000 lines of the fake's. A file is decoded in one piece, during which
# the server answers nobody else: 0.15 s for one this large.
MAX_FILE_BYTES = 1024 * 1024


class UploadForm(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    account: str


def _gap(bill: InvoiceSummary) -> Child:
    """As money when it is an amount of ours, else exactly in minor units: a
    part of a unit, or a total and lines so far apart that no amount holds it."""
    gap = Fraction(bill.gap_numerator, bill.gap_denominator)
    if gap == 0:
        return "agrees"
    return strong({}, f"off by {_exact(gap, bill.currency)}")


def _exact(amount: Fraction, currency: Currency) -> str:
    if amount.denominator == 1 and abs(amount) <= MAX_MINOR:
        return money_text(Money(amount.numerator, currency))
    return f"{amount} {currency} minor"


def _upload_form(accounts: list[AccountChoice]) -> Html:
    if not accounts:
        return p({"class": "muted"}, "No carrier accounts yet.")
    options: list[Child] = []
    for account in accounts:
        options.append(option({"value": str(account.id)}, account.carrier))
    return form(
        {
            "class": "order",
            "method": "post",
            "action": INVOICES,
            "enctype": "multipart/form-data",
        },
        div(
            {"class": "fields"},
            label(
                {"class": "field"},
                span({"class": "label"}, "Carrier"),
                select({"name": "account"}, options),
            ),
            label(
                {"class": "field wide"},
                span({"class": "label"}, "Invoice file, as the carrier gives it"),
                input_({"type": "file", "name": FILE_FIELD, "required": True}),
            ),
        ),
        p({}, button({"type": "submit"}, "Upload")),
    )


def _unexplained(bill: InvoiceSummary) -> str:
    if bill.unexplained_lines == 0:
        return ""
    amount = money_text(Money(bill.unexplained_minor, bill.currency))
    return f"{amount} on {bill.unexplained_lines}"


def _balance_table(balances: list[CarrierBalance]) -> Html:
    if not balances:
        return p({"class": "muted"}, "Nothing booked yet.")
    rows: list[Child] = []
    for balance in balances:
        owed = Money(-balance.payable_minor, balance.currency)
        suspense = Money(balance.suspense_minor, balance.currency)
        variance = Money(balance.variance_minor, balance.currency)
        rows.append(
            tr(
                {},
                td({}, balance.carrier),
                td({"class": "num"}, money_text(owed)),
                td({"class": "num"}, money_text(suspense)),
                td({"class": "num"}, money_text(variance)),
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
                    th({}, "Carrier"),
                    th({"class": "num"}, "We owe"),
                    th({"class": "num"}, "Not explained"),
                    th({"class": "num"}, "Differences we bear"),
                ),
            ),
            tbody({}, rows),
        ),
    )


def _invoice_table(invoices: list[InvoiceSummary]) -> Html:
    if not invoices:
        return p({"class": "muted"}, "No invoices yet.")
    rows: list[Child] = []
    for bill in invoices:
        billed = money_text(Money(bill.billed_minor, bill.currency))
        rows.append(
            tr(
                {},
                td({}, bill.carrier),
                td({}, a({"href": invoice_address(bill.id)}, bill.vendor_invoice_no)),
                td({}, bill.original_invoice_no or ""),
                td({}, nato_date(bill.invoiced_on)),
                td({}, nato_date(bill.due_on)),
                td({"class": "num"}, str(bill.lines)),
                td({"class": "num"}, billed),
                td({"class": "num"}, _unexplained(bill)),
                td({}, _gap(bill)),
                td({}, nato_minute(bill.recorded_at)),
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
                    th({}, "Carrier"),
                    th({}, "Invoice"),
                    th({}, "Corrects"),
                    th({}, "Dated"),
                    th({}, "Due"),
                    th({"class": "num"}, "Lines"),
                    th({"class": "num"}, "Lines come to"),
                    th({"class": "num"}, "Not explained"),
                    th({}, "Its own total"),
                    th({}, "Read"),
                ),
            ),
            tbody({}, rows),
        ),
    )


def _conflict_table(conflicts: list[ConflictRow]) -> Html:
    if not conflicts:
        return p({"class": "muted"}, "None.")
    rows: list[Child] = []
    for conflict in conflicts:
        rows.append(
            tr(
                {},
                td({}, conflict.carrier),
                td({}, conflict.vendor_invoice_no),
                td({}, conflict.detail),
                td({}, f"{nato_minute(conflict.received_at)}, {conflict.uploaded_by}"),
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
                    th({}, "Carrier"),
                    th({}, "Invoice"),
                    th({}, "What differs from the one we have"),
                    th({}, "Uploaded"),
                ),
            ),
            tbody({}, rows),
        ),
    )


def render(
    accounts: list[AccountChoice],
    invoices: list[InvoiceSummary],
    conflicts: list[ConflictRow],
    balances: list[CarrierBalance],
    to_decide: int,
    note: str | None,
    refused: str | None,
) -> Html:
    return staff_page(
        "Carrier invoices",
        INVOICES,
        (),
        h1({}, "Carrier invoices"),
        p({"role": "status"}, strong({}, note)) if note else None,
        p({"class": "notice bad", "role": "alert"}, refused) if refused else None,
        p(
            {},
            a({"href": CASES}, f"Differences to decide ({to_decide})"),
            ", ",
            a({"href": UNBILLED}, "held and never billed"),
        ),
        section(
            {},
            h2({}, "Upload"),
            p(
                {"class": "muted"},
                "A file we cannot read is refused and nothing of it is kept. An"
                " invoice we already have adds nothing, whatever file it comes in.",
            ),
            _upload_form(accounts),
        ),
        section(
            {},
            h2({}, "Invoices"),
            p(
                {"class": "muted"},
                "What an invoice's lines come to is booked as owed the moment it is"
                " read. Where its own total differs, the lines are what we booked:"
                " ask the carrier.",
            ),
            _invoice_table(invoices),
        ),
        section(
            {},
            h2({}, "Balances"),
            p(
                {"class": "muted"},
                "Per carrier and currency. What we paid a carrier is not taken off"
                " yet. A difference nobody decided is ours.",
            ),
            _balance_table(balances),
        ),
        section(
            {},
            h2({}, "Numbers that came again with other content"),
            p(
                {"class": "muted"},
                "The later file booked nothing. An issued invoice is corrected by a"
                " new one: ask the carrier which of the two holds.",
            ),
            _conflict_table(conflicts),
        ),
    )


async def _render_now(conn: Connection, note: str | None, refused: str | None) -> Html:
    accounts = await invoicing_accounts(conn)
    invoices = await recent_invoices(conn, SHOWN)
    conflicts = await recent_conflicts(conn, SHOWN)
    balances = await carrier_balances(conn)
    to_decide = await count_open_cases(conn)
    return render(accounts, invoices, conflicts, balances, to_decide, note, refused)


async def page(
    request: Request, database_url: str, open_connection: Connect
) -> Response:
    async with await connect(database_url, open_connection=open_connection) as conn:
        shown = await _render_now(conn, request.query_params.get("note"), None)
    return HTMLResponse(shown.markup)


def _account_id(text: str) -> CarrierAccountId | None:
    try:
        return CarrierAccountId(uuid.UUID(text))
    except ValueError:
        return None


async def upload(
    request: Request,
    database_url: str,
    open_connection: Connect,
    now: datetime,
    rng: random.Random,
) -> Response:
    if not same_origin(request):
        return Response("cross-site POST refused", status_code=403)
    sent = await read_upload(request, UploadForm, MAX_FILE_BYTES)
    if sent is None:
        return Response("bad form", status_code=400)
    async with (
        await connect(database_url, open_connection=open_connection) as conn,
        transaction(conn),
    ):
        match sent:
            case TooLarge():
                limit = MAX_FILE_BYTES // (1024 * 1024)
                refused = f"Not stored: the file is larger than {limit} MB."
                shown = await _render_now(conn, None, refused)
                return HTMLResponse(shown.markup, status_code=413)
            case Upload(form=fields, body=body):
                pass
        account_id = _account_id(fields.account)
        if account_id is None:
            return Response("bad form", status_code=400)
        account = await read_carrier_account(conn, account_id)
        if account is None:
            return Response("no such account", status_code=404)
        bills = registry.decode_invoices(account, body)
        if isinstance(bills, UndecodableBody):
            refused = f"Not stored: we cannot read this file ({bills.detail})."
            shown = await _render_now(conn, None, refused)
            return HTMLResponse(shown.markup, status_code=400)
        stored = await store_inbox(conn, account.id, body, PERSON, now, rng)
    match stored:
        case Stored():
            invoices = "1 invoice" if len(bills) == 1 else f"{len(bills)} invoices"
            return back_to(INVOICES, f"stored: {invoices}, listed here once read")
        case AlreadyStored():
            return back_to(INVOICES, "nothing added: this file was uploaded before")

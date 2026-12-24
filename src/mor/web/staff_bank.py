"""The staff Bank pages (docs/design-payments.md §7, the bank statement): per
bank account our `bank` balance beside the bank's own and what sits in
suspense; its entries, unexplained ones first, each credit with a form to
link it to a payout no rule matched, and any entry with a form for a note.
Linking books the match (decided 25-Nov-2026); a note books nothing.

    GET  /staff/bank                                  every account
    GET  /staff/bank/{account}                        one account
    POST /staff/bank/{account}/entries/{entry}/link   {"payout"}
    POST /staff/bank/{account}/entries/{entry}/note   {"note"}

Mounted outside prod only until staff sign-in exists, as the other staff
pages; until then the actor is this page, not a person.
"""

import random
import uuid
from datetime import datetime
from urllib.parse import urlencode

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
    input_,
    label,
    option,
    p,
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
from starlette.responses import HTMLResponse, RedirectResponse, Response

from mor.audit import Actor, ActorKind
from mor.bank.matching import (
    AlreadyNoted,
    EmptyNote,
    Linked,
    Noted,
    NothingToNote,
    NotLinkable,
    link,
    lock_bank_account,
    note_entry,
)
from mor.bank.review import (
    BankSummary,
    EntryRow,
    LinkablePayout,
    bank_summaries,
    bank_summary,
    entries_of,
    linkable_payouts,
)
from mor.db.connect import connect
from mor.ids import ActorId, BankAccountId, BankEntryId, SettlementPayoutId
from mor.money.amount import Money
from mor.money.currency import Currency
from mor.web.forms import read_form, same_origin
from mor.web.staff_layout import money_text, staff_page


PAGE = "/staff/bank"
PERSON = Actor(ActorKind.STAFF, ActorId("staff-bank-page"))
ENTRIES_SHOWN = 100


class LinkForm(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    payout: str


class NoteForm(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    note: str


def _money(amount_minor: int, currency: Currency) -> str:
    return money_text(Money(amount_minor, currency))


def _agreement(summary: BankSummary) -> Child:
    if summary.bank_balance_minor is None:
        return span({"class": "muted"}, "no transactions yet")
    shown = _money(summary.bank_balance_minor, summary.currency)
    if summary.bank_balance_minor == summary.ledger_minor:
        return f"{shown}, agrees"
    off = summary.ledger_minor - summary.bank_balance_minor
    return strong({}, f"{shown}, ours off by {_money(off, summary.currency)}")


def render_accounts(summaries: list[BankSummary]) -> Html:
    rows: list[Child] = []
    for summary in summaries:
        rows.append(
            tr(
                {},
                td({}, a({"href": f"{PAGE}/{summary.id}"}, summary.name)),
                td({}, summary.external_ref),
                td({"class": "num"}, _money(summary.ledger_minor, summary.currency)),
                td({}, _agreement(summary)),
                td({"class": "num"}, _money(summary.suspense_minor, summary.currency)),
                td({"class": "num"}, str(summary.unexplained)),
            )
        )
    listing: Child = p({"class": "muted"}, "No bank accounts yet.")
    if rows:
        listing = div(
            {"class": "scroll"},
            table(
                {"class": "grid"},
                thead(
                    {},
                    tr(
                        {},
                        th({}, "Account"),
                        th({}, "Bank's reference"),
                        th({}, "Our books"),
                        th({}, "The bank says"),
                        th({}, "In suspense"),
                        th({}, "Unexplained entries"),
                    ),
                ),
                tbody({}, rows),
            ),
        )
    return staff_page(
        "Bank",
        PAGE,
        ("table_filter.js",),
        h1({}, "Bank"),
        p(
            {"class": "muted"},
            "Per bank account, one currency each: our books (bank) beside the"
            " bank's own balance after the last transaction read, and what"
            " sits in suspense because nothing explains it yet. Each PSP payout"
            " leaves suspense once its credit is matched.",
        ),
        listing,
    )


def _explained(
    account_id: BankAccountId, entry: EntryRow, payouts: list[LinkablePayout]
) -> Child:
    if entry.payout is not None:
        return f"payout {entry.payout} ({entry.matched_by})"
    if entry.note is not None:
        when = "" if entry.noted_at is None else nato_minute(entry.noted_at)
        return f"{entry.note} ({entry.noted_by}, {when})"
    forms: list[Child] = []
    action = f"{PAGE}/{account_id}/entries/{entry.id}"
    if entry.amount_minor > 0 and payouts:
        options: list[Child] = []
        for payout in payouts:
            options.append(
                option(
                    {"value": str(payout.id)},
                    f"{payout.vendor_payout_id} ({payout.psp_account},"
                    f" {_money(payout.net_minor, entry.currency)},"
                    f" {nato_minute(payout.paid_out_at)})",
                )
            )
        forms.append(
            form(
                {"method": "post", "action": f"{action}/link"},
                label({}, "Is payout ", select({"name": "payout"}, options)),
                " ",
                button({"type": "submit"}, "Link"),
            )
        )
    forms.append(
        form(
            {"method": "post", "action": f"{action}/note"},
            label(
                {},
                "Or what it is ",
                input_({"type": "text", "name": "note", "required": True}),
            ),
            " ",
            button({"type": "submit"}, "Note"),
        )
    )
    return forms


def render_account(
    summary: BankSummary,
    entries: list[EntryRow],
    payouts: list[LinkablePayout],
    note: str | None,
) -> Html:
    rows: list[Child] = []
    for entry in entries:
        rows.append(
            tr(
                {},
                td({}, nato_date(entry.booked_on)),
                td({}, entry.vendor_entry_id),
                td({"class": "num"}, _money(entry.amount_minor, entry.currency)),
                td({}, entry.counterparty),
                td({}, entry.remittance),
                td({}, _explained(summary.id, entry, payouts)),
            )
        )
    listing: Child = p({"class": "muted"}, "No entries read yet.")
    if rows:
        listing = div(
            {"class": "scroll"},
            table(
                {"class": "grid"},
                thead(
                    {},
                    tr(
                        {},
                        th({}, "Booked"),
                        th({}, "Bank's id"),
                        th({}, "Amount"),
                        th({}, "From or to"),
                        th({}, "Text"),
                        th({}, "Explained by"),
                    ),
                ),
                tbody({}, rows),
            ),
        )
    return staff_page(
        summary.name,
        PAGE,
        ("table_filter.js",),
        p({}, a({"href": PAGE}, "All bank accounts")),
        h1({}, f"Bank: {summary.name}"),
        p({"role": "status"}, strong({}, note)) if note else None,
        p(
            {},
            f"Our books {_money(summary.ledger_minor, summary.currency)}; the"
            " bank says ",
            _agreement(summary),
            f"; in suspense {_money(summary.suspense_minor, summary.currency)}.",
        ),
        p(
            {"class": "muted"},
            f"{summary.external_ref}. A credit is matched to a PSP payout when"
            " the payout's id is in its text and nothing else claims either."
            " Linking one by hand books the same match; a note books nothing"
            " and leaves the entry in suspense.",
        ),
        listing,
    )


def _account_id(request: Request) -> BankAccountId | None:
    try:
        return BankAccountId(uuid.UUID(request.path_params["account_id"]))
    except ValueError:
        return None


def _entry_id(request: Request) -> BankEntryId | None:
    try:
        return BankEntryId(uuid.UUID(request.path_params["entry_id"]))
    except ValueError:
        return None


async def accounts_page(database_url: str, open_connection: Connect) -> Response:
    async with await connect(database_url, open_connection=open_connection) as conn:
        summaries = await bank_summaries(conn)
    return HTMLResponse(render_accounts(summaries).markup)


async def account_page(
    request: Request, database_url: str, open_connection: Connect
) -> Response:
    account_id = _account_id(request)
    if account_id is None:
        return Response("no such account", status_code=404)
    async with await connect(database_url, open_connection=open_connection) as conn:
        summary = await bank_summary(conn, account_id)
        if summary is None:
            return Response("no such account", status_code=404)
        entries = await entries_of(conn, account_id, ENTRIES_SHOWN)
        payouts = await linkable_payouts(conn, account_id)
    note = request.query_params.get("note")
    return HTMLResponse(render_account(summary, entries, payouts, note).markup)


def _back(account_id: BankAccountId, note: str) -> Response:
    return RedirectResponse(
        f"{PAGE}/{account_id}?{urlencode({'note': note})}", status_code=303
    )


async def link_entry(
    request: Request,
    database_url: str,
    open_connection: Connect,
    now: datetime,
    rng: random.Random,
) -> Response:
    if not same_origin(request):
        return Response("cross-site POST refused", status_code=403)
    account_id = _account_id(request)
    entry_id = _entry_id(request)
    if account_id is None or entry_id is None:
        return Response("no such entry", status_code=404)
    sent = await read_form(request, LinkForm)
    if sent is None:
        return Response("bad form", status_code=400)
    try:
        payout_id = SettlementPayoutId(uuid.UUID(sent.payout))
    except ValueError:
        return Response("bad form", status_code=400)
    async with (
        await connect(database_url, open_connection=open_connection) as conn,
        transaction(conn),
    ):
        if await bank_summary(conn, account_id) is None:
            return Response("no such account", status_code=404)
        account = await lock_bank_account(conn, account_id)
        result = await link(conn, account, entry_id, payout_id, PERSON, now, rng)
    match result:
        case Linked():
            return _back(account_id, "linked")
        case NotLinkable(reason=reason):
            return _back(account_id, f"not linked: {reason}")


async def note_on_entry(
    request: Request, database_url: str, open_connection: Connect, now: datetime
) -> Response:
    if not same_origin(request):
        return Response("cross-site POST refused", status_code=403)
    account_id = _account_id(request)
    entry_id = _entry_id(request)
    if account_id is None or entry_id is None:
        return Response("no such entry", status_code=404)
    sent = await read_form(request, NoteForm)
    if sent is None:
        return Response("bad form", status_code=400)
    async with (
        await connect(database_url, open_connection=open_connection) as conn,
        transaction(conn),
    ):
        result = await note_entry(conn, account_id, entry_id, sent.note, PERSON, now)
    match result:
        case Noted():
            return _back(account_id, "noted")
        case AlreadyNoted():
            return _back(account_id, "already noted: the first note stands")
        case EmptyNote():
            return _back(account_id, "not noted: write what it is")
        case NothingToNote():
            return Response("no such entry", status_code=404)

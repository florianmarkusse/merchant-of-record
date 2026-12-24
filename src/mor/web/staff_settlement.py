"""The staff Settlement pages (docs/design-payments.md §7,
docs/design-payments.md §7): per PSP account its health
figures (`psp_clearing` and `payout_in_transit` per currency), its payouts
with whether each adds up to its lines yet (open ones first, with how long
they have been open), its exceptions, each open one with a form to
resolve it with a note (question 10 of 20-Nov-2026), and the PSP's events
that named no payment of ours. A note books nothing.

    GET  /staff/settlement                                   every account
    GET  /staff/settlement/{account}                         one account
    POST /staff/settlement/{account}/exceptions/{exception}  resolve one
    POST /staff/settlement/{account}/payouts/{payout}/note   a flagged payout

Each payout shows whether its credit is in the bank yet. One whose credit
arrived while its lines do not add up, or whose credit is not its net, is
flagged and takes a note, which books nothing (docs/design-payments.md §7,
the bank statement).

Mounted outside prod only until staff sign-in exists, as the other staff
pages; until then the actor is this page, not a person.
"""

import uuid
from datetime import datetime, timedelta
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
from postgresql_kit.connection import Connect, transaction
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response

import mor.bank.matching
from mor.audit import Actor, ActorKind
from mor.db.connect import connect
from mor.ids import ActorId, PspAccountId, SettlementExceptionId, SettlementPayoutId
from mor.money.amount import Money
from mor.money.currency import Currency
from mor.settlement.records import Reconciliation
from mor.settlement.review import (
    AccountSummary,
    AlreadyResolved,
    EmptyNote,
    ExceptionRow,
    NoSuchException,
    PayoutRow,
    Resolved,
    UnmatchedEvent,
    account_summaries,
    account_summary,
    exceptions_of,
    payout_difference,
    payout_flagged,
    payouts_of,
    resolve_exception,
    unmatched_events_of,
)
from mor.web.forms import read_form, same_origin
from mor.web.staff_layout import money_text, staff_page


PAGE = "/staff/settlement"
PERSON = Actor(ActorKind.STAFF, ActorId("staff-settlement-page"))
PAYOUTS_SHOWN = 50


class ResolveForm(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    note: str


def _money(amount_minor: int, currency: Currency) -> str:
    return money_text(Money(amount_minor, currency))


def _balances(summary: AccountSummary) -> Child:
    if not summary.balances:
        return span({"class": "muted"}, "nothing booked")
    parts: list[Child] = []
    for balance in summary.balances:
        parts.append(
            div(
                {},
                f"clearing {_money(balance.clearing_minor, balance.currency)}, "
                f"in transit {_money(balance.in_transit_minor, balance.currency)}",
            )
        )
    return parts


def render_accounts(summaries: list[AccountSummary]) -> Html:
    rows: list[Child] = []
    for summary in summaries:
        rows.append(
            tr(
                {},
                td({}, a({"href": f"{PAGE}/{summary.id}"}, summary.name)),
                td({}, summary.settlement_mode),
                td({}, summary.last_read or "—"),
                td({}, _balances(summary)),
                td({"class": "num"}, str(summary.open_exceptions)),
                td({"class": "num"}, str(summary.open_payouts)),
            )
        )
    listing: Child = p({"class": "muted"}, "No PSP accounts yet.")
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
                        th({}, "Settles by"),
                        th({}, "Last read"),
                        th({}, "Balances"),
                        th({}, "Open exceptions"),
                        th({}, "Payouts not adding up"),
                    ),
                ),
                tbody({}, rows),
            ),
        )
    return staff_page(
        "Settlement",
        PAGE,
        ("table_filter.js",),
        h1({}, "Settlement"),
        p(
            {"class": "muted"},
            "Per PSP account: psp_clearing is what the PSP holds for us by our"
            " books, zero once everything captured is settled and paid out; in"
            " transit is what the PSP says it paid out and our bank has not"
            " shown yet.",
        ),
        listing,
    )


def _difference(payout: PayoutRow) -> str:
    """The net less its lines so far: in whole minor units when it is one,
    else exactly (a PSP that counts finer than we do)."""
    difference = payout_difference(payout)
    if difference.denominator == 1:
        return _money(difference.numerator, payout.currency)
    return f"{difference} {payout.currency} minor"


def _in_bank(account_id: PspAccountId, payout: PayoutRow) -> Child:
    """Whether its credit arrived, by how much it differs, and the flag
    with its note form."""
    if payout.arrived_minor is None or payout.arrived_on is None:
        return span({"class": "muted"}, "not yet")
    arrived = f"on {nato_date(payout.arrived_on)}"
    if payout.arrived_minor != payout.net_minor:
        arrived += (
            f", {_money(payout.arrived_minor, payout.currency)}: off by"
            f" {_money(payout.arrived_minor - payout.net_minor, payout.currency)}"
        )
    if not payout_flagged(payout):
        return arrived
    if payout.note is not None:
        when = "" if payout.noted_at is None else nato_minute(payout.noted_at)
        return [arrived, div({}, f"{payout.note} ({payout.noted_by}, {when})")]
    return [
        strong({}, f"flagged: {arrived}"),
        form(
            {
                "method": "post",
                "action": f"{PAGE}/{account_id}/payouts/{payout.id}/note",
            },
            label(
                {},
                "What was found ",
                input_({"type": "text", "name": "note", "required": True}),
            ),
            " ",
            button({"type": "submit"}, "Note"),
        ),
    ]


def _payout_rows(
    account_id: PspAccountId, payouts: list[PayoutRow], now: datetime
) -> Html:
    if not payouts:
        return p({"class": "muted"}, "No payouts read yet.")
    rows: list[Child] = []
    for payout in payouts:
        booked = "—" if payout.booked_at is None else nato_minute(payout.booked_at)
        match payout.reconciliation:
            case Reconciliation.BALANCED:
                state: Child = "adds up"
            case Reconciliation.OPEN:
                state = strong(
                    {},
                    f"open {_age(now - payout.recorded_at)}, off by"
                    f" {_difference(payout)}",
                )
        rows.append(
            tr(
                {},
                td({}, payout.vendor_payout_id),
                td({"class": "num"}, _money(payout.net_minor, payout.currency)),
                td({}, nato_minute(payout.paid_out_at)),
                td({"class": "num"}, f"{payout.booked_lines} of {payout.lines}"),
                td({}, state),
                td({}, booked),
                td({}, _in_bank(account_id, payout)),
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
                    th({}, "Payout"),
                    th({}, "Net paid out"),
                    th({}, "Paid out"),
                    th({}, "Lines booked"),
                    th({}, "Lines add up"),
                    th({}, "Payout booked"),
                    th({}, "In our bank"),
                ),
            ),
            tbody({}, rows),
        ),
    )


def _age(age: timedelta) -> str:
    """How long, in the largest whole unit."""
    if age >= timedelta(days=1):
        return f"{age.days} d"
    if age >= timedelta(hours=1):
        return f"{age.seconds // 3600} h"
    return f"{age.seconds // 60} min"


def _exception_rows(account_id: PspAccountId, found: list[ExceptionRow]) -> Html:
    if not found:
        return p({"class": "muted"}, "No exceptions.")
    rows: list[Child] = []
    for row in found:
        outcome: Child
        if row.note is None:
            outcome = form(
                {
                    "method": "post",
                    "action": f"{PAGE}/{account_id}/exceptions/{row.id}",
                },
                label(
                    {},
                    "What was found ",
                    input_({"type": "text", "name": "note", "required": True}),
                ),
                " ",
                button({"type": "submit"}, "Resolve"),
            )
        else:
            when = "" if row.resolved_at is None else nato_minute(row.resolved_at)
            outcome = span({}, f"{row.note} ({row.resolved_by}, {when})")
        rows.append(
            tr(
                {},
                td({}, row.kind),
                td({}, row.vendor_ref),
                td({}, row.detail),
                td({}, nato_minute(row.created_at)),
                td({}, outcome),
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
                    th({}, "Kind"),
                    th({}, "PSP's id"),
                    th({}, "Detail"),
                    th({}, "Found"),
                    th({}, "Resolved"),
                ),
            ),
            tbody({}, rows),
        ),
    )


def _unmatched_rows(unmatched: list[UnmatchedEvent]) -> Html:
    if not unmatched:
        return p({"class": "muted"}, "None.")
    rows: list[Child] = []
    for event in unmatched:
        rows.append(
            tr(
                {},
                td({}, event.vendor_event_id),
                td({}, event.reference),
                td({}, nato_minute(event.recorded_at)),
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
                    th({}, "PSP's event id"),
                    th({}, "Reference it named"),
                    th({}, "Received"),
                ),
            ),
            tbody({}, rows),
        ),
    )


def render_account(
    summary: AccountSummary,
    payouts: list[PayoutRow],
    found: list[ExceptionRow],
    unmatched: list[UnmatchedEvent],
    note: str | None,
    now: datetime,
) -> Html:
    return staff_page(
        summary.name,
        PAGE,
        ("table_filter.js",),
        p({}, a({"href": PAGE}, "All accounts")),
        h1({}, f"Settlement: {summary.name}"),
        p({"role": "status"}, strong({}, note)) if note else None,
        div({"class": "balances"}, _balances(summary)),
        p(
            {"class": "muted"},
            f"Settles by {summary.settlement_mode}; last read "
            f"{summary.last_read or 'nothing yet'}. Resolving an exception"
            " records what was found and books nothing: a correction is a"
            " journal entry made by hand. A payout is open until the lines"
            " that have arrived add up to its net; lines may still be on"
            " their way. Once its credit is in our bank, a payout still open,"
            " or whose credit is not its net, is flagged.",
        ),
        section({}, h2({}, "Exceptions"), _exception_rows(summary.id, found)),
        section({}, h2({}, "Payouts"), _payout_rows(summary.id, payouts, now)),
        section(
            {},
            h2({}, "Events naming no payment"),
            p(
                {"class": "muted"},
                "Our payment exists before the PSP hears of it, so an event"
                " naming none is the PSP's mistake: ask the PSP. Nothing was"
                " booked for it.",
            ),
            _unmatched_rows(unmatched),
        ),
    )


def _account_id(request: Request) -> PspAccountId | None:
    try:
        return PspAccountId(uuid.UUID(request.path_params["account_id"]))
    except ValueError:
        return None


async def accounts_page(database_url: str, open_connection: Connect) -> Response:
    async with await connect(database_url, open_connection=open_connection) as conn:
        summaries = await account_summaries(conn)
    return HTMLResponse(render_accounts(summaries).markup)


async def account_page(
    request: Request, database_url: str, open_connection: Connect, now: datetime
) -> Response:
    account_id = _account_id(request)
    if account_id is None:
        return Response("no such account", status_code=404)
    async with await connect(database_url, open_connection=open_connection) as conn:
        summary = await account_summary(conn, account_id)
        if summary is None:
            return Response("no such account", status_code=404)
        payouts = await payouts_of(conn, account_id, PAYOUTS_SHOWN)
        found = await exceptions_of(conn, account_id)
        unmatched = await unmatched_events_of(conn, account_id)
    note = request.query_params.get("note")
    return HTMLResponse(
        render_account(summary, payouts, found, unmatched, note, now).markup
    )


async def resolve(
    request: Request, database_url: str, open_connection: Connect, now: datetime
) -> Response:
    if not same_origin(request):
        return Response("cross-site POST refused", status_code=403)
    account_id = _account_id(request)
    try:
        exception_id = SettlementExceptionId(
            uuid.UUID(request.path_params["exception_id"])
        )
    except ValueError:
        return Response("no such exception", status_code=404)
    if account_id is None:
        return Response("no such account", status_code=404)
    sent = await read_form(request, ResolveForm)
    if sent is None:
        return Response("bad form", status_code=400)
    async with (
        await connect(database_url, open_connection=open_connection) as conn,
        transaction(conn),
    ):
        result = await resolve_exception(
            conn, account_id, exception_id, sent.note, PERSON, now
        )
    match result:
        case Resolved():
            note = "resolved"
        case AlreadyResolved():
            note = "already resolved: the first note stands"
        case EmptyNote():
            note = "not resolved: write what was found"
        case NoSuchException():
            return Response("no such exception", status_code=404)
    back = f"{PAGE}/{account_id}?{urlencode({'note': note})}"
    return RedirectResponse(back, status_code=303)


class NoteForm(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    note: str


async def note_on_payout(
    request: Request, database_url: str, open_connection: Connect, now: datetime
) -> Response:
    if not same_origin(request):
        return Response("cross-site POST refused", status_code=403)
    account_id = _account_id(request)
    try:
        payout_id = SettlementPayoutId(uuid.UUID(request.path_params["payout_id"]))
    except ValueError:
        return Response("no such payout", status_code=404)
    if account_id is None:
        return Response("no such account", status_code=404)
    sent = await read_form(request, NoteForm)
    if sent is None:
        return Response("bad form", status_code=400)
    async with (
        await connect(database_url, open_connection=open_connection) as conn,
        transaction(conn),
    ):
        result = await mor.bank.matching.note_payout(
            conn, account_id, payout_id, sent.note, PERSON, now
        )
    match result:
        case mor.bank.matching.Noted():
            note = "noted"
        case mor.bank.matching.AlreadyNoted():
            note = "already noted: the first note stands"
        case mor.bank.matching.EmptyNote():
            note = "not noted: write what was found"
        case mor.bank.matching.NothingToNote():
            return Response("no such payout", status_code=404)
    back = f"{PAGE}/{account_id}?{urlencode({'note': note})}"
    return RedirectResponse(back, status_code=303)

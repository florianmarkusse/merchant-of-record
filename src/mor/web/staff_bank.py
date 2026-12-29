"""The staff Bank pages (docs/design-payments.md §7, the bank statement): per
bank account our `bank` balance beside the bank's own and what sits in
suspense; its entries, unexplained ones first, each with a form to link it to what no
rule matched (a PSP's payout, a transfer to a merchant, a conversion, a carrier we paid)
and one for a note. Linking books the match (decided 25-Nov-2026); a note books nothing.

    GET  /staff/bank                                  every account
    GET  /staff/bank/{account}                        one account
    POST /staff/bank/{account}/entries/{entry}/link   {"what"}
    POST /staff/bank/{account}/entries/{entry}/note   {"note"}

Mounted outside prod only until staff sign-in exists, as the other staff
pages; until then the actor is this page, not a person.
"""

import random
import uuid
from datetime import datetime

import msgspec
from conventions_core.dates import nato_date, nato_minute
from html_builder import (
    Child,
    Html,
    a,
    button,
    form,
    h1,
    input_,
    label,
    option,
    p,
    select,
    span,
    strong,
    td,
    tr,
)
from postgresql_kit.connection import Connect, transaction
from starlette.requests import Request
from starlette.responses import HTMLResponse, Response

from mor.audit import Actor, ActorKind
from mor.bank.entries import (
    Carrier,
    Conversion,
    Linkable,
    PspPayout,
    Transfer,
    side_of,
)
from mor.bank.matching import (
    Linked,
    NotLinkable,
    link,
    lock_bank_account,
    note_entry,
)
from mor.bank.review import (
    BankSummary,
    CarrierFacts,
    Choice,
    ConversionFacts,
    EntryRow,
    PspPayoutFacts,
    TransferFacts,
    bank_summaries,
    bank_summary,
    entries_of,
    linkable,
)
from mor.db.connect import connect
from mor.ids import (
    ActorId,
    BankAccountId,
    BankEntryId,
    CarrierCode,
    PayoutConversionId,
    PayoutInstructionId,
    SettlementPayoutId,
)
from mor.money.currency import Currency
from mor.settlement.review import (
    AlreadyNoted,
    EmptyNote,
    Noted,
    NothingToNote,
)
from mor.web.forms import posted_form
from mor.web.staff_layout import amount_text, back_to, grid, staff_page
from mor.web.staff_payout import conversion_text, payout_address, transfer_text


PAGE = "/staff/bank"
PERSON = Actor(ActorKind.STAFF, ActorId("staff-bank-page"))
ENTRIES_SHOWN = 100


class LinkForm(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    what: str  # as `_choice_value` writes it


class NoteForm(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    note: str


def _agreement(summary: BankSummary) -> Child:
    if summary.bank_balance_minor is None:
        return span({"class": "muted"}, "no transactions yet")
    shown = amount_text(summary.bank_balance_minor, summary.currency)
    if summary.bank_balance_minor == summary.ledger_minor:
        return f"{shown}, agrees"
    off = summary.ledger_minor - summary.bank_balance_minor
    return strong({}, f"{shown}, ours off by {amount_text(off, summary.currency)}")


def render_accounts(summaries: list[BankSummary]) -> Html:
    rows: list[Child] = []
    for summary in summaries:
        rows.append(
            tr(
                {},
                td({}, a({"href": f"{PAGE}/{summary.id}"}, summary.name)),
                td({}, summary.external_ref),
                td(
                    {"class": "num"},
                    amount_text(summary.ledger_minor, summary.currency),
                ),
                td({}, _agreement(summary)),
                td(
                    {"class": "num"},
                    amount_text(summary.suspense_minor, summary.currency),
                ),
                td({"class": "num"}, str(summary.unexplained)),
            )
        )
    listing: Child = p({"class": "muted"}, "No bank accounts yet.")
    if rows:
        listing = grid(
            (
                "Account",
                "Bank's reference",
                "Our books",
                "The bank says",
                "In suspense",
                "Unexplained entries",
            ),
            rows,
        )
    return staff_page(
        "Bank",
        PAGE,
        h1({}, "Bank"),
        p(
            {"class": "muted"},
            "Per bank account, one currency each: our books (bank) beside the"
            " bank's own balance after the last transaction read, and what"
            " sits in suspense because nothing explains it yet. An entry"
            " leaves suspense once it is matched to what we knew of.",
        ),
        listing,
    )


def _choice_value(named: Linkable) -> str:
    match named:
        case PspPayout(payout_id=payout_id):
            return f"payout:{payout_id}"
        case Transfer(instruction_id=instruction_id):
            return f"transfer:{instruction_id}"
        case Conversion(conversion_id=conversion_id):
            return f"conversion:{conversion_id}"
        case Carrier(carrier=carrier):
            return f"carrier:{carrier}"


def _parse_choice(text: str) -> Linkable | None:
    kind, _, name = text.partition(":")
    if kind == "carrier":
        return Carrier(CarrierCode(name))
    try:
        found = uuid.UUID(name)
    except ValueError:
        return None
    if kind == "payout":
        return PspPayout(SettlementPayoutId(found))
    if kind == "transfer":
        return Transfer(PayoutInstructionId(found))
    if kind == "conversion":
        return Conversion(PayoutConversionId(found))
    return None


def _choice_text(choice: Choice, currency: Currency) -> str:
    match choice.facts:
        case PspPayoutFacts() as payout:
            return (
                f"payout {payout.vendor_payout_id} ({payout.psp_account},"
                f" {amount_text(payout.net_minor, currency)},"
                f" {nato_minute(payout.paid_out_at)})"
            )
        case TransferFacts() as transfer:
            what = "back from" if transfer.comes_in else "to"
            return (
                f"transfer {transfer.number} {what} {transfer.merchant_name}"
                f" ({amount_text(transfer.amount_minor, currency)},"
                f" {transfer_text(transfer.state)}, {nato_minute(transfer.created_at)})"
            )
        case ConversionFacts() as conversion:
            what = "bought" if conversion.comes_in else "sold"
            amount = "amount unknown"
            if conversion.amount_minor is not None:
                amount = amount_text(conversion.amount_minor, currency)
            return (
                f"{what} by conversion {conversion.number} for"
                f" {conversion.merchant_name} ({amount},"
                f" {conversion_text(conversion.state)},"
                f" {nato_minute(conversion.created_at)})"
            )
        case CarrierFacts() as paid:
            return (
                f"paid to carrier {paid.carrier}"
                f" (we owe {amount_text(paid.owed_minor, currency)})"
            )


def _matched(entry: EntryRow) -> Child:
    """What it was matched to, or nothing."""
    by = f" ({entry.matched_by})"
    if entry.psp_payout is not None:
        return f"payout {entry.psp_payout}{by}"
    if entry.carrier is not None:
        return f"paid to carrier {entry.carrier}{by}"
    if entry.merchant_payout is None:
        return None
    what = f"conversion {entry.conversion}"
    if entry.transfer is not None:
        what = f"transfer {entry.transfer}"
        if entry.amount_minor > 0:
            what += " come back"
    href = payout_address(entry.merchant_payout)
    return [a({"href": href}, f"{what} of a merchant's payout"), by]


def _explained(
    account_id: BankAccountId, entry: EntryRow, choices: list[Choice]
) -> Child:
    matched = _matched(entry)
    if matched is not None:
        return matched
    if entry.note is not None:
        when = "" if entry.noted_at is None else nato_minute(entry.noted_at)
        return f"{entry.note} ({entry.noted_by}, {when})"
    forms: list[Child] = []
    action = f"{PAGE}/{account_id}/entries/{entry.id}"
    options: list[Child] = []
    for choice in choices:
        if choice.side == side_of(entry.amount_minor):
            options.append(
                option(
                    {"value": _choice_value(choice.named)},
                    _choice_text(choice, entry.currency),
                )
            )
    if options:
        forms.append(
            form(
                {"method": "post", "action": f"{action}/link"},
                label({}, "Is ", select({"name": "what"}, options)),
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
    choices: list[Choice],
    note: str | None,
) -> Html:
    rows: list[Child] = []
    for entry in entries:
        rows.append(
            tr(
                {},
                td({}, nato_date(entry.booked_on)),
                td({}, entry.vendor_entry_id),
                td({"class": "num"}, amount_text(entry.amount_minor, entry.currency)),
                td({}, entry.counterparty),
                td({}, entry.remittance),
                td({}, _explained(summary.id, entry, choices)),
            )
        )
    listing: Child = p({"class": "muted"}, "No entries read yet.")
    if rows:
        listing = grid(
            ("Booked", "Bank's id", "Amount", "From or to", "Text", "Explained by"),
            rows,
        )
    return staff_page(
        summary.name,
        PAGE,
        p({}, a({"href": PAGE}, "All bank accounts")),
        h1({}, f"Bank: {summary.name}"),
        p({"role": "status"}, strong({}, note)) if note else None,
        p(
            {},
            f"Our books {amount_text(summary.ledger_minor, summary.currency)}; the"
            " bank says ",
            _agreement(summary),
            f"; in suspense {amount_text(summary.suspense_minor, summary.currency)}.",
        ),
        p(
            {"class": "muted"},
            f"{summary.external_ref}. An entry is matched to a PSP's payout, or"
            " to a transfer or a conversion of a merchant's payout, when its id is in"
            " the text and nothing else claims either. What we paid a carrier you link."
            " Linking one by hand books the same match; a note books nothing"
            " and leaves the entry in suspense.",
        ),
        listing,
    )


async def accounts_page(database_url: str, open_connection: Connect) -> Response:
    async with await connect(database_url, open_connection=open_connection) as conn:
        summaries = await bank_summaries(conn)
    return HTMLResponse(render_accounts(summaries).markup)


async def account_page(
    request: Request, database_url: str, open_connection: Connect
) -> Response:
    account_id = BankAccountId(request.path_params["account_id"])
    async with await connect(database_url, open_connection=open_connection) as conn:
        summary = await bank_summary(conn, account_id)
        if summary is None:
            return Response("no such account", status_code=404)
        entries = await entries_of(conn, account_id, ENTRIES_SHOWN)
        choices = await linkable(conn, account_id)
    note = request.query_params.get("note")
    return HTMLResponse(render_account(summary, entries, choices, note).markup)


async def link_entry(
    request: Request,
    database_url: str,
    open_connection: Connect,
    now: datetime,
    rng: random.Random,
) -> Response:
    sent = await posted_form(request, LinkForm)
    if isinstance(sent, Response):
        return sent
    account_id = BankAccountId(request.path_params["account_id"])
    entry_id = BankEntryId(request.path_params["entry_id"])
    named = _parse_choice(sent.what)
    if named is None:
        return Response("bad form", status_code=400)
    async with (
        await connect(database_url, open_connection=open_connection) as conn,
        transaction(conn),
    ):
        if await bank_summary(conn, account_id) is None:
            return Response("no such account", status_code=404)
        account = await lock_bank_account(conn, account_id)
        result = await link(conn, account, entry_id, named, PERSON, now, rng)
    match result:
        case Linked():
            return back_to(f"{PAGE}/{account_id}", "linked")
        case NotLinkable(reason=reason):
            return back_to(f"{PAGE}/{account_id}", f"not linked: {reason}")


async def note_on_entry(
    request: Request, database_url: str, open_connection: Connect, now: datetime
) -> Response:
    sent = await posted_form(request, NoteForm)
    if isinstance(sent, Response):
        return sent
    account_id = BankAccountId(request.path_params["account_id"])
    entry_id = BankEntryId(request.path_params["entry_id"])
    async with (
        await connect(database_url, open_connection=open_connection) as conn,
        transaction(conn),
    ):
        result = await note_entry(conn, account_id, entry_id, sent.note, PERSON, now)
    match result:
        case Noted():
            return back_to(f"{PAGE}/{account_id}", "noted")
        case AlreadyNoted():
            return back_to(
                f"{PAGE}/{account_id}", "already noted: the first note stands"
            )
        case EmptyNote():
            return back_to(f"{PAGE}/{account_id}", "not noted: write what it is")
        case NothingToNote():
            return Response("no such entry", status_code=404)

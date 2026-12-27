"""The test setup's page: the vendors' side of what a person tries by hand
(docs/design-test-setup.md §4). Never part of the prod app.

    GET  /_fake/                     every fake PSP and bank account
    POST /_fake/sandbox/settlement   PSP side: cut a settlement, maybe with
                                     a fault, and a bank fault for its
                                     credit (docs/design-payments.md §7)
    POST /_fake/sandbox/refund       PSP side: what the buyer's bank says of a
                                     refund, or that its money came back
    POST /_fake/sandbox/dispute      PSP side: the buyer's bank asks about a
                                     payment, or takes its money back
    POST /_fake/sandbox/dispute-end  PSP side: what the bank then decides
    POST /_fake/sandbox/transfer     rail side: what the merchant's bank says of
                                     a payout's transfer
    POST /_fake/sandbox/top-up       rail side: money of ours arrives there
    POST /_fake/sandbox/settle       rail side: what conversions bought arrives
    POST /_fake/sandbox/bank-book    bank side: book what is pending
    POST /_fake/sandbox/carrier-invoice  carrier side: bill every label not
                                     billed yet, maybe with a fault; the page
                                     then links the files, to be uploaded on
                                     the Carrier invoices staff page

Forms are plain POSTs answered with a redirect back to the page, which
carries a short note on what happened. The buttons call the fake's own API
over HTTP, as the fuzzer does; nothing here writes the fake's tables.
"""

from dataclasses import dataclass
from typing import Literal
from urllib.parse import quote, urlencode

import httpx2
import msgspec
from html_builder import (
    Child,
    Html,
    a,
    body,
    button,
    document,
    form,
    h1,
    h2,
    head,
    html,
    input_,
    li,
    meta,
    option,
    p,
    section,
    select,
    strong,
    title,
    ul,
)
from postgresql_kit.connection import Connect
from postgresql_kit.rows import fetch_all, fetch_one, maybe_value
from psycopg.rows import class_row
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response

from mor.db.connect import Connection, connect
from mor.dev_vendors.bank import BANK_FAULTS
from mor.dev_vendors.carrier_invoices import INVOICE_FAULTS, CutAnswer
from mor.dev_vendors.psp import CUT_FAULTS
from mor.ids import (
    BankAccountId,
    CarrierAccountId,
    CarrierCode,
    DisputeId,
    PaymentAttemptId,
    PspAccountId,
    PspDisputeId,
    PspPaymentId,
    PspRefundId,
    RailAccountId,
    RailTransferId,
)
from mor.money.amount import Money
from mor.money.currency import Currency
from mor.payouts.transfers import TransferState
from mor.psp.port import DisputeStatus, SettlementMode
from mor.refunds.records import RefundState
from mor.web.forms import read_form, same_origin
from mor.web.staff_layout import money_text


PAGE = "/_fake/"
REFUNDS_SHOWN = 20
PAYMENTS_SHOWN = 10


# --- forms, decoded at the edge -------------------------------------------


class SettlementForm(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    account_id: PspAccountId
    fault: str = ""
    bank_fault: str = ""


class RefundForm(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    account_id: PspAccountId
    provider_refund_id: PspRefundId
    outcome: Literal["succeeded", "failed"]


class TransferForm(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    account_id: RailAccountId
    provider_transfer_id: RailTransferId
    outcome: Literal["paid", "failed", "returned"]


class TopUpForm(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    account_id: RailAccountId
    amount: str
    currency: Currency


class SettleForm(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    account_id: RailAccountId


class DisputeForm(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    attempt_id: PaymentAttemptId
    stage: Literal["inquiry", "dispute"]


type BankSays = Literal["opened", "closed", "won", "lost"]


class DisputeEndForm(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    dispute_id: DisputeId
    outcome: BankSays


class BankForm(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    bank_account_id: BankAccountId


class CarrierInvoiceForm(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    carrier_account_id: CarrierAccountId
    fault: str = ""


def _back(note: str) -> Response:
    return RedirectResponse(f"{PAGE}?{urlencode({'note': note})}", status_code=303)


# --- what the page shows ----------------------------------------------------


@dataclass(frozen=True)
class PspRow:
    id: PspAccountId
    name: str
    settlement_mode: SettlementMode


@dataclass(frozen=True, kw_only=True)
class RefundRow:
    """A refund the PSP made for us, whose end is the sandbox's to say."""

    account_id: PspAccountId
    account_name: str
    provider_refund_id: PspRefundId
    outcome: RefundState
    amount_minor: int
    currency: Currency


@dataclass(frozen=True)
class RailRow:
    id: RailAccountId
    name: str


@dataclass(frozen=True, kw_only=True)
class TransferRow:
    """A payout's transfer the rail took, whose end is the sandbox's to say."""

    account_id: RailAccountId
    account_name: str
    provider_transfer_id: RailTransferId
    state: TransferState
    amount_minor: int
    currency: Currency


@dataclass(frozen=True, kw_only=True)
class PaidRow:
    """A captured payment its buyer's bank can dispute."""

    attempt_id: PaymentAttemptId
    account_name: str
    provider_payment_id: PspPaymentId
    amount_minor: int
    currency: Currency


@dataclass(frozen=True, kw_only=True)
class DisputeRow:
    id: DisputeId
    account_name: str
    provider_dispute_id: PspDisputeId
    state: DisputeStatus
    amount_minor: int
    currency: Currency


@dataclass(frozen=True)
class BankRow:
    id: BankAccountId
    name: str
    currency: Currency


@dataclass(frozen=True)
class CarrierRow:
    id: CarrierAccountId
    carrier: CarrierCode
    base_url: str


@dataclass(frozen=True, kw_only=True)
class View:
    psp_accounts: list[PspRow]
    refunds: list[RefundRow]
    rails: list[RailRow]
    transfers: list[TransferRow]
    payments: list[PaidRow]
    disputes: list[DisputeRow]
    bank_accounts: list[BankRow]
    carrier_accounts: list[CarrierRow]
    note: str | None
    billed_by: str | None  # the carrier account that just cut `files`
    files: list[str]  # its invoices' numbers


async def read_view(
    conn: Connection, note: str | None, billed_by: str | None, files: list[str]
) -> View:
    async with conn.cursor(row_factory=class_row(PspRow)) as cur:
        await cur.execute(
            "SELECT id, name, settlement_mode"
            " FROM psp_account WHERE kind = 'fake'"
            ' ORDER BY name COLLATE "und-x-icu"'
        )
        psp_accounts = await cur.fetchall()
    refunds = await fetch_all(
        conn,
        """
        SELECT a.id AS account_id, a.name AS account_name, t.provider_refund_id,
               t.outcome, r.amount_minor, r.currency
        FROM refund_request t JOIN refund r ON r.id = t.refund_id
        JOIN payment_attempt p ON p.id = r.attempt_id
        JOIN psp_account a ON a.id = p.psp_account_id
        WHERE a.kind = 'fake' AND t.provider_refund_id IS NOT NULL
          AND t.outcome IN ('pending', 'succeeded')
        ORDER BY (t.outcome = 'pending') DESC, t.created_at DESC, t.id DESC
        LIMIT %(shown)s
        """,
        {"shown": REFUNDS_SHOWN},
        RefundRow,
    )
    rails = await fetch_all(
        conn,
        "SELECT id, name FROM rail_account WHERE kind = 'fake' ORDER BY name",
        {},
        RailRow,
    )
    transfers = await fetch_all(
        conn,
        """
        SELECT a.id AS account_id, a.name AS account_name, i.provider_transfer_id,
               i.state, i.amount_minor, i.currency
        FROM payout_instruction i JOIN rail_account a ON a.id = i.rail_account_id
        WHERE a.kind = 'fake' AND i.provider_transfer_id IS NOT NULL
          AND i.state IN ('pending', 'paid')
        ORDER BY (i.state = 'pending') DESC, i.created_at DESC, i.id DESC, a.id
        LIMIT %(shown)s
        """,
        {"shown": REFUNDS_SHOWN},
        TransferRow,
    )
    payments = await fetch_all(
        conn,
        """
        SELECT p.id AS attempt_id, a.name AS account_name, p.provider_payment_id,
               p.amount_minor, p.currency
        FROM payment_attempt p JOIN psp_account a ON a.id = p.psp_account_id
        WHERE a.kind = 'fake' AND p.state = 'captured'
          AND p.provider_payment_id IS NOT NULL
          AND NOT EXISTS (SELECT 1 FROM dispute d WHERE d.attempt_id = p.id)
        ORDER BY p.created_at DESC, p.id DESC, a.id
        LIMIT %(shown)s
        """,
        {"shown": PAYMENTS_SHOWN},
        PaidRow,
    )
    disputes = await fetch_all(
        conn,
        """
        SELECT d.id, a.name AS account_name, d.provider_dispute_id, d.state,
               d.amount_minor, d.currency
        FROM dispute d JOIN psp_account a ON a.id = d.psp_account_id
        WHERE a.kind = 'fake' AND d.state NOT IN ('accepted', 'closed')
        ORDER BY d.recorded_at DESC, d.id DESC, a.id
        LIMIT %(shown)s
        """,
        {"shown": PAYMENTS_SHOWN},
        DisputeRow,
    )
    async with conn.cursor(row_factory=class_row(BankRow)) as cur:
        await cur.execute(
            "SELECT id, name, currency"
            " FROM bank_account WHERE kind = 'fake'"
            ' ORDER BY name COLLATE "und-x-icu"'
        )
        bank_accounts = await cur.fetchall()
    carrier_accounts = await fetch_all(
        conn,
        "SELECT id, carrier, base_url FROM carrier_account WHERE kind = 'fake'"
        " ORDER BY carrier",
        {},
        CarrierRow,
    )
    return View(
        psp_accounts=psp_accounts,
        refunds=refunds,
        rails=rails,
        transfers=transfers,
        payments=payments,
        disputes=disputes,
        bank_accounts=bank_accounts,
        carrier_accounts=carrier_accounts,
        note=note,
        billed_by=billed_by,
        files=files,
    )


def _button(action: str, label: str, fields: dict[str, str]) -> Html:
    hidden: list[Child] = []
    for name, value in fields.items():
        hidden.append(input_({"type": "hidden", "name": name, "value": value}))
    return form(
        {"method": "post", "action": action}, hidden, button({"type": "submit"}, label)
    )


def _settlement_section(view: View) -> Html | None:
    if not view.psp_accounts:
        return None
    options: list[Html] = [option({"value": ""}, "no fault")]
    for fault in CUT_FAULTS:
        options.append(option({"value": fault}, fault))
    bank_options: list[Html] = [option({"value": ""}, "no bank fault")]
    for bank_fault in BANK_FAULTS:
        bank_options.append(option({"value": bank_fault}, bank_fault))
    rows: list[Child] = []
    for account in view.psp_accounts:
        rows.append(
            li(
                {},
                form(
                    {"method": "post", "action": "/_fake/sandbox/settlement"},
                    input_(
                        {
                            "type": "hidden",
                            "name": "account_id",
                            "value": str(account.id),
                        }
                    ),
                    f"{account.name} (settles by {account.settlement_mode}) ",
                    select({"name": "fault", "aria-label": "fault"}, options),
                    " ",
                    select(
                        {"name": "bank_fault", "aria-label": "bank fault"}, bank_options
                    ),
                    " ",
                    button({"type": "submit"}, "cut a settlement"),
                ),
            )
        )
    return section(
        {},
        h2({}, "PSP settlement"),
        p(
            {},
            "The fake PSP settles every captured payment not settled yet, one"
            " batch per currency. Our side reads it at the account's next look;"
            " see ",
            a({"href": "/staff/settlement"}, "the Settlement staff page"),
            ".",
        ),
        ul({}, rows),
    )


def _rail_section(view: View) -> Html | None:
    if not view.rails:
        return None
    currencies: list[Html] = []
    for currency in Currency:
        currencies.append(option({"value": currency.value}, currency.value))
    rows: list[Child] = []
    for account in view.rails:
        rows.append(
            li(
                {},
                form(
                    {"method": "post", "action": "/_fake/sandbox/top-up"},
                    input_(
                        {
                            "type": "hidden",
                            "name": "account_id",
                            "value": str(account.id),
                        }
                    ),
                    f"{account.name} ",
                    input_({"name": "amount", "aria-label": "amount"}),
                    " ",
                    select({"name": "currency", "aria-label": "currency"}, currencies),
                    " ",
                    button({"type": "submit"}, f"put it in {account.name}"),
                ),
                _button(
                    "/_fake/sandbox/settle",
                    f"settle the conversions of {account.name}",
                    {"account_id": str(account.id)},
                ),
            )
        )
    return section(
        {},
        h2({}, "Payout rails"),
        p(
            {},
            "The money we hold at each. A payout is sent once its rail holds it, or"
            " holds enough to buy it with; one that waits looks again each day, or when"
            " asked on its page.",
        ),
        ul({}, rows),
    )


def _transfer_section(view: View) -> Html | None:
    if not view.transfers:
        return None
    rows: list[Child] = []
    for transfer in view.transfers:
        fields = {
            "account_id": str(transfer.account_id),
            "provider_transfer_id": str(transfer.provider_transfer_id),
        }
        amount = money_text(Money(transfer.amount_minor, transfer.currency))
        name = f"{transfer.provider_transfer_id} of {amount}"
        action = "/_fake/sandbox/transfer"
        buttons: list[Child] = []
        if transfer.state == TransferState.PENDING:
            buttons.append(
                _button(action, f"pay {name}", {**fields, "outcome": "paid"})
            )
            buttons.append(
                _button(action, f"fail {name}", {**fields, "outcome": "failed"})
            )
        else:
            buttons.append(
                _button(action, f"send back {name}", {**fields, "outcome": "returned"})
            )
        rows.append(li({}, f"{transfer.account_name}, {transfer.state} ", buttons))
    return section(
        {},
        h2({}, "Payout transfers"),
        p(
            {},
            "What the merchant's bank says of a transfer: a waiting one is paid or"
            " fails, and the money of a paid one may still come back. The newest"
            f" {REFUNDS_SHOWN}, waiting ones first; see ",
            a({"href": "/staff/payouts"}, "the Payouts staff page"),
            ".",
        ),
        ul({}, rows),
    )


def _refund_section(view: View) -> Html | None:
    if not view.refunds:
        return None
    rows: list[Child] = []
    for refund in view.refunds:
        fields = {
            "account_id": str(refund.account_id),
            "provider_refund_id": str(refund.provider_refund_id),
        }
        amount = money_text(Money(refund.amount_minor, refund.currency))
        name = f"{refund.provider_refund_id} of {amount}"
        action = "/_fake/sandbox/refund"
        buttons: list[Child] = []
        if refund.outcome == RefundState.PENDING:
            buttons.append(
                _button(action, f"pay {name}", {**fields, "outcome": "succeeded"})
            )
            buttons.append(
                _button(action, f"fail {name}", {**fields, "outcome": "failed"})
            )
        else:
            buttons.append(
                _button(action, f"send back {name}", {**fields, "outcome": "failed"})
            )
        rows.append(li({}, f"{refund.account_name}, {refund.outcome} ", buttons))
    return section(
        {},
        h2({}, "PSP refunds"),
        p(
            {},
            "What the buyer's bank says of a refund: a waiting one is paid or"
            " fails, and the money of a paid one may still come back. The newest"
            f" {REFUNDS_SHOWN}, waiting ones first; see ",
            a({"href": "/staff/refunds"}, "the Refunds staff page"),
            ".",
        ),
        ul({}, rows),
    )


def _bank_may_say(state: DisputeStatus) -> tuple[BankSays, ...]:
    match state:
        case DisputeStatus.INQUIRY:
            return ("opened", "closed")
        case DisputeStatus.NEEDS_RESPONSE | DisputeStatus.UNDER_REVIEW:
            return ("won", "lost")
        case DisputeStatus.WON:
            return ("lost",)
        case DisputeStatus.LOST:
            return ("won",)
        case DisputeStatus.ACCEPTED | DisputeStatus.CLOSED:
            return ()


def _dispute_section(view: View) -> Html | None:
    if not view.payments and not view.disputes:
        return None
    rows: list[Child] = []
    for dispute in view.disputes:
        amount = money_text(Money(dispute.amount_minor, dispute.currency))
        ends: list[Child] = []
        for outcome in _bank_may_say(dispute.state):
            ends.append(
                _button(
                    "/_fake/sandbox/dispute-end",
                    f"{outcome}: {dispute.provider_dispute_id} of {amount}",
                    {"dispute_id": str(dispute.id), "outcome": outcome},
                )
            )
        state = dispute.state.value.replace("_", " ")
        rows.append(li({}, f"{dispute.account_name}, {state} ", ends))
    for paid in view.payments:
        amount = money_text(Money(paid.amount_minor, paid.currency))
        name = f"{paid.provider_payment_id} of {amount}"
        opens: list[Child] = []
        for stage, words in (("dispute", "dispute"), ("inquiry", "ask about")):
            opens.append(
                _button(
                    "/_fake/sandbox/dispute",
                    f"{words} {name}",
                    {"attempt_id": str(paid.attempt_id), "stage": stage},
                )
            )
        rows.append(li({}, f"{paid.account_name}, paid ", opens))
    return section(
        {},
        h2({}, "PSP disputes"),
        p(
            {},
            "What the buyer's bank does with a payment: it asks about it, takes its"
            " money back, and decides once we answered or did not. The newest"
            f" {PAYMENTS_SHOWN} of each; see ",
            a({"href": "/staff/disputes"}, "the Disputes staff page"),
            ".",
        ),
        ul({}, rows),
    )


def _bank_section(view: View) -> Html | None:
    if not view.bank_accounts:
        return None
    rows: list[Child] = []
    for account in view.bank_accounts:
        rows.append(
            li(
                {},
                _button(
                    "/_fake/sandbox/bank-book",
                    f"book {account.name} ({account.currency})",
                    {"bank_account_id": str(account.id)},
                ),
            )
        )
    return section(
        {},
        h2({}, "Bank"),
        p(
            {},
            "Each payout a cut makes waits at the fake bank until its day is"
            " booked. Our side reads the bank at the account's next look; see ",
            a({"href": "/staff/bank"}, "the Bank staff page"),
            ".",
        ),
        ul({}, rows),
    )


def _carrier_section(view: View) -> Html | None:
    if not view.carrier_accounts:
        return None
    options: list[Html] = [option({"value": ""}, "no fault")]
    for fault in INVOICE_FAULTS:
        options.append(option({"value": fault}, fault))
    rows: list[Child] = []
    for account in view.carrier_accounts:
        files: list[Child] = []
        if str(account.id) == view.billed_by:
            for number in view.files:
                address = f"{account.base_url}/invoices/{quote(number, safe='')}"
                files.append(li({}, a({"href": address}, f"{number}.csv")))
        rows.append(
            li(
                {},
                form(
                    {"method": "post", "action": "/_fake/sandbox/carrier-invoice"},
                    input_(
                        {
                            "type": "hidden",
                            "name": "carrier_account_id",
                            "value": str(account.id),
                        }
                    ),
                    f"{account.carrier} ",
                    select({"name": "fault", "aria-label": "invoice fault"}, options),
                    " ",
                    button({"type": "submit"}, f"bill {account.carrier}'s labels"),
                ),
                ul({}, files) if files else None,
            )
        )
    return section(
        {},
        h2({}, "Carrier invoices"),
        p(
            {},
            "The fake carrier bills every label it has not billed yet. Download"
            " its files here and upload them on ",
            a({"href": "/staff/carrier-invoices"}, "the Carrier invoices staff page"),
            ".",
        ),
        ul({}, rows),
    )


def render(view: View) -> Html:
    page = html(
        {"lang": "en"},
        head(
            {},
            meta({"charset": "utf-8"}),
            title({}, "Sandbox: the fake vendors"),
        ),
        body(
            {},
            h1({}, "Sandbox: the fake vendors"),
            p(
                {},
                "Not prod. The vendors' side: the PSP settles and refunds, the rail"
                " pays merchants, the bank books its day and the carriers bill. The"
                " worker does the rest.",
            ),
            p({"role": "status"}, strong({}, view.note)) if view.note else None,
            _settlement_section(view),
            _refund_section(view),
            _rail_section(view),
            _transfer_section(view),
            _dispute_section(view),
            _bank_section(view),
            _carrier_section(view),
            None
            if view.psp_accounts or view.bank_accounts or view.carrier_accounts
            else p({}, "No accounts: run `python -m mor.seed`."),
        ),
    )
    return document(page)


# --- handlers -------------------------------------------------------------


async def show(
    request: Request, database_url: str, open_connection: Connect
) -> Response:
    note = request.query_params.get("note")
    async with await connect(database_url, open_connection=open_connection) as conn:
        view = await read_view(
            conn,
            note,
            request.query_params.get("billed_by"),
            request.query_params.getlist("file"),
        )
    return HTMLResponse(render(view).markup)


async def _vendor_call(http: httpx2.AsyncClient, url: str, payload: object) -> str:
    try:
        response = await http.post(url, json=payload)
    except httpx2.TransportError as error:
        return f"the fake did not answer: {error!r}"
    return f"vendor answered {response.status_code}: {response.text}"


async def cut_settlement(
    request: Request,
    database_url: str,
    open_connection: Connect,
    http: httpx2.AsyncClient,
) -> Response:
    if not same_origin(request):
        return Response("cross-site POST refused", status_code=403)
    sent = await read_form(request, SettlementForm)
    if sent is None or (sent.fault and sent.fault not in CUT_FAULTS):
        return Response("bad form", status_code=400)
    if sent.bank_fault and sent.bank_fault not in BANK_FAULTS:
        return Response("bad form", status_code=400)
    async with await connect(database_url, open_connection=open_connection) as conn:
        base_url = await maybe_value(
            conn,
            "SELECT base_url FROM psp_account WHERE id = %(account)s AND kind = 'fake'",
            {"account": sent.account_id},
            str,
        )
    if base_url is None:
        return _back(f"no fake PSP account {sent.account_id}")
    faults = [sent.fault] if sent.fault else []
    bank_faults = [sent.bank_fault] if sent.bank_fault else []
    return _back(
        await _vendor_call(
            http,
            f"{base_url}/settlements",
            {"faults": faults, "bank_faults": bank_faults},
        )
    )


async def end_refund(
    request: Request,
    database_url: str,
    open_connection: Connect,
    http: httpx2.AsyncClient,
) -> Response:
    if not same_origin(request):
        return Response("cross-site POST refused", status_code=403)
    sent = await read_form(request, RefundForm)
    if sent is None:
        return Response("bad form", status_code=400)
    async with await connect(database_url, open_connection=open_connection) as conn:
        base_url = await maybe_value(
            conn,
            "SELECT base_url FROM psp_account WHERE id = %(account)s AND kind = 'fake'",
            {"account": sent.account_id},
            str,
        )
    if base_url is None:
        return _back(f"no fake PSP account {sent.account_id}")
    refund = quote(sent.provider_refund_id, safe="")
    return _back(
        await _vendor_call(
            http, f"{base_url}/refunds/{refund}/release", {"outcome": sent.outcome}
        )
    )


async def end_transfer(
    request: Request,
    database_url: str,
    open_connection: Connect,
    http: httpx2.AsyncClient,
) -> Response:
    if not same_origin(request):
        return Response("cross-site POST refused", status_code=403)
    sent = await read_form(request, TransferForm)
    if sent is None:
        return Response("bad form", status_code=400)
    base_url = await _fake_rail(database_url, open_connection, sent.account_id)
    if base_url is None:
        return _back(f"no fake rail account {sent.account_id}")
    transfer = quote(sent.provider_transfer_id, safe="")
    return _back(
        await _vendor_call(
            http,
            f"{base_url}/transfers/{transfer}/release",
            {"outcome": sent.outcome},
        )
    )


async def _fake_rail(
    database_url: str, open_connection: Connect, account_id: RailAccountId
) -> str | None:
    """Its address."""
    async with await connect(database_url, open_connection=open_connection) as conn:
        return await maybe_value(
            conn,
            "SELECT base_url FROM rail_account"
            " WHERE id = %(account)s AND kind = 'fake'",
            {"account": account_id},
            str,
        )


async def top_up(
    request: Request,
    database_url: str,
    open_connection: Connect,
    http: httpx2.AsyncClient,
) -> Response:
    if not same_origin(request):
        return Response("cross-site POST refused", status_code=403)
    sent = await read_form(request, TopUpForm)
    if sent is None:
        return Response("bad form", status_code=400)
    base_url = await _fake_rail(database_url, open_connection, sent.account_id)
    if base_url is None:
        return _back(f"no fake rail account {sent.account_id}")
    money = {"amount": sent.amount, "currency": sent.currency.value}
    return _back(await _vendor_call(http, f"{base_url}/top-up", money))


async def settle_conversions(
    request: Request,
    database_url: str,
    open_connection: Connect,
    http: httpx2.AsyncClient,
) -> Response:
    if not same_origin(request):
        return Response("cross-site POST refused", status_code=403)
    sent = await read_form(request, SettleForm)
    if sent is None:
        return Response("bad form", status_code=400)
    base_url = await _fake_rail(database_url, open_connection, sent.account_id)
    if base_url is None:
        return _back(f"no fake rail account {sent.account_id}")
    return _back(await _vendor_call(http, f"{base_url}/conversions/settle", {}))


@dataclass(frozen=True, kw_only=True)
class _AtTheFake:
    base_url: str
    theirs: str  # the PSP's id of it
    amount_minor: int


async def open_dispute(
    request: Request,
    database_url: str,
    open_connection: Connect,
    http: httpx2.AsyncClient,
) -> Response:
    if not same_origin(request):
        return Response("cross-site POST refused", status_code=403)
    sent = await read_form(request, DisputeForm)
    if sent is None:
        return Response("bad form", status_code=400)
    async with await connect(database_url, open_connection=open_connection) as conn:
        paid = await fetch_one(
            conn,
            """
            SELECT a.base_url, p.provider_payment_id AS theirs, p.amount_minor
            FROM payment_attempt p JOIN psp_account a ON a.id = p.psp_account_id
            WHERE p.id = %(attempt)s AND a.kind = 'fake'
              AND p.provider_payment_id IS NOT NULL
            """,
            {"attempt": sent.attempt_id},
            _AtTheFake,
        )
    if paid is None:
        return _back(f"no payment {sent.attempt_id} at a fake PSP")
    return _back(
        await _vendor_call(
            http,
            f"{paid.base_url}/payments/{quote(paid.theirs, safe='')}/dispute",
            {
                "amount_minor": paid.amount_minor,
                "reason": "product_not_received",
                "stage": sent.stage,
            },
        )
    )


async def end_dispute(
    request: Request,
    database_url: str,
    open_connection: Connect,
    http: httpx2.AsyncClient,
) -> Response:
    if not same_origin(request):
        return Response("cross-site POST refused", status_code=403)
    sent = await read_form(request, DisputeEndForm)
    if sent is None:
        return Response("bad form", status_code=400)
    async with await connect(database_url, open_connection=open_connection) as conn:
        dispute = await fetch_one(
            conn,
            """
            SELECT a.base_url, d.provider_dispute_id AS theirs, d.amount_minor
            FROM dispute d JOIN psp_account a ON a.id = d.psp_account_id
            WHERE d.id = %(dispute)s AND a.kind = 'fake'
            """,
            {"dispute": sent.dispute_id},
            _AtTheFake,
        )
    if dispute is None:
        return _back(f"no dispute {sent.dispute_id} at a fake PSP")
    return _back(
        await _vendor_call(
            http,
            f"{dispute.base_url}/disputes/{quote(dispute.theirs, safe='')}/release",
            {"outcome": sent.outcome},
        )
    )


async def book_at_bank(
    request: Request,
    database_url: str,
    open_connection: Connect,
    http: httpx2.AsyncClient,
) -> Response:
    if not same_origin(request):
        return Response("cross-site POST refused", status_code=403)
    sent = await read_form(request, BankForm)
    if sent is None:
        return Response("bad form", status_code=400)
    async with await connect(database_url, open_connection=open_connection) as conn:
        base_url = await maybe_value(
            conn,
            "SELECT base_url FROM bank_account"
            " WHERE id = %(account)s AND kind = 'fake'",
            {"account": sent.bank_account_id},
            str,
        )
    if base_url is None:
        return _back(f"no fake bank account {sent.bank_account_id}")
    return _back(await _vendor_call(http, f"{base_url}/book", {}))


async def cut_carrier_invoice(
    request: Request,
    database_url: str,
    open_connection: Connect,
    http: httpx2.AsyncClient,
) -> Response:
    if not same_origin(request):
        return Response("cross-site POST refused", status_code=403)
    sent = await read_form(request, CarrierInvoiceForm)
    if sent is None or (sent.fault and sent.fault not in INVOICE_FAULTS):
        return Response("bad form", status_code=400)
    async with await connect(database_url, open_connection=open_connection) as conn:
        base_url = await maybe_value(
            conn,
            "SELECT base_url FROM carrier_account"
            " WHERE id = %(account)s AND kind = 'fake'",
            {"account": sent.carrier_account_id},
            str,
        )
    if base_url is None:
        return _back(f"no fake carrier account {sent.carrier_account_id}")
    faults = [sent.fault] if sent.fault else []
    try:
        answer = await http.post(f"{base_url}/invoices", json={"faults": faults})
    except httpx2.TransportError as error:
        return _back(f"the fake did not answer: {error!r}")
    if answer.status_code != 201:
        return _back(f"vendor answered {answer.status_code}: {answer.text}")
    cut = msgspec.json.decode(answer.content, type=CutAnswer)
    files: list[str] = []
    for bill in cut.invoices:
        files.append(bill.number)
    query = urlencode(
        {
            "note": f"{len(files)} billed: download the files below",
            "billed_by": str(sent.carrier_account_id),
            "file": files,
        },
        doseq=True,
    )
    return RedirectResponse(f"{PAGE}?{query}", status_code=303)

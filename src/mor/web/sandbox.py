"""The test setup's page: the vendors' side of what a person tries by hand
(docs/design-test-setup.md §4). Never part of the prod app.

    GET  /_fake/                     every fake PSP and bank account
    POST /_fake/sandbox/settlement   PSP side: cut a settlement, maybe with
                                     a fault, and a bank fault for its
                                     credit (docs/design-payments.md §7)
    POST /_fake/sandbox/bank-book    bank side: book what is pending

Forms are plain POSTs answered with a redirect back to the page, which
carries a short note on what happened. The buttons call the fake's own API
over HTTP, as the fuzzer does; nothing here writes the fake's tables.
"""

from dataclasses import dataclass
from urllib.parse import urlencode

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
from postgresql_kit.rows import maybe_value
from psycopg.rows import class_row
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response

from mor.db.connect import Connection, connect
from mor.dev_vendors.bank import BANK_FAULTS
from mor.dev_vendors.psp import CUT_FAULTS
from mor.ids import BankAccountId, PspAccountId
from mor.money.currency import Currency
from mor.psp.port import SettlementMode
from mor.web.forms import read_form, same_origin


PAGE = "/_fake/"


# --- forms, decoded at the edge -------------------------------------------


class SettlementForm(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    account_id: PspAccountId
    fault: str = ""
    bank_fault: str = ""


class BankForm(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    bank_account_id: BankAccountId


def _back(note: str) -> Response:
    return RedirectResponse(f"{PAGE}?{urlencode({'note': note})}", status_code=303)


# --- what the page shows ----------------------------------------------------


@dataclass(frozen=True)
class PspRow:
    id: PspAccountId
    name: str
    settlement_mode: SettlementMode


@dataclass(frozen=True)
class BankRow:
    id: BankAccountId
    name: str
    currency: Currency


@dataclass(frozen=True, kw_only=True)
class View:
    psp_accounts: list[PspRow]
    bank_accounts: list[BankRow]
    note: str | None


async def read_view(conn: Connection, note: str | None) -> View:
    async with conn.cursor(row_factory=class_row(PspRow)) as cur:
        await cur.execute(
            "SELECT id, name, settlement_mode"
            " FROM psp_account WHERE kind = 'fake'"
            ' ORDER BY name COLLATE "und-x-icu"'
        )
        psp_accounts = await cur.fetchall()
    async with conn.cursor(row_factory=class_row(BankRow)) as cur:
        await cur.execute(
            "SELECT id, name, currency"
            " FROM bank_account WHERE kind = 'fake'"
            ' ORDER BY name COLLATE "und-x-icu"'
        )
        bank_accounts = await cur.fetchall()
    return View(
        psp_accounts=psp_accounts,
        bank_accounts=bank_accounts,
        note=note,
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
                "Not prod. The vendors' side: the PSP settles and the bank books"
                " its day. The worker does the rest.",
            ),
            p({"role": "status"}, strong({}, view.note)) if view.note else None,
            _settlement_section(view),
            _bank_section(view),
            None
            if view.psp_accounts or view.bank_accounts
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
        view = await read_view(conn, note)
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

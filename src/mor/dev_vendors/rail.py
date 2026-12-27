"""The fake payout rail: holds our money, converts it, sends it to a merchant's bank
account and says later what became of it (docs/design-payouts.md §8).

A made-up payout API, with rail-side accounts as a path segment
(`A` = /_fake/rail/{account}):

    POST A/setup                 {"keyed", "webhook_url"?, "webhook_secret"?,
                                  "settles_later"?}
    POST A/banks                 {"currency", "bank_account"}: the fake bank account
                                 that shows what is sold, bought, sent and sent back in
                                 this currency, but no top-up
    POST A/bank-fault            {"fault"}: what the bank gets wrong about the next one
    POST A/top-up                {"amount", "currency"}: money of ours arrives
    GET  A/balances              {"balances": [{"amount", "currency"}]}
    POST A/conversions           {"reference", "sell_currency", "buy_currency",
                                  "sell_amount" or "buy_amount"}, Idempotency-Key, as a
                                  transfer's; its rate is a made-up one less 1%
         201 {"conversion"}      settled, or pending on an account that settles later:
                                 what is sold leaves at once, what is bought comes then
         422 {"error": "insufficient_funds" | "amount_too_small"}
    GET  A/conversions?reference=… {"conversions": [...]}, oldest first (lookup)
    POST A/conversions/settle    {} what every pending one bought arrives
    POST A/transfers             {"reference", "amount", "currency", "method", "holder",
                                  "bank", "account_number"}, Idempotency-Key
         on a keyed account a key seen before replays the transfer; on one without, a
         transfer sent twice is made twice
         201 {"transfer"}        pending
         422 {"error": "account_refused" (scripted) | "insufficient_funds"}; no transfer
                                 was made
    GET  A/transfers?reference=… {"transfers": [...]}, oldest first (lookup)
    GET  A/transfers/{id}        {"transfer", "events": [...]} (poll)
    POST A/transfers/{id}/release {"outcome": paid|failed|returned,
                                  "push"?: once|twice|bad_signature}
                                 what the merchant's bank says: a pending one is paid or
                                 fails, and a paid one's money may come back: we hold
                                 what did not arrive again
         409 {"error": "not_possible"}
    POST A/events/redeliver      {} every event again, newest first
    POST /_fake/rail/fault       {"account", "fault"}: what the next transfer or
                                  conversion meets; `account_refused`: a transfer

A webhook is {"events": [event]}, signed HMAC-SHA256 in `Rail-Signature`. Amounts are
decimal strings in major units. An account number is never kept, only its last four
digits. `rail_fake_transfer` counts what left, by reference and by key.
"""

import hashlib
import hmac
import math
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from fractions import Fraction
from types import MappingProxyType
from typing import Annotated, Literal

import httpx2
import msgspec
from postgresql_kit.connection import Connect, transaction
from postgresql_kit.rows import (
    fetch_all,
    fetch_one,
    has_row,
    maybe_value,
    one_row,
    one_value,
)
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import Route

from mor.dev_vendors.answers import json_answer
from mor.dev_vendors.bank import (
    RailBankFault,
    RailMovement,
    iso_exponent,
    move_rail_money,
)
from mor.dev_vendors.connection import FakeConnection
from mor.dev_vendors.hang import Hang
from mor.ids import RailConversionId, RailEventId, RailTransferId


type Status = Literal["pending", "paid", "failed", "returned"]
type Outcome = Literal["paid", "failed", "returned"]
type Fault = Literal[
    "fail_500", "fail_500_after_work", "timeout_after_work", "account_refused"
]
type PushHow = Literal["once", "twice", "bad_signature"]

SIGNATURE_HEADER = "Rail-Signature"
NOT_ARRIVED = "beneficiary_account_closed"
SENT_BACK = "returned_by_the_beneficiary_bank"
type AmountText = Annotated[str, msgspec.Meta(pattern=r"^[0-9]+(\.[0-9]+)?$")]

# The fake's own tables: the currencies it shows without decimals, and made-up units per
# US dollar.
ZERO_DECIMAL = frozenset({"VND", "IDR", "JPY", "KRW"})
PER_USD: Mapping[str, str] = MappingProxyType(
    {
        "USD": "1",
        "VND": "25600",
        "IDR": "16000",
        "SGD": "1.28",
        "MYR": "4.1",
        "THB": "32",
        "PHP": "58",
        "EUR": "0.9",
        "GBP": "0.75",
        "AUD": "1.5",
        "NZD": "1.7",
        "CAD": "1.38",
        "CHF": "0.8",
        "JPY": "150",
        "KRW": "1400",
    }
)
MARKUP_BPS = 100
RATE_DIGITS = 12


class SetupBody(msgspec.Struct, frozen=True, forbid_unknown_fields=True, kw_only=True):
    keyed: bool
    webhook_url: str | None = None
    webhook_secret: str = ""
    settles_later: bool = False


class TransferBody(
    msgspec.Struct, frozen=True, forbid_unknown_fields=True, kw_only=True
):
    reference: str
    amount: AmountText
    currency: str
    method: Literal["local_transfer", "swift"]
    holder: Annotated[str, msgspec.Meta(min_length=1)]
    bank: Annotated[str, msgspec.Meta(min_length=1)]
    account_number: Annotated[str, msgspec.Meta(min_length=1)]


class BankBody(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    currency: str
    bank_account: str


class BankFaultBody(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    fault: RailBankFault


class TopUpBody(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    amount: AmountText
    currency: str


class ConversionBody(
    msgspec.Struct, frozen=True, forbid_unknown_fields=True, kw_only=True
):
    reference: str
    sell_currency: str
    buy_currency: str
    sell_amount: AmountText | None = None
    buy_amount: AmountText | None = None


class ReleaseBody(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    outcome: Outcome
    push: PushHow = "once"


class FaultBody(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    account: str
    fault: Fault


class Transfer(msgspec.Struct, frozen=True, forbid_unknown_fields=True, kw_only=True):
    id: RailTransferId
    reference: str
    amount: str
    currency: str
    status: str
    failure: str | None


class Event(msgspec.Struct, frozen=True, forbid_unknown_fields=True, kw_only=True):
    id: RailEventId
    transfer_id: RailTransferId
    reference: str
    kind: str
    amount: str
    currency: str
    failure: str | None
    occurred_at: datetime


class Balance(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    amount: str
    currency: str


class Conversion(msgspec.Struct, frozen=True, forbid_unknown_fields=True, kw_only=True):
    id: RailConversionId
    reference: str
    sell_amount: str
    sell_currency: str
    buy_amount: str
    buy_currency: str
    rate: str  # units bought per unit sold
    status: Literal["pending", "settled"]
    created_at: datetime


class BalancesAnswer(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    balances: list[Balance]


class ConversionAnswer(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    conversion: Conversion


class ConversionsAnswer(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    conversions: list[Conversion]


class TransferAnswer(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    transfer: Transfer


class TransfersAnswer(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    transfers: list[Transfer]


class PollAnswer(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    transfer: Transfer
    events: list[Event]


class Webhook(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    events: list[Event]


class RedeliverAnswer(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    redelivered: int


class ErrorAnswer(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    error: str


def _error(status: int, code: str) -> Response:
    return json_answer(ErrorAnswer(code), status)


def _exponent(currency: str) -> int:
    return 0 if currency in ZERO_DECIMAL else 2


def _minor(text: str, currency: str) -> int | None:
    """None: more decimals than it has."""
    whole, _, part = text.partition(".")
    places = _exponent(currency)
    if len(part) > places:
        return None
    return int(whole + part.ljust(places, "0"))


def _major(amount_minor: int, currency: str) -> str:
    places = _exponent(currency)
    whole, part = divmod(amount_minor, 10**places)
    return f"{whole}.{part:0{places}d}" if places else str(whole)


def sign(secret: str, payload: bytes) -> str:
    """HMAC-SHA256 over the raw body, hex."""
    return hmac.new(secret.encode("utf-8"), payload, hashlib.sha256).hexdigest()


# --- its rows ------------------------------------------------------------------------


@dataclass(frozen=True, kw_only=True)
class _Account:
    name: str
    keyed: bool
    webhook_url: str | None
    webhook_secret: str
    settles_later: bool


@dataclass(frozen=True, kw_only=True)
class _TransferRow:
    id: RailTransferId
    reference: str
    amount: str
    currency: str
    status: str
    failure: str | None


@dataclass(frozen=True, kw_only=True)
class _EventRow:
    id: RailEventId
    transfer_id: RailTransferId
    reference: str
    kind: str
    amount: str
    currency: str
    failure: str | None
    occurred_at: datetime


TRANSFER_COLUMNS = "id, reference, amount, currency, status::text AS status, failure"


def _transfer(row: _TransferRow) -> Transfer:
    return Transfer(
        id=row.id,
        reference=row.reference,
        amount=row.amount,
        currency=row.currency,
        status=row.status,
        failure=row.failure,
    )


def _event(row: _EventRow) -> Event:
    return Event(
        id=row.id,
        transfer_id=row.transfer_id,
        reference=row.reference,
        kind=row.kind,
        amount=row.amount,
        currency=row.currency,
        failure=row.failure,
        occurred_at=row.occurred_at,
    )


async def _lock_account(conn: FakeConnection, name: str) -> _Account | None:
    """Two calls with one key are taken one after the other."""
    return await fetch_one(
        conn,
        "SELECT name, keyed, webhook_url, webhook_secret, settles_later"
        " FROM rail_fake_account WHERE name = %(name)s FOR UPDATE",
        {"name": name},
        _Account,
    )


async def _new_id(conn: FakeConnection, prefix: str) -> str:
    number = await one_value(conn, "SELECT nextval('fake_id')", {}, int)
    return f"{prefix}_{number:012d}"


async def _events_of(conn: FakeConnection, transfer_id: RailTransferId) -> list[Event]:
    rows = await fetch_all(
        conn,
        """
        SELECT v.id, v.transfer_id, t.reference, v.kind::text AS kind,
               t.amount, t.currency, v.failure, v.occurred_at
        FROM rail_fake_event v JOIN rail_fake_transfer t ON t.id = v.transfer_id
        WHERE v.transfer_id = %(transfer)s ORDER BY v.seq
        """,
        {"transfer": transfer_id},
        _EventRow,
    )
    events: list[Event] = []
    for row in rows:
        events.append(_event(row))
    return events


# --- what we call --------------------------------------------------------------------


async def handle_setup(
    request: Request, database_url: str, open_connection: Connect
) -> Response:
    try:
        asked = msgspec.json.decode(await request.body(), type=SetupBody)
    except msgspec.DecodeError:
        return _error(400, "invalid_body")
    async with await open_connection(database_url) as conn, transaction(conn):
        await conn.execute(
            """
            INSERT INTO rail_fake_account
              (name, keyed, webhook_url, webhook_secret, settles_later)
            VALUES (%(name)s, %(keyed)s, %(url)s, %(secret)s, %(settles_later)s)
            ON CONFLICT (name) DO UPDATE
            SET keyed = excluded.keyed, webhook_url = excluded.webhook_url,
                webhook_secret = excluded.webhook_secret,
                settles_later = excluded.settles_later
            """,
            {
                "name": request.path_params["account"],
                "keyed": asked.keyed,
                "url": asked.webhook_url,
                "secret": asked.webhook_secret,
                "settles_later": asked.settles_later,
            },
        )
    return Response(status_code=204)


# --- the money it holds --------------------------------------------------------------


async def _add(
    conn: FakeConnection, account: str, currency: str, amount_minor: int
) -> None:
    await conn.execute(
        """
        INSERT INTO rail_fake_balance (account, currency, amount_minor)
        VALUES (%(account)s, %(currency)s, %(amount)s)
        ON CONFLICT (account, currency) DO UPDATE
        SET amount_minor = rail_fake_balance.amount_minor + excluded.amount_minor
        """,
        {"account": account, "currency": currency, "amount": amount_minor},
    )


async def _take(
    conn: FakeConnection, account: str, currency: str, amount_minor: int
) -> bool:
    """Under the account's lock. False: it holds less."""
    return await has_row(
        conn,
        """
        UPDATE rail_fake_balance SET amount_minor = amount_minor - %(amount)s
        WHERE account = %(account)s AND currency = %(currency)s
          AND amount_minor >= %(amount)s
        RETURNING currency
        """,
        {"account": account, "currency": currency, "amount": amount_minor},
    )


async def handle_bank(
    request: Request, database_url: str, open_connection: Connect
) -> Response:
    try:
        asked = msgspec.json.decode(await request.body(), type=BankBody)
    except msgspec.DecodeError:
        return _error(400, "invalid_body")
    async with await open_connection(database_url) as conn, transaction(conn):
        known = await has_row(
            conn,
            "SELECT 1 FROM bank_fake_account"
            " WHERE name = %(bank)s AND currency = %(currency)s",
            {"bank": asked.bank_account, "currency": asked.currency},
        )
        account = await _lock_account(conn, request.path_params["account"])
        if account is None or not known:
            return _error(404, "unknown_account")
        await conn.execute(
            """
            INSERT INTO rail_fake_bank (account, currency, bank_account)
            VALUES (%(account)s, %(currency)s, %(bank)s)
            ON CONFLICT (account, currency)
            DO UPDATE SET bank_account = excluded.bank_account
            """,
            {
                "account": account.name,
                "currency": asked.currency,
                "bank": asked.bank_account,
            },
        )
    return Response(status_code=204)


async def handle_bank_fault(
    request: Request, database_url: str, open_connection: Connect
) -> Response:
    try:
        asked = msgspec.json.decode(await request.body(), type=BankFaultBody)
    except msgspec.DecodeError:
        return _error(400, "invalid_body")
    async with await open_connection(database_url) as conn, transaction(conn):
        account = await _lock_account(conn, request.path_params["account"])
        if account is None:
            return _error(404, "unknown_account")
        await conn.execute(
            """
            INSERT INTO rail_fake_bank_fault (account, fault)
            VALUES (%(account)s, %(fault)s)
            ON CONFLICT (account) DO UPDATE SET fault = excluded.fault
            """,
            {"account": account.name, "fault": asked.fault},
        )
    return Response(status_code=204)


async def _show_at_bank(
    conn: FakeConnection,
    account: str,
    movement: RailMovement,
    currency: str,
    amount_minor: int,
    reference: str,
    rail_id: RailTransferId | RailConversionId,
) -> None:
    """Under the account's lock. `amount_minor`: signed. Nothing where no bank account
    was named for the currency."""
    bank_account = await maybe_value(
        conn,
        "SELECT bank_account FROM rail_fake_bank"
        " WHERE account = %(account)s AND currency = %(currency)s",
        {"account": account, "currency": currency},
        str,
    )
    if bank_account is None:
        return
    scripted = await maybe_value(
        conn,
        "DELETE FROM rail_fake_bank_fault WHERE account = %(account)s RETURNING fault",
        {"account": account},
        str,
    )
    fault = None
    if scripted is not None:
        fault = msgspec.convert(scripted, RailBankFault)
    # The bank's exponents are ISO 4217's, ours of IDR is not.
    in_bank_units = amount_minor * 10 ** (iso_exponent(currency) - _exponent(currency))
    await move_rail_money(
        conn, bank_account, movement, in_bank_units, reference, str(rail_id), fault
    )


async def handle_top_up(
    request: Request, database_url: str, open_connection: Connect
) -> Response:
    try:
        asked = msgspec.json.decode(await request.body(), type=TopUpBody)
    except msgspec.DecodeError:
        return _error(400, "invalid_body")
    amount_minor = _minor(asked.amount, asked.currency)
    if amount_minor is None or asked.currency not in PER_USD:
        return _error(400, "invalid_amount")
    async with await open_connection(database_url) as conn, transaction(conn):
        account = await _lock_account(conn, request.path_params["account"])
        if account is None:
            return _error(404, "unknown_account")
        await _add(conn, account.name, asked.currency, amount_minor)
    return Response(status_code=204)


@dataclass(frozen=True)
class _BalanceRow:
    currency: str
    amount_minor: int


async def handle_balances(
    request: Request, database_url: str, open_connection: Connect
) -> Response:
    async with await open_connection(database_url) as conn:
        rows = await fetch_all(
            conn,
            "SELECT currency, amount_minor FROM rail_fake_balance"
            " WHERE account = %(account)s ORDER BY currency",
            {"account": request.path_params["account"]},
            _BalanceRow,
        )
    balances: list[Balance] = []
    for row in rows:
        balances.append(Balance(_major(row.amount_minor, row.currency), row.currency))
    return json_answer(BalancesAnswer(balances))


@dataclass(frozen=True, kw_only=True)
class _ConversionRow:
    id: RailConversionId
    reference: str
    sell_currency: str
    sold_minor: int
    buy_currency: str
    bought_minor: int
    rate: str
    settled: bool
    created_at: datetime


CONVERSION_COLUMNS = (
    "id, reference, sell_currency, sold_minor, buy_currency, bought_minor, rate,"
    " settled, created_at"
)


def _conversion(row: _ConversionRow) -> Conversion:
    return Conversion(
        id=row.id,
        reference=row.reference,
        sell_amount=_major(row.sold_minor, row.sell_currency),
        sell_currency=row.sell_currency,
        buy_amount=_major(row.bought_minor, row.buy_currency),
        buy_currency=row.buy_currency,
        rate=row.rate,
        status="settled" if row.settled else "pending",
        created_at=row.created_at,
    )


@dataclass(frozen=True, kw_only=True)
class _Deal:
    sold_minor: int
    bought_minor: int
    rate: str


def _deal(asked: ConversionBody) -> _Deal | None:
    """At the made-up rate less the markup, rounded the rail's way. None: a body that
    asks for no one amount."""
    if (asked.sell_amount is None) == (asked.buy_amount is None):
        return None
    if asked.sell_currency not in PER_USD or asked.buy_currency not in PER_USD:
        return None
    market = Fraction(PER_USD[asked.buy_currency]) / Fraction(
        PER_USD[asked.sell_currency]
    )
    digits = math.floor(market * (10_000 - MARKUP_BPS) * 10**RATE_DIGITS / 10_000)
    whole, part = divmod(digits, 10**RATE_DIGITS)
    text = f"{whole}.{part:0{RATE_DIGITS}d}"
    rate = Fraction(text) * Fraction(
        10 ** _exponent(asked.buy_currency), 10 ** _exponent(asked.sell_currency)
    )
    if asked.sell_amount is not None:
        sold = _minor(asked.sell_amount, asked.sell_currency)
        if sold is None:
            return None
        return _Deal(sold_minor=sold, bought_minor=math.floor(sold * rate), rate=text)
    assert asked.buy_amount is not None, "one of the two is given"
    bought = _minor(asked.buy_amount, asked.buy_currency)
    if bought is None:
        return None
    return _Deal(sold_minor=math.ceil(bought / rate), bought_minor=bought, rate=text)


async def _make_conversion(
    conn: FakeConnection,
    account: _Account,
    asked: ConversionBody,
    deal: _Deal,
    key: str,
    now: datetime,
) -> _ConversionRow:
    return await one_row(
        conn,
        f"""
        INSERT INTO rail_fake_conversion
          (id, account, reference, sent_key, sell_currency, sold_minor, buy_currency,
           bought_minor, rate, settled, created_at)
        VALUES (%(id)s, %(account)s, %(reference)s, %(key)s, %(sell)s, %(sold)s,
                %(buy)s, %(bought)s, %(rate)s, %(settled)s, %(now)s)
        RETURNING {CONVERSION_COLUMNS}
        """,
        {
            "id": await _new_id(conn, "cnv"),
            "account": account.name,
            "reference": asked.reference,
            "key": key,
            "sell": asked.sell_currency,
            "sold": deal.sold_minor,
            "buy": asked.buy_currency,
            "bought": deal.bought_minor,
            "rate": deal.rate,
            "settled": not account.settles_later,
            "now": now,
        },
        _ConversionRow,
    )


async def _show_sold(
    conn: FakeConnection, account: _Account, made: _ConversionRow
) -> None:
    await _show_at_bank(
        conn,
        account.name,
        "FX",
        made.sell_currency,
        -made.sold_minor,
        made.reference,
        made.id,
    )


async def _show_bought(
    conn: FakeConnection, account: _Account, made: _ConversionRow
) -> None:
    await _show_at_bank(
        conn,
        account.name,
        "FX",
        made.buy_currency,
        made.bought_minor,
        made.reference,
        made.id,
    )


async def handle_convert(
    request: Request,
    database_url: str,
    open_connection: Connect,
    clock: Callable[[], datetime],
    hang: Hang,
) -> Response:
    try:
        asked = msgspec.json.decode(await request.body(), type=ConversionBody)
    except msgspec.DecodeError:
        return _error(400, "invalid_body")
    key = request.headers.get("idempotency-key", "")
    deal = _deal(asked)
    if key == "" or deal is None:
        return _error(400, "invalid_body")
    async with await open_connection(database_url) as conn, transaction(conn):
        account = await _lock_account(conn, request.path_params["account"])
        if account is None:
            return _error(404, "unknown_account")
        fault = await maybe_value(
            conn,
            "DELETE FROM rail_fake_scripted WHERE account = %(account)s"
            " AND fault <> 'account_refused' RETURNING fault::text",
            {"account": account.name},
            str,
        )
        if fault == "fail_500":
            return _error(500, "internal_error")
        before: _ConversionRow | None = None
        if account.keyed:
            before = await fetch_one(
                conn,
                f"SELECT {CONVERSION_COLUMNS} FROM rail_fake_conversion"
                " WHERE account = %(account)s AND sent_key = %(key)s"
                " ORDER BY id LIMIT 1",
                {"account": account.name, "key": key},
                _ConversionRow,
            )
        if before is None:
            if deal.sold_minor == 0 or deal.bought_minor == 0:
                return _error(422, "amount_too_small")
            if not await _take(
                conn, account.name, asked.sell_currency, deal.sold_minor
            ):
                return _error(422, "insufficient_funds")
            if not account.settles_later:
                await _add(conn, account.name, asked.buy_currency, deal.bought_minor)
        made = before
        if made is None:
            made = await _make_conversion(conn, account, asked, deal, key, clock())
            await _show_sold(conn, account, made)
            if made.settled:
                await _show_bought(conn, account, made)
    if fault == "fail_500_after_work":
        return _error(500, "internal_error")
    if fault == "timeout_after_work":
        await hang()
    return json_answer(ConversionAnswer(_conversion(made)), 201)


async def handle_find_conversions(
    request: Request, database_url: str, open_connection: Connect
) -> Response:
    async with await open_connection(database_url) as conn:
        rows = await fetch_all(
            conn,
            f"SELECT {CONVERSION_COLUMNS} FROM rail_fake_conversion"
            " WHERE account = %(account)s AND reference = %(reference)s ORDER BY id",
            {
                "account": request.path_params["account"],
                "reference": request.query_params.get("reference", ""),
            },
            _ConversionRow,
        )
    conversions: list[Conversion] = []
    for row in rows:
        conversions.append(_conversion(row))
    return json_answer(ConversionsAnswer(conversions))


async def handle_settle(
    request: Request, database_url: str, open_connection: Connect
) -> Response:
    async with await open_connection(database_url) as conn, transaction(conn):
        account = await _lock_account(conn, request.path_params["account"])
        if account is None:
            return _error(404, "unknown_account")
        waiting = await fetch_all(
            conn,
            f"SELECT {CONVERSION_COLUMNS} FROM rail_fake_conversion"
            " WHERE account = %(account)s AND NOT settled ORDER BY id",
            {"account": account.name},
            _ConversionRow,
        )
        for row in waiting:
            await _add(conn, account.name, row.buy_currency, row.bought_minor)
            await _show_bought(conn, account, row)
            await conn.execute(
                "UPDATE rail_fake_conversion SET settled = true WHERE id = %(id)s",
                {"id": row.id},
            )
    return Response(status_code=204)


# --- its transfers -------------------------------------------------------------------


async def _make_transfer(
    conn: FakeConnection,
    account: _Account,
    asked: TransferBody,
    key: str,
    now: datetime,
) -> _TransferRow:
    return await one_row(
        conn,
        f"""
        INSERT INTO rail_fake_transfer
          (id, account, reference, sent_key, amount, currency, holder, bank, last_four,
           status, created_at)
        VALUES (%(id)s, %(account)s, %(reference)s, %(key)s, %(amount)s, %(currency)s,
                %(holder)s, %(bank)s, %(last_four)s, 'pending', %(now)s)
        RETURNING {TRANSFER_COLUMNS}
        """,
        {
            "id": await _new_id(conn, "trf"),
            "account": account.name,
            "reference": asked.reference,
            "key": key,
            "amount": asked.amount,
            "currency": asked.currency,
            "holder": asked.holder,
            "bank": asked.bank,
            "last_four": asked.account_number[-4:],
            "now": now,
        },
        _TransferRow,
    )


async def handle_create(
    request: Request,
    database_url: str,
    open_connection: Connect,
    clock: Callable[[], datetime],
    hang: Hang,
) -> Response:
    try:
        asked = msgspec.json.decode(await request.body(), type=TransferBody)
    except msgspec.DecodeError:
        return _error(400, "invalid_body")
    key = request.headers.get("idempotency-key", "")
    if key == "":
        return _error(400, "no_key")
    async with await open_connection(database_url) as conn, transaction(conn):
        account = await _lock_account(conn, request.path_params["account"])
        if account is None:
            return _error(404, "unknown_account")
        fault = await maybe_value(
            conn,
            "DELETE FROM rail_fake_scripted WHERE account = %(account)s"
            " RETURNING fault::text",
            {"account": account.name},
            str,
        )
        if fault == "fail_500":
            return _error(500, "internal_error")
        before: _TransferRow | None = None
        if account.keyed:
            before = await fetch_one(
                conn,
                f"SELECT {TRANSFER_COLUMNS} FROM rail_fake_transfer"
                " WHERE account = %(account)s AND sent_key = %(key)s"
                " ORDER BY id LIMIT 1",
                {"account": account.name, "key": key},
                _TransferRow,
            )
        if before is None and fault == "account_refused":
            return _error(422, "account_refused")
        made = before
        if made is None:
            leaves = _minor(asked.amount, asked.currency)
            if leaves is None:
                return _error(400, "invalid_amount")
            if not await _take(conn, account.name, asked.currency, leaves):
                return _error(422, "insufficient_funds")
            made = await _make_transfer(conn, account, asked, key, clock())
            await _show_at_bank(
                conn,
                account.name,
                "TRANSFER",
                made.currency,
                -leaves,
                made.reference,
                made.id,
            )
    if fault == "fail_500_after_work":
        return _error(500, "internal_error")
    if fault == "timeout_after_work":
        await hang()
    return json_answer(TransferAnswer(_transfer(made)), 201)


async def handle_find(
    request: Request, database_url: str, open_connection: Connect
) -> Response:
    async with await open_connection(database_url) as conn:
        rows = await fetch_all(
            conn,
            f"SELECT {TRANSFER_COLUMNS} FROM rail_fake_transfer"
            " WHERE account = %(account)s AND reference = %(reference)s ORDER BY id",
            {
                "account": request.path_params["account"],
                "reference": request.query_params.get("reference", ""),
            },
            _TransferRow,
        )
    transfers: list[Transfer] = []
    for row in rows:
        transfers.append(_transfer(row))
    return json_answer(TransfersAnswer(transfers))


async def handle_get(
    request: Request, database_url: str, open_connection: Connect
) -> Response:
    async with await open_connection(database_url) as conn:
        row = await fetch_one(
            conn,
            f"SELECT {TRANSFER_COLUMNS} FROM rail_fake_transfer"
            " WHERE account = %(account)s AND id = %(id)s",
            {
                "account": request.path_params["account"],
                "id": request.path_params["transfer_id"],
            },
            _TransferRow,
        )
        if row is None:
            return _error(404, "unknown_transfer")
        events = await _events_of(conn, row.id)
    return json_answer(PollAnswer(_transfer(row), events))


# --- the vendor's side ---------------------------------------------------------------


async def _push(
    account: _Account, event: Event, how: PushHow, outgoing: httpx2.AsyncClient
) -> bool:
    """Outside any transaction, so no lock is held while our app answers. Whether our
    app took it."""
    if account.webhook_url is None:
        return False
    payload = msgspec.json.encode(Webhook([event]))
    signature = sign(account.webhook_secret, payload)
    if how == "bad_signature":
        signature = sign(account.webhook_secret + "-wrong", payload)
    delivered = True
    for _ in range(2 if how == "twice" else 1):
        try:
            answer = await outgoing.post(
                account.webhook_url,
                content=payload,
                headers={
                    SIGNATURE_HEADER: signature,
                    "Content-Type": "application/json",
                },
            )
        except httpx2.TransportError:
            delivered = False
            continue
        if answer.status_code != 200:
            delivered = False
    return delivered


def _possible(status: str, outcome: Outcome) -> bool:
    match outcome:
        case "paid" | "failed":
            return status == "pending"
        case "returned":
            return status == "paid"


def _failure(outcome: Outcome) -> str | None:
    match outcome:
        case "paid":
            return None
        case "failed":
            return NOT_ARRIVED
        case "returned":
            return SENT_BACK


async def handle_release(
    request: Request,
    database_url: str,
    open_connection: Connect,
    outgoing: httpx2.AsyncClient,
    clock: Callable[[], datetime],
) -> Response:
    try:
        asked = msgspec.json.decode(await request.body(), type=ReleaseBody)
    except msgspec.DecodeError:
        return _error(400, "invalid_body")
    transfer_id = RailTransferId(request.path_params["transfer_id"])
    async with await open_connection(database_url) as conn:
        async with transaction(conn):
            account = await _lock_account(conn, request.path_params["account"])
            if account is None:
                return _error(404, "unknown_account")
            status = await maybe_value(
                conn,
                "SELECT status::text FROM rail_fake_transfer"
                " WHERE account = %(account)s AND id = %(id)s",
                {"account": account.name, "id": transfer_id},
                str,
            )
            if status is None:
                return _error(404, "unknown_transfer")
            if not _possible(status, asked.outcome):
                return _error(409, "not_possible")
            failure = _failure(asked.outcome)
            row = await one_row(
                conn,
                f"""
                UPDATE rail_fake_transfer
                SET status = %(status)s, failure = %(failure)s
                WHERE id = %(id)s RETURNING {TRANSFER_COLUMNS}
                """,
                {"status": asked.outcome, "failure": failure, "id": transfer_id},
                _TransferRow,
            )
            if asked.outcome != "paid":
                back = _minor(row.amount, row.currency)
                assert back is not None, "checked when it was made"
                await _add(conn, account.name, row.currency, back)
                await _show_at_bank(
                    conn,
                    account.name,
                    "TRANSFER RETURNED",
                    row.currency,
                    back,
                    row.reference,
                    row.id,
                )
            await conn.execute(
                """
                INSERT INTO rail_fake_event
                  (id, transfer_id, kind, failure, occurred_at)
                VALUES (%(id)s, %(transfer)s, %(kind)s, %(failure)s, %(now)s)
                """,
                {
                    "id": await _new_id(conn, "rev"),
                    "transfer": transfer_id,
                    "kind": asked.outcome,
                    "failure": failure,
                    "now": clock(),
                },
            )
            events = await _events_of(conn, transfer_id)
        await _push(account, events[-1], asked.push, outgoing)
    return json_answer(TransferAnswer(_transfer(row)))


async def handle_redeliver(
    request: Request,
    database_url: str,
    open_connection: Connect,
    outgoing: httpx2.AsyncClient,
) -> Response:
    name = request.path_params["account"]
    async with await open_connection(database_url) as conn:
        async with transaction(conn):
            account = await _lock_account(conn, name)
        if account is None:
            return _error(404, "unknown_account")
        rows = await fetch_all(
            conn,
            """
            SELECT v.id, v.transfer_id, t.reference, v.kind::text AS kind,
                   t.amount, t.currency, v.failure, v.occurred_at
            FROM rail_fake_event v JOIN rail_fake_transfer t ON t.id = v.transfer_id
            WHERE t.account = %(account)s ORDER BY v.seq DESC
            """,
            {"account": name},
            _EventRow,
        )
    delivered = 0
    for row in rows:
        if await _push(account, _event(row), "once", outgoing):
            delivered += 1
    return json_answer(RedeliverAnswer(delivered))


async def handle_fault(
    request: Request, database_url: str, open_connection: Connect
) -> Response:
    try:
        asked = msgspec.json.decode(await request.body(), type=FaultBody)
    except msgspec.DecodeError:
        return _error(400, "invalid_body")
    async with await open_connection(database_url) as conn, transaction(conn):
        known = await has_row(
            conn,
            "SELECT 1 FROM rail_fake_account WHERE name = %(name)s",
            {"name": asked.account},
        )
        if not known:
            return _error(404, "unknown_account")
        await conn.execute(
            """
            INSERT INTO rail_fake_scripted (account, fault)
            VALUES (%(account)s, %(fault)s)
            ON CONFLICT (account) DO UPDATE SET fault = excluded.fault
            """,
            {"account": asked.account, "fault": asked.fault},
        )
    return Response(status_code=204)


def make_app(
    database_url: str,
    open_connection: Connect,
    outgoing: httpx2.AsyncClient,
    clock: Callable[[], datetime],
    hang: Hang,
) -> Starlette:
    async def setup(request: Request) -> Response:
        return await handle_setup(request, database_url, open_connection)

    async def bank(request: Request) -> Response:
        return await handle_bank(request, database_url, open_connection)

    async def bank_fault(request: Request) -> Response:
        return await handle_bank_fault(request, database_url, open_connection)

    async def top_up(request: Request) -> Response:
        return await handle_top_up(request, database_url, open_connection)

    async def balances(request: Request) -> Response:
        return await handle_balances(request, database_url, open_connection)

    async def convert(request: Request) -> Response:
        return await handle_convert(request, database_url, open_connection, clock, hang)

    async def find_conversions(request: Request) -> Response:
        return await handle_find_conversions(request, database_url, open_connection)

    async def settle(request: Request) -> Response:
        return await handle_settle(request, database_url, open_connection)

    async def create(request: Request) -> Response:
        return await handle_create(request, database_url, open_connection, clock, hang)

    async def find(request: Request) -> Response:
        return await handle_find(request, database_url, open_connection)

    async def get(request: Request) -> Response:
        return await handle_get(request, database_url, open_connection)

    async def release(request: Request) -> Response:
        return await handle_release(
            request, database_url, open_connection, outgoing, clock
        )

    async def redeliver(request: Request) -> Response:
        return await handle_redeliver(request, database_url, open_connection, outgoing)

    async def fault(request: Request) -> Response:
        return await handle_fault(request, database_url, open_connection)

    base = "/_fake/rail/{account}"
    return Starlette(
        routes=[
            Route("/_fake/rail/fault", fault, methods=["POST"]),
            Route(f"{base}/setup", setup, methods=["POST"]),
            Route(f"{base}/banks", bank, methods=["POST"]),
            Route(f"{base}/bank-fault", bank_fault, methods=["POST"]),
            Route(f"{base}/top-up", top_up, methods=["POST"]),
            Route(f"{base}/balances", balances, methods=["GET"]),
            Route(f"{base}/conversions", convert, methods=["POST"]),
            Route(f"{base}/conversions", find_conversions, methods=["GET"]),
            Route(f"{base}/conversions/settle", settle, methods=["POST"]),
            Route(f"{base}/transfers", create, methods=["POST"]),
            Route(f"{base}/transfers", find, methods=["GET"]),
            Route(f"{base}/transfers/{{transfer_id}}", get, methods=["GET"]),
            Route(
                f"{base}/transfers/{{transfer_id}}/release", release, methods=["POST"]
            ),
            Route(f"{base}/events/redeliver", redeliver, methods=["POST"]),
        ]
    )

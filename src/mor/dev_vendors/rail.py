"""The fake payout rail: sends money to a merchant's bank account and says later what
became of it (docs/design-payouts.md §7).

A made-up payout API, with rail-side accounts as a path segment
(`A` = /_fake/rail/{account}):

    POST A/setup                 {"keyed", "webhook_url"?, "webhook_secret"?}
    POST A/transfers             {"reference", "amount", "currency", "method", "holder",
                                  "bank", "account_number"}, Idempotency-Key
         on a keyed account a key seen before replays the transfer; on one without, a
         transfer sent twice is made twice
         201 {"transfer"}        pending
         422 {"error": "account_refused"}   scripted; no transfer was made
    GET  A/transfers?reference=… {"transfers": [...]}, oldest first (lookup)
    GET  A/transfers/{id}        {"transfer", "events": [...]} (poll)
    POST A/transfers/{id}/release {"outcome": paid|failed|returned,
                                  "push"?: once|twice|bad_signature}
                                 what the merchant's bank says: a pending one is paid or
                                 fails, and a paid one's money may come back
         409 {"error": "not_possible"}
    POST A/events/redeliver      {} every event again, newest first
    POST /_fake/rail/fault       {"account", "fault"}: what the next transfer meets

A webhook is {"events": [event]}, signed HMAC-SHA256 in `Rail-Signature`. Amounts are
decimal strings in major units. An account number is never kept, only its last four
digits. `rail_fake_transfer` counts what left, by reference and by key.
"""

import hashlib
import hmac
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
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
from mor.dev_vendors.connection import FakeConnection
from mor.dev_vendors.hang import Hang
from mor.ids import RailEventId, RailTransferId


type Status = Literal["pending", "paid", "failed", "returned"]
type Outcome = Literal["paid", "failed", "returned"]
type Fault = Literal[
    "fail_500", "fail_500_after_work", "timeout_after_work", "account_refused"
]
type PushHow = Literal["once", "twice", "bad_signature"]

SIGNATURE_HEADER = "Rail-Signature"
NOT_ARRIVED = "beneficiary_account_closed"
SENT_BACK = "returned_by_the_beneficiary_bank"


class SetupBody(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    keyed: bool
    webhook_url: str | None = None
    webhook_secret: str = ""


class TransferBody(
    msgspec.Struct, frozen=True, forbid_unknown_fields=True, kw_only=True
):
    reference: str
    amount: Annotated[str, msgspec.Meta(pattern=r"^[0-9]+(\.[0-9]+)?$")]
    currency: str
    method: Literal["local_transfer", "swift"]
    holder: Annotated[str, msgspec.Meta(min_length=1)]
    bank: Annotated[str, msgspec.Meta(min_length=1)]
    account_number: Annotated[str, msgspec.Meta(min_length=1)]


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
        "SELECT name, keyed, webhook_url, webhook_secret FROM rail_fake_account"
        " WHERE name = %(name)s FOR UPDATE",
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
            INSERT INTO rail_fake_account (name, keyed, webhook_url, webhook_secret)
            VALUES (%(name)s, %(keyed)s, %(url)s, %(secret)s)
            ON CONFLICT (name) DO UPDATE
            SET keyed = excluded.keyed, webhook_url = excluded.webhook_url,
                webhook_secret = excluded.webhook_secret
            """,
            {
                "name": request.path_params["account"],
                "keyed": asked.keyed,
                "url": asked.webhook_url,
                "secret": asked.webhook_secret,
            },
        )
    return Response(status_code=204)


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
        made = before or await _make_transfer(conn, account, asked, key, clock())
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
            Route(f"{base}/transfers", create, methods=["POST"]),
            Route(f"{base}/transfers", find, methods=["GET"]),
            Route(f"{base}/transfers/{{transfer_id}}", get, methods=["GET"]),
            Route(
                f"{base}/transfers/{{transfer_id}}/release", release, methods=["POST"]
            ),
            Route(f"{base}/events/redeliver", redeliver, methods=["POST"]),
        ]
    )

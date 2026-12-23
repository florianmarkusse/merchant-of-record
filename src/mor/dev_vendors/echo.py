"""The fake echo vendor: stores a message, returns an id, and later reports
what happens to it (docs/design-messaging.md §9).

A made-up vendor API in three flavours, one per duplicate guard, with
vendor-side accounts as a path segment (`A` = /_fake/echo/{flavour}/{account}):

    POST A/echoes                    {"reference", "message"}; keyed: an
         Idempotency-Key it has seen returns the first echo, for good
    GET  A/echoes?reference=…        every echo for a reference
    POST A/echoes/{id}/cancel        cancellable only
    POST A/webhooks                  {"url", "secret", "payload": full|thin}
    POST A/echoes/{id}/events/release   {"kind"?, "push"?: once|twice|bad_signature}
         releases the echo's next event (or the named one) and, if the
         account is subscribed, pushes a signed webhook at once
    POST A/events/redeliver          pushes again every webhook that failed
    GET  A/events?reference=…        every released event for a reference
         (the poll page, and what a thin webhook points at)
    POST A/reports/cut               cut a report of the events released
         since the account's previous one (CSV)
    GET  A/reports?after=…           report names after a name, in order
    GET  A/reports/{name}            one report
    POST /_fake/echo/faults          {"flavour", "fault"}: script the next
         send of a flavour to fail

Events are released by a call, never by a timer. Its state is its own
(schema `fake_vendor`, its own connections), as a third party's would be.
Transitional with the echo flow: removed once the fake PSP exercises the
same machinery (slice 5), unless it serves something else by then.
"""

import hashlib
import hmac
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal

import httpx2
import msgspec
import psycopg
from postgresql_kit.rows import fetch_all, fetch_one, has_row, maybe_value, one_row
from psycopg.rows import TupleRow, class_row
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from mor.dev_vendors.hang import Hang


type Flavour = Literal["keyed", "cancellable", "plain"]
type Fault = Literal["fail_500", "fail_500_after_work", "timeout_after_work", "refuse"]
type EventKind = Literal["confirmed", "archived"]
type PushHow = Literal["once", "twice", "bad_signature"]
FLAVOURS: tuple[Flavour, ...] = ("keyed", "cancellable", "plain")
SIGNATURE_HEADER = "Echo-Signature"


class SendBody(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    reference: str
    message: str


class FaultBody(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    flavour: Flavour
    fault: Fault
    operation: Literal["send", "events"] = "send"


class WebhookBody(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    url: str
    secret: str
    payload: Literal["full", "thin"]


class ReleaseBody(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    kind: EventKind | None = None
    push: PushHow = "once"


class _Event(msgspec.Struct, frozen=True, kw_only=True):
    id: str
    echo_id: str
    reference: str
    kind: EventKind
    occurred_at: datetime


class _FullWebhook(msgspec.Struct, frozen=True):
    events: list[_Event]


class _ThinWebhook(msgspec.Struct, frozen=True):
    """Only "this echo has news", but with the id of the event behind it,
    as real thin webhooks carry one: two notices are never the same bytes,
    while a resend of one notice is."""

    id: str
    echo_id: str
    reference: str


type FakeConnection = psycopg.AsyncConnection[TupleRow]


def sign(secret: str, body: bytes) -> str:
    """The signature the fake sends, HMAC-SHA256 over the raw body, hex."""
    return hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()


async def _connect(database_url: str) -> FakeConnection:
    return await psycopg.AsyncConnection.connect(
        database_url, options="-c search_path=fake_vendor -c TimeZone=UTC"
    )


def _flavour(request: Request) -> Flavour | None:
    raw = request.path_params["flavour"]
    for flavour in FLAVOURS:
        if raw == flavour:
            return flavour
    return None


ECHO_COLUMNS = "id, reference, message, state::text AS state"


@dataclass(frozen=True, kw_only=True)
class _EchoRow:
    id: str
    reference: str
    message: str
    state: str


def _echo_json(row: _EchoRow) -> dict[str, object]:
    return {
        "id": row.id,
        "reference": row.reference,
        "message": row.message,
        "state": row.state,
    }


def _error(status: int, code: str) -> JSONResponse:
    return JSONResponse({"error": code}, status_code=status)


async def _take_fault(
    conn: FakeConnection, flavour: Flavour, operation: Literal["send", "events"]
) -> Fault | None:
    taken = await maybe_value(
        conn,
        """
        DELETE FROM echo_fault
        WHERE seq = (
          SELECT min(seq) FROM echo_fault
          WHERE flavour = %(flavour)s AND operation = %(operation)s
        )
        RETURNING fault::text
        """,
        {"flavour": flavour, "operation": operation},
        str,
    )
    match taken:
        case None:
            return None
        case "fail_500" | "fail_500_after_work" | "timeout_after_work" | "refuse":
            return taken
        case _:
            raise AssertionError(f"unknown fault {taken!r}")


async def _known_key(conn: FakeConnection, flavour: Flavour, key: str | None) -> bool:
    if flavour != "keyed" or key is None:
        return False
    return await has_row(
        conn,
        "SELECT 1 FROM echo WHERE flavour = 'keyed' AND idempotency_key = %(key)s",
        {"key": key},
    )


async def handle_send(request: Request, database_url: str, hang: Hang) -> Response:
    flavour = _flavour(request)
    if flavour is None:
        return _error(404, "unknown_flavour")
    account = request.path_params["account"]
    try:
        body = msgspec.json.decode(await request.body(), type=SendBody)
    except msgspec.DecodeError:
        return _error(400, "invalid_body")
    key = request.headers.get("idempotency-key")

    async with await _connect(database_url) as conn:
        fault = await _take_fault(conn, flavour, "send")
        if fault == "fail_500":
            await conn.commit()
            return _error(500, "internal_error")
        if fault == "refuse" and not await _known_key(conn, flavour, key):
            # A known key is replayed, never refused: that is the keyed
            # flavour's promise.
            await conn.commit()
            return _error(422, "message_rejected")

        # Insert first; for `keyed`, a conflict on the key means it was
        # seen before, and the first echo is the answer.
        row = await fetch_one(
            conn,
            f"""
            INSERT INTO echo
              (id, flavour, vendor_account, reference, idempotency_key,
               message, state, created_at)
            VALUES (%(id)s, %(flavour)s, %(account)s, %(reference)s, %(key)s,
                    %(message)s, 'live', %(now)s)
            ON CONFLICT (idempotency_key) WHERE flavour = 'keyed' DO NOTHING
            RETURNING {ECHO_COLUMNS}
            """,
            {
                "id": f"echo_{uuid.uuid4().hex}",
                "flavour": flavour,
                "account": account,
                "reference": body.reference,
                "key": key if flavour == "keyed" else None,
                "message": body.message,
                "now": datetime.now(UTC),
            },
            _EchoRow,
        )
        status = 201
        if row is None:
            row = await one_row(
                conn,
                f"""
                SELECT {ECHO_COLUMNS} FROM echo
                WHERE flavour = 'keyed' AND idempotency_key = %(key)s
                """,
                {"key": key},
                _EchoRow,
            )
            status = 200
        await conn.commit()

    if fault == "fail_500_after_work":
        return _error(500, "internal_error")
    if fault == "timeout_after_work":
        await hang()
    return JSONResponse(_echo_json(row), status_code=status)


async def handle_find(request: Request, database_url: str) -> Response:
    flavour = _flavour(request)
    if flavour is None:
        return _error(404, "unknown_flavour")
    reference = request.query_params.get("reference")
    if reference is None:
        return _error(400, "reference_required")
    async with await _connect(database_url) as conn:
        rows = await fetch_all(
            conn,
            f"""
            SELECT {ECHO_COLUMNS} FROM echo
            WHERE flavour = %(flavour)s AND vendor_account = %(account)s
              AND reference = %(reference)s
            ORDER BY created_at, id
            """,
            {
                "flavour": flavour,
                "account": request.path_params["account"],
                "reference": reference,
            },
            _EchoRow,
        )
    echoes: list[dict[str, object]] = []
    for row in rows:
        echoes.append(_echo_json(row))
    return JSONResponse({"echoes": echoes})


async def handle_cancel(request: Request, database_url: str) -> Response:
    flavour = _flavour(request)
    if flavour != "cancellable":
        return _error(404, "not_supported")
    async with await _connect(database_url) as conn:
        row = await fetch_one(
            conn,
            f"""
            UPDATE echo SET state = 'cancelled'
            WHERE flavour = 'cancellable' AND vendor_account = %(account)s
              AND id = %(echo)s
            RETURNING {ECHO_COLUMNS}
            """,
            {
                "account": request.path_params["account"],
                "echo": request.path_params["echo_id"],
            },
            _EchoRow,
        )
        await conn.commit()
    if row is None:
        return _error(404, "unknown_echo")
    return JSONResponse(_echo_json(row))


async def handle_subscribe(request: Request, database_url: str) -> Response:
    flavour = _flavour(request)
    if flavour is None:
        return _error(404, "unknown_flavour")
    try:
        body = msgspec.json.decode(await request.body(), type=WebhookBody)
    except msgspec.DecodeError:
        return _error(400, "invalid_body")
    async with await _connect(database_url) as conn:
        await conn.execute(
            """
            INSERT INTO echo_webhook (flavour, vendor_account, url, secret, payload)
            VALUES (%(flavour)s, %(vendor_account)s, %(url)s, %(secret)s, %(payload)s)
            ON CONFLICT (flavour, vendor_account) DO UPDATE
            SET url = excluded.url, secret = excluded.secret,
                payload = excluded.payload
            """,
            {
                "flavour": flavour,
                "vendor_account": request.path_params["account"],
                "url": body.url,
                "secret": body.secret,
                "payload": body.payload,
            },
        )
        await conn.commit()
    return Response(status_code=204)


@dataclass(frozen=True)
class _WebhookRow:
    url: str
    secret: str
    payload: str


EVENT_COLUMNS = "v.id, v.echo_id, e.reference, v.kind::text AS kind, v.occurred_at"


@dataclass(frozen=True, kw_only=True)
class _EventRow:
    id: str
    echo_id: str
    reference: str
    kind: str
    occurred_at: datetime


def _event(row: _EventRow) -> _Event:
    match row.kind:
        case "confirmed" | "archived":
            kind: EventKind = row.kind
        case _:
            raise AssertionError(f"unknown event kind {row.kind!r}")
    return _Event(
        id=row.id,
        echo_id=row.echo_id,
        reference=row.reference,
        kind=kind,
        occurred_at=row.occurred_at,
    )


@dataclass(frozen=True)
class _ReleaseRow:
    reference: str
    released: list[str]


async def _push(
    conn: FakeConnection,
    flavour: Flavour,
    account: str,
    event: _Event,
    how: PushHow,
    outgoing: httpx2.AsyncClient,
) -> Literal["not_subscribed", "delivered", "failed"]:
    async with conn.cursor(row_factory=class_row(_WebhookRow)) as cur:
        await cur.execute(
            """
            SELECT url, secret, payload::text AS payload FROM echo_webhook
            WHERE flavour = %(flavour)s AND vendor_account = %(account)s
            """,
            {"flavour": flavour, "account": account},
        )
        webhook = await cur.fetchone()
    if webhook is None:
        return "not_subscribed"
    url = webhook.url
    secret = webhook.secret
    if webhook.payload == "thin":
        body = msgspec.json.encode(
            _ThinWebhook(id=event.id, echo_id=event.echo_id, reference=event.reference)
        )
    else:
        body = msgspec.json.encode(_FullWebhook(events=[event]))
    signature = sign(secret, body)
    if how == "bad_signature":
        signature = sign(secret + "-wrong", body)
    times = 2 if how == "twice" else 1
    delivered = True
    for _ in range(times):
        try:
            response = await outgoing.post(
                url,
                content=body,
                headers={
                    SIGNATURE_HEADER: signature,
                    "Content-Type": "application/json",
                },
            )
            if response.status_code != 200:
                delivered = False
        except httpx2.TransportError:
            delivered = False
    return "delivered" if delivered else "failed"


async def handle_release(
    request: Request, database_url: str, outgoing: httpx2.AsyncClient
) -> Response:
    flavour = _flavour(request)
    if flavour is None:
        return _error(404, "unknown_flavour")
    account = request.path_params["account"]
    echo_id = request.path_params["echo_id"]
    raw = await request.body()
    try:
        body = msgspec.json.decode(raw or b"{}", type=ReleaseBody)
    except msgspec.DecodeError:
        return _error(400, "invalid_body")
    async with await _connect(database_url) as conn:
        async with conn.cursor(row_factory=class_row(_ReleaseRow)) as cur:
            await cur.execute(
                """
                SELECT e.reference,
                       array(SELECT kind::text FROM echo_event WHERE echo_id = e.id)
                         AS released
                FROM echo e
                WHERE e.flavour = %(flavour)s AND e.vendor_account = %(account)s
                  AND e.id = %(echo_id)s
                """,
                {"flavour": flavour, "account": account, "echo_id": echo_id},
            )
            row = await cur.fetchone()
        if row is None:
            return _error(404, "unknown_echo")
        reference = row.reference
        released = row.released
        kind: EventKind | None = body.kind
        if kind is None:
            kind = "confirmed" if "confirmed" not in released else "archived"
        if kind in released:
            return _error(409, "already_released")
        event = _Event(
            id=f"evt_{uuid.uuid4().hex}",
            echo_id=echo_id,
            reference=reference,
            kind=kind,
            occurred_at=datetime.now(UTC),
        )
        push = await _push(conn, flavour, account, event, body.push, outgoing)
        await conn.execute(
            """
            INSERT INTO echo_event (id, echo_id, kind, occurred_at, push)
            VALUES (%(id)s, %(echo_id)s, %(kind)s, %(occurred_at)s, %(push)s)
            """,
            {
                "id": event.id,
                "echo_id": echo_id,
                "kind": kind,
                "occurred_at": event.occurred_at,
                "push": push,
            },
        )
        await conn.commit()
    return JSONResponse({"id": event.id, "kind": kind, "push": push})


async def handle_redeliver(
    request: Request, database_url: str, outgoing: httpx2.AsyncClient
) -> Response:
    flavour = _flavour(request)
    if flavour is None:
        return _error(404, "unknown_flavour")
    account = request.path_params["account"]
    async with await _connect(database_url) as conn:
        rows = await fetch_all(
            conn,
            f"""
            SELECT {EVENT_COLUMNS}
            FROM echo_event v JOIN echo e ON e.id = v.echo_id
            WHERE e.flavour = %(flavour)s AND e.vendor_account = %(account)s
              AND v.push = 'failed'
            ORDER BY v.seq
            """,
            {"flavour": flavour, "account": account},
            _EventRow,
        )
        delivered = 0
        for row in rows:
            event = _event(row)
            push = await _push(conn, flavour, account, event, "once", outgoing)
            await conn.execute(
                "UPDATE echo_event SET push = %(push)s WHERE id = %(event_id)s",
                {"push": push, "event_id": event.id},
            )
            if push == "delivered":
                delivered += 1
        await conn.commit()
    return JSONResponse({"redelivered": delivered})


async def handle_events(request: Request, database_url: str, hang: Hang) -> Response:
    """Every event released so far for the echoes with a reference, in
    release order: the poll page, and what a thin webhook points at.
    `refuse` does not apply to a read; the other faults do."""
    flavour = _flavour(request)
    if flavour is None:
        return _error(404, "unknown_flavour")
    reference = request.query_params.get("reference")
    if reference is None:
        return _error(400, "reference_required")
    async with await _connect(database_url) as conn:
        fault = await _take_fault(conn, flavour, "events")
        await conn.commit()
        if fault in ("fail_500", "fail_500_after_work"):
            return _error(500, "internal_error")
        rows = await fetch_all(
            conn,
            f"""
            SELECT {EVENT_COLUMNS}
            FROM echo_event v JOIN echo e ON e.id = v.echo_id
            WHERE e.flavour = %(flavour)s AND e.vendor_account = %(account)s
              AND e.reference = %(reference)s
            ORDER BY v.seq
            """,
            {
                "flavour": flavour,
                "account": request.path_params["account"],
                "reference": reference,
            },
            _EventRow,
        )
    released: list[_Event] = []
    for row in rows:
        released.append(_event(row))
    if fault == "timeout_after_work":
        await hang()
    return Response(
        msgspec.json.encode(_FullWebhook(events=released)),
        media_type="application/json",
    )


async def handle_cut_report(request: Request, database_url: str) -> Response:
    """Cut a report: every event of the account released since its
    previous report, as CSV. Empty reports are cut too, as a vendor's
    daily file can be."""
    flavour = _flavour(request)
    if flavour is None:
        return _error(404, "unknown_flavour")
    account = request.path_params["account"]
    name = f"r{uuid.uuid7().hex}"
    async with await _connect(database_url) as conn:
        rows = await fetch_all(
            conn,
            f"""
            SELECT {EVENT_COLUMNS}
            FROM echo_event v JOIN echo e ON e.id = v.echo_id
            WHERE e.flavour = %(flavour)s AND e.vendor_account = %(account)s
              AND v.report IS NULL
            ORDER BY v.seq
            FOR UPDATE OF v
            """,
            {"flavour": flavour, "account": account},
            _EventRow,
        )
        lines = ["event_id,echo_id,reference,kind,occurred_at"]
        for row in rows:
            stamp = row.occurred_at.isoformat()
            lines.append(f"{row.id},{row.echo_id},{row.reference},{row.kind},{stamp}")
        await conn.execute(
            """
            INSERT INTO echo_report (name, flavour, vendor_account, body, cut_at)
            VALUES (%(name)s, %(flavour)s, %(vendor_account)s, %(body)s, %(cut_at)s)
            """,
            {
                "name": name,
                "flavour": flavour,
                "vendor_account": account,
                "body": "\n".join(lines) + "\n",
                "cut_at": datetime.now(UTC),
            },
        )
        for row in rows:
            await conn.execute(
                "UPDATE echo_event SET report = %(report)s WHERE id = %(event_id)s",
                {"report": name, "event_id": row.id},
            )
        await conn.commit()
    return JSONResponse({"name": name, "events": len(rows)})


@dataclass(frozen=True)
class _ReportName:
    name: str


async def handle_list_reports(
    request: Request, database_url: str, hang: Hang
) -> Response:
    flavour = _flavour(request)
    if flavour is None:
        return _error(404, "unknown_flavour")
    after = request.query_params.get("after", "")
    async with await _connect(database_url) as conn:
        fault = await _take_fault(conn, flavour, "events")
        await conn.commit()
        if fault in ("fail_500", "fail_500_after_work"):
            return _error(500, "internal_error")
        rows = await fetch_all(
            conn,
            """
            SELECT name FROM echo_report
            WHERE flavour = %(flavour)s AND vendor_account = %(account)s
              AND name > %(after)s
            ORDER BY name
            """,
            {
                "flavour": flavour,
                "account": request.path_params["account"],
                "after": after,
            },
            _ReportName,
        )
    if fault == "timeout_after_work":
        await hang()
    names: list[str] = []
    for row in rows:
        names.append(row.name)
    return JSONResponse({"reports": names})


async def handle_get_report(
    request: Request, database_url: str, hang: Hang
) -> Response:
    flavour = _flavour(request)
    if flavour is None:
        return _error(404, "unknown_flavour")
    async with await _connect(database_url) as conn:
        fault = await _take_fault(conn, flavour, "events")
        await conn.commit()
        if fault in ("fail_500", "fail_500_after_work"):
            return _error(500, "internal_error")
        body = await maybe_value(
            conn,
            """
            SELECT body FROM echo_report
            WHERE flavour = %(flavour)s AND vendor_account = %(account)s
              AND name = %(name)s
            """,
            {
                "flavour": flavour,
                "account": request.path_params["account"],
                "name": request.path_params["name"],
            },
            str,
        )
    if body is None:
        return _error(404, "unknown_report")
    if fault == "timeout_after_work":
        await hang()
    return Response(body, media_type="text/csv")


async def handle_script_fault(request: Request, database_url: str) -> Response:
    try:
        body = msgspec.json.decode(await request.body(), type=FaultBody)
    except msgspec.DecodeError:
        return _error(400, "invalid_body")
    async with await _connect(database_url) as conn:
        await conn.execute(
            "INSERT INTO echo_fault (flavour, fault, operation) VALUES (%(flavour)s, "
            "%(fault)s, %(operation)s)",
            {"flavour": body.flavour, "fault": body.fault, "operation": body.operation},
        )
        await conn.commit()
    return Response(status_code=204)


def make_app(database_url: str, outgoing: httpx2.AsyncClient, hang: Hang) -> Starlette:
    """`outgoing` carries the fake's webhooks: a real client in dev, our app
    in-process in tests."""

    async def send(request: Request) -> Response:
        return await handle_send(request, database_url, hang)

    async def find(request: Request) -> Response:
        return await handle_find(request, database_url)

    async def cancel(request: Request) -> Response:
        return await handle_cancel(request, database_url)

    async def subscribe(request: Request) -> Response:
        return await handle_subscribe(request, database_url)

    async def release(request: Request) -> Response:
        return await handle_release(request, database_url, outgoing)

    async def redeliver(request: Request) -> Response:
        return await handle_redeliver(request, database_url, outgoing)

    async def events(request: Request) -> Response:
        return await handle_events(request, database_url, hang)

    async def cut_report(request: Request) -> Response:
        return await handle_cut_report(request, database_url)

    async def list_reports(request: Request) -> Response:
        return await handle_list_reports(request, database_url, hang)

    async def get_report(request: Request) -> Response:
        return await handle_get_report(request, database_url, hang)

    async def script_fault(request: Request) -> Response:
        return await handle_script_fault(request, database_url)

    account_path = "/_fake/echo/{flavour}/{account}"
    return Starlette(
        routes=[
            Route("/_fake/echo/faults", script_fault, methods=["POST"]),
            Route(f"{account_path}/echoes", send, methods=["POST"]),
            Route(f"{account_path}/echoes", find, methods=["GET"]),
            Route(
                f"{account_path}/echoes/{{echo_id}}/cancel", cancel, methods=["POST"]
            ),
            Route(f"{account_path}/webhooks", subscribe, methods=["POST"]),
            Route(
                f"{account_path}/echoes/{{echo_id}}/events/release",
                release,
                methods=["POST"],
            ),
            Route(f"{account_path}/events/redeliver", redeliver, methods=["POST"]),
            Route(f"{account_path}/events", events, methods=["GET"]),
            Route(f"{account_path}/reports/cut", cut_report, methods=["POST"]),
            Route(f"{account_path}/reports", list_reports, methods=["GET"]),
            Route(f"{account_path}/reports/{{name}}", get_report, methods=["GET"]),
        ]
    )

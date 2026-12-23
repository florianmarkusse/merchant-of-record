"""The fake duty vendor: answers one item's duty and tax rates, the way a
landed-cost vendor would for a one-item cart (docs/design-quote.md §3, 4b-2).

A made-up API, with vendor-side accounts as a path segment
(`A` = /_fake/duty/{account}):

    POST A/rates                {"destination", "origin", "hs_code"}
         200 {"hs_code_used", "duties": [{"formula", "note"?}],
              "taxes": [{"formula", "note"?}]}
         404 {"error": "unknown_code"}
    POST /_fake/duty/rates      {"destination", "hs_prefix", "duty", "tax"}:
         set the rates for a prefix (the longest prefix wins)
    POST /_fake/duty/faults     {"fault"}: script the next call to fail

Any code without a rate gets DEFAULT_DUTY and DEFAULT_TAX. Every call that
does work is logged in `duty_call`: what a vendor would bill. Its state is
its own (schema `fake_vendor`, its own connections), as a third party's
would be.
"""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

import msgspec
from postgresql_kit.connection import Connect, transaction
from postgresql_kit.rows import fetch_one, maybe_value
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import Route

from mor.dev_vendors.answers import json_answer
from mor.dev_vendors.connection import FakeConnection
from mor.dev_vendors.hang import Hang


type Fault = Literal[
    "fail_500",
    "timeout_after_work",
    "unknown_code",
    "undecodable",
    "specific_duty",
    "preference_note",
]
FAULTS: tuple[Fault, ...] = (
    "fail_500",
    "timeout_after_work",
    "unknown_code",
    "undecodable",
    "specific_duty",
    "preference_note",
)
DEFAULT_DUTY = "5%"
DEFAULT_TAX = "10%"


class AskBody(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    destination: str
    origin: str
    hs_code: str


class RateBody(msgspec.Struct, frozen=True, forbid_unknown_fields=True, kw_only=True):
    destination: str
    hs_prefix: str
    duty: str
    tax: str


class FaultBody(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    fault: Fault


class RateLine(
    msgspec.Struct, frozen=True, forbid_unknown_fields=True, omit_defaults=True
):
    formula: str
    note: str | None = None


class RatesAnswer(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    hs_code_used: str
    duties: list[RateLine]
    taxes: list[RateLine]


class ErrorAnswer(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    error: str


def _error(status: int, code: str) -> Response:
    return json_answer(ErrorAnswer(code), status)


async def _take_fault(conn: FakeConnection) -> Fault | None:
    taken = await maybe_value(
        conn,
        """
        DELETE FROM duty_fault WHERE seq = (SELECT min(seq) FROM duty_fault)
        RETURNING fault::text
        """,
        {},
        str,
    )
    if taken is None:
        return None
    for fault in FAULTS:
        if fault == taken:
            return fault
    raise AssertionError(f"unknown fault {taken!r}")


@dataclass(frozen=True)
class _Formulas:
    duty_formula: str
    tax_formula: str


async def _formulas(conn: FakeConnection, destination: str, hs_code: str) -> _Formulas:
    row = await fetch_one(
        conn,
        """
        SELECT duty_formula, tax_formula FROM duty_rate
        WHERE destination = %(destination)s AND starts_with(%(hs_code)s, hs_prefix)
        ORDER BY length(hs_prefix) DESC, hs_prefix LIMIT 1
        """,
        {"destination": destination, "hs_code": hs_code},
        _Formulas,
    )
    if row is None:
        return _Formulas(DEFAULT_DUTY, DEFAULT_TAX)
    return row


async def handle_ask(
    request: Request,
    database_url: str,
    open_connection: Connect,
    clock: Callable[[], datetime],
    hang: Hang,
) -> Response:
    try:
        body = msgspec.json.decode(await request.body(), type=AskBody)
    except msgspec.DecodeError:
        return _error(400, "invalid_body")
    async with await open_connection(database_url) as conn, transaction(conn):
        fault = await _take_fault(conn)
        if fault == "fail_500":
            return _error(500, "internal_error")
        await conn.execute(
            """
            INSERT INTO duty_call
              (account, destination, origin, hs_code, called_at)
            VALUES (%(account)s, %(destination)s, %(origin)s, %(hs_code)s,
                    %(called_at)s)
            """,
            {
                "account": request.path_params["account"],
                "destination": body.destination,
                "origin": body.origin,
                "hs_code": body.hs_code,
                "called_at": clock(),
            },
        )
        formulas = await _formulas(conn, body.destination, body.hs_code)
    duty = formulas.duty_formula
    match fault:
        case "timeout_after_work":
            await hang()
        case "unknown_code":
            return _error(404, "unknown_code")
        case "undecodable":
            return Response(b"<html>maintenance</html>", status_code=200)
        case "specific_duty":
            duty = "2.00 USD/kg"
        case "preference_note" | None:
            pass
    note = "ATIGA preferential rate applied" if fault == "preference_note" else None
    return json_answer(
        RatesAnswer(
            hs_code_used=body.hs_code,
            duties=[RateLine(duty, note)],
            taxes=[RateLine(formulas.tax_formula)],
        )
    )


async def handle_set_rate(
    request: Request, database_url: str, open_connection: Connect
) -> Response:
    try:
        body = msgspec.json.decode(await request.body(), type=RateBody)
    except msgspec.DecodeError:
        return _error(400, "invalid_body")
    async with await open_connection(database_url) as conn, transaction(conn):
        await conn.execute(
            """
            INSERT INTO duty_rate
              (destination, hs_prefix, duty_formula, tax_formula)
            VALUES (%(destination)s, %(hs_prefix)s, %(duty_formula)s, %(tax_formula)s)
            ON CONFLICT (destination, hs_prefix)
            DO UPDATE SET duty_formula = excluded.duty_formula,
                          tax_formula = excluded.tax_formula
            """,
            {
                "destination": body.destination,
                "hs_prefix": body.hs_prefix,
                "duty_formula": body.duty,
                "tax_formula": body.tax,
            },
        )
    return Response(status_code=204)


async def handle_script_fault(
    request: Request, database_url: str, open_connection: Connect
) -> Response:
    try:
        body = msgspec.json.decode(await request.body(), type=FaultBody)
    except msgspec.DecodeError:
        return _error(400, "invalid_body")
    async with await open_connection(database_url) as conn, transaction(conn):
        await conn.execute(
            "INSERT INTO duty_fault (fault) VALUES (%(fault)s)", {"fault": body.fault}
        )
    return Response(status_code=204)


def make_app(
    database_url: str,
    open_connection: Connect,
    clock: Callable[[], datetime],
    hang: Hang,
) -> Starlette:
    """`clock` is the vendor's own time, shared with tests as the other
    fakes'."""

    async def ask(request: Request) -> Response:
        return await handle_ask(request, database_url, open_connection, clock, hang)

    async def set_rate(request: Request) -> Response:
        return await handle_set_rate(request, database_url, open_connection)

    async def script_fault(request: Request) -> Response:
        return await handle_script_fault(request, database_url, open_connection)

    return Starlette(
        routes=[
            Route("/_fake/duty/rates", set_rate, methods=["POST"]),
            Route("/_fake/duty/faults", script_fault, methods=["POST"]),
            Route("/_fake/duty/{account}/rates", ask, methods=["POST"]),
        ]
    )

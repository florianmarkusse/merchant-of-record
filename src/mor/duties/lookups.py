"""Duty and VAT rates from vendors, asked once per combination
(docs/design-quote.md §3, 4b-2).

    request_duty_rate ──duty_rate_needed──▶ duty_rate_ask (effect consumer)
        requested ──ask──▶ answered | unknown_code | needs_person
        (Unavailable, OutcomeUnknown: asked again after the worker's backoff)

The unique key on (vendor, destination, origin, HS code) is the "ask once"
guard. A lookup is a read, so asking again after a lost answer is safe
and needs no duplicate guard; each call is counted before it is made, so
every billed call shows. The consumer is three steps, run by
`mor.messaging.delivery.run_steps`: `prepare_ask` and `complete_ask` in
its transactions under the lookup's row lock (they never commit), `ask`
with no transaction open and no connection.
"""

import random
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from fractions import Fraction
from typing import Literal

import httpx2
from messaging_kit.outcome import Applied, Done, NoCall, RetryLater, Stale
from postgresql_kit.rows import maybe_value, one_value
from psycopg.rows import class_row

from mor.audit import Actor, ActorKind
from mor.config import Environment
from mor.db.connect import Connection
from mor.duties import registry
from mor.duties.port import (
    AskResult,
    DutyProvider,
    DutyVendorAccount,
    RateQuestion,
    UnknownCode,
    VendorRates,
)
from mor.duties.records import LookupState, StoredAnswer, VendorLookup
from mor.ids import (
    ActorId,
    CountryCode,
    DutyLookupId,
    DutyVendorAccountId,
    DutyVendorName,
    HsCode,
    MarketLoadId,
    new_uuid7,
)
from mor.markets.records import Charge, MarketSet
from mor.markets.store import latest_load, read_market
from mor.messaging.facts import (
    DutyRateDisagreedV1,
    DutyRateFoundV1,
    DutyRateNeededV1,
    DutyRateNeedsPersonV1,
    DutyRateUnknownCodeV1,
)
from mor.messaging.store import append_fact
from mor.provider_accounts import ProviderAccountKind
from mor.tax.line_rates import Line, own_standard_row
from mor.vendor_failures import OutcomeUnknown, Unavailable, UndecodableBody


ACTOR = Actor(ActorKind.SYSTEM, ActorId("duty_rate_ask"))


@dataclass(frozen=True)
class NoVendorAccount:
    """This environment has no account for the vendor the market data
    names: nothing can be asked."""

    vendor: DutyVendorName


@dataclass(frozen=True)
class AskCall:
    """What `prepare_ask` committed to ask, for `ask`."""

    account: DutyVendorAccount
    question: RateQuestion


# --- rows -----------------------------------------------------------------


@dataclass(frozen=True, kw_only=True)
class _LookupRow:
    id: DutyLookupId
    vendor_name: DutyVendorName
    destination: CountryCode
    origin: CountryCode
    hs_code: HsCode
    state: LookupState
    calls: int
    detail: str | None


@dataclass(frozen=True, kw_only=True)
class _AccountRow:
    id: DutyVendorAccountId
    vendor_name: DutyVendorName
    provider: DutyProvider
    kind: ProviderAccountKind
    base_url: str
    timeout_ms: int


@dataclass(frozen=True, kw_only=True)
class _AnswerRow:
    charge: Charge
    formula: str
    rate_numerator: int | None
    rate_denominator: int | None
    note: str | None
    hs_code_used: HsCode
    own_rate_numerator: int | None
    own_rate_denominator: int | None
    own_line_no: int | None


async def create_vendor_account(
    conn: Connection,
    vendor_name: DutyVendorName,
    provider: DutyProvider,
    kind: ProviderAccountKind,
    base_url: str,
    timeout: timedelta,
    now: datetime,
    rng: random.Random,
) -> DutyVendorAccountId:
    account_id = DutyVendorAccountId(new_uuid7(now, rng))
    await conn.execute(
        """
        INSERT INTO duty_vendor_account
          (id, vendor_name, provider, kind, base_url, timeout_ms)
        VALUES (%(id)s, %(vendor_name)s, %(provider)s, %(kind)s, %(base_url)s,
            %(timeout_ms)s)
        """,
        {
            "id": account_id,
            "vendor_name": vendor_name,
            "provider": provider,
            "kind": kind,
            "base_url": base_url,
            "timeout_ms": int(timeout.total_seconds() * 1000),
        },
    )
    return account_id


async def vendor_account(
    conn: Connection, vendor_name: DutyVendorName
) -> DutyVendorAccount | None:
    async with conn.cursor(row_factory=class_row(_AccountRow)) as cur:
        await cur.execute(
            "SELECT id, vendor_name, provider, kind, base_url, timeout_ms"
            " FROM duty_vendor_account WHERE vendor_name = %(vendor_name)s",
            {"vendor_name": vendor_name},
        )
        row = await cur.fetchone()
    if row is None:
        return None
    return DutyVendorAccount(
        id=row.id,
        vendor_name=row.vendor_name,
        provider=row.provider,
        kind=row.kind,
        base_url=row.base_url,
        timeout=timedelta(milliseconds=row.timeout_ms),
    )


async def request_duty_rate(
    conn: Connection,
    vendor_name: DutyVendorName,
    question: RateQuestion,
    actor: Actor,
    now: datetime,
    rng: random.Random,
) -> DutyLookupId | NoVendorAccount:
    """The lookup for this combination, asked for the first time if new.
    Insert first; a conflict means it was asked before, and that lookup is
    the answer. Never commits."""
    if await vendor_account(conn, vendor_name) is None:
        return NoVendorAccount(vendor_name)
    inserted = await maybe_value(
        conn,
        """
        INSERT INTO duty_lookup
          (id, vendor_name, destination, origin, hs_code, state, created_at,
           updated_at)
        VALUES (%(id)s, %(vendor_name)s, %(destination)s, %(origin)s, %(hs_code)s,
                'requested', %(now)s, %(now)s)
        ON CONFLICT (vendor_name, destination, origin, hs_code) DO NOTHING
        RETURNING id
        """,
        {
            "id": new_uuid7(now, rng),
            "vendor_name": vendor_name,
            "destination": question.destination,
            "origin": question.origin,
            "hs_code": question.hs_code,
            "now": now,
        },
        uuid.UUID,
    )
    if inserted is not None:
        lookup_id = DutyLookupId(inserted)
        await append_fact(
            conn, DutyRateNeededV1(duty_lookup_id=lookup_id), actor, now, rng
        )
        return lookup_id
    # The insert conflicted, so the lookup exists.
    found = await one_value(
        conn,
        """
        SELECT id FROM duty_lookup
        WHERE vendor_name = %(vendor_name)s AND destination = %(destination)s
          AND origin = %(origin)s AND hs_code = %(hs_code)s
        """,
        {
            "vendor_name": vendor_name,
            "destination": question.destination,
            "origin": question.origin,
            "hs_code": question.hs_code,
        },
        uuid.UUID,
    )
    return DutyLookupId(found)


_LOOKUP_COLUMNS = """
id, vendor_name, destination, origin, hs_code, state, calls, detail
"""


async def read_lookup(
    conn: Connection, vendor_name: DutyVendorName, question: RateQuestion
) -> VendorLookup | None:
    """What we hold for a combination from a vendor, with its answers."""
    async with conn.cursor(row_factory=class_row(_LookupRow)) as cur:
        await cur.execute(
            f"""
            SELECT {_LOOKUP_COLUMNS}
            FROM duty_lookup
            WHERE vendor_name = %(vendor_name)s AND destination = %(destination)s AND
                origin = %(origin)s
              AND hs_code = %(hs_code)s
            """,
            {
                "vendor_name": vendor_name,
                "destination": question.destination,
                "origin": question.origin,
                "hs_code": question.hs_code,
            },
        )
        row = await cur.fetchone()
    if row is None:
        return None
    return await _with_answers(conn, row)


async def _with_answers(conn: Connection, row: _LookupRow) -> VendorLookup:
    answers: list[StoredAnswer] = []
    async with conn.cursor(row_factory=class_row(_AnswerRow)) as cur:
        await cur.execute(
            """
            SELECT charge, formula, rate_numerator, rate_denominator, note,
                   hs_code_used, own_rate_numerator, own_rate_denominator,
                   own_line_no
            FROM duty_answer WHERE lookup_id = %(id)s ORDER BY charge
            """,
            {"id": row.id},
        )
        for answer in await cur.fetchall():
            answers.append(
                StoredAnswer(
                    charge=answer.charge,
                    formula=answer.formula,
                    rate=_fraction(answer.rate_numerator, answer.rate_denominator),
                    note=answer.note,
                    hs_code_used=answer.hs_code_used,
                    own_rate=_fraction(
                        answer.own_rate_numerator, answer.own_rate_denominator
                    ),
                    own_line_no=answer.own_line_no,
                )
            )
    return VendorLookup(
        id=row.id,
        vendor=row.vendor_name,
        state=row.state,
        calls=row.calls,
        detail=row.detail,
        answers=tuple(answers),
    )


def _fraction(numerator: int | None, denominator: int | None) -> Fraction | None:
    if numerator is None or denominator is None:
        return None
    return Fraction(numerator, denominator)


async def _lock_lookup(conn: Connection, lookup_id: DutyLookupId) -> _LookupRow:
    async with conn.cursor(row_factory=class_row(_LookupRow)) as cur:
        await cur.execute(
            f"""
            SELECT {_LOOKUP_COLUMNS}
            FROM duty_lookup WHERE id = %(lookup_id)s FOR UPDATE
            """,
            {"lookup_id": lookup_id},
        )
        row = await cur.fetchone()
    if row is None:
        raise LookupError(f"duty lookup {lookup_id} does not exist")
    return row


# --- the consumer duty_rate_ask: prepare_ask, ask, complete_ask -------------


async def prepare_ask(
    conn: Connection, lookup_id: DutyLookupId, now: datetime, rng: random.Random
) -> NoCall | AskCall:
    lookup = await _lock_lookup(conn, lookup_id)
    if lookup.state != LookupState.REQUESTED:
        return NoCall(Stale())
    account = await vendor_account(conn, lookup.vendor_name)
    assert account is not None, f"no account for {lookup.vendor_name}"
    # Counted before the call and committed with this step: a call that is
    # made is always counted, even if the worker dies right after.
    await conn.execute(
        "UPDATE duty_lookup SET calls = calls + 1, updated_at = %(now)s WHERE id ="
        " %(id)s",
        {"now": now, "id": lookup.id},
    )
    question = RateQuestion(lookup.destination, lookup.origin, lookup.hs_code)
    return AskCall(account, question)


async def ask(
    http: httpx2.AsyncClient, environment: Environment, call: AskCall
) -> AskResult:
    return await registry.ask_rates(http, environment, call.account, call.question)


async def complete_ask(
    conn: Connection,
    lookup_id: DutyLookupId,
    call: AskCall,
    result: AskResult,
    now: datetime,
    rng: random.Random,
) -> Done | RetryLater:
    lookup = await _lock_lookup(conn, lookup_id)
    if lookup.state != LookupState.REQUESTED:
        return Done(Stale())
    match result:
        case VendorRates():
            await _store_answers(conn, lookup, result, now, rng)
            return Done(Applied())
        case UnknownCode():
            await _set_state(conn, lookup.id, LookupState.UNKNOWN_CODE, None, now)
            await append_fact(
                conn, DutyRateUnknownCodeV1(duty_lookup_id=lookup.id), ACTOR, now, rng
            )
            return Done(Applied())
        case UndecodableBody(detail=detail):
            await _set_state(conn, lookup.id, LookupState.NEEDS_PERSON, detail, now)
            await append_fact(
                conn,
                DutyRateNeedsPersonV1(duty_lookup_id=lookup.id, detail=detail),
                ACTOR,
                now,
                rng,
            )
            return Done(Applied())
        case Unavailable(detail=detail):
            return RetryLater(f"unavailable: {detail}")
        case OutcomeUnknown(detail=detail):
            return RetryLater(f"outcome unknown: {detail}")


async def _set_state(
    conn: Connection,
    lookup_id: DutyLookupId,
    state: LookupState,
    detail: str | None,
    now: datetime,
) -> None:
    await conn.execute(
        "UPDATE duty_lookup SET state = %(state)s, detail = %(detail)s, updated_at ="
        " %(now)s WHERE id = %(lookup_id)s",
        {"state": state.value, "detail": detail, "now": now, "lookup_id": lookup_id},
    )


@dataclass(frozen=True)
class _MarketInForce:
    load_id: MarketLoadId
    market: MarketSet


async def _market_in_force(conn: Connection) -> _MarketInForce | None:
    load = await latest_load(conn)
    if load is None:
        return None
    return _MarketInForce(load.id, await read_market(conn, load.id))


async def _store_answers(
    conn: Connection,
    lookup: _LookupRow,
    rates: VendorRates,
    now: datetime,
    rng: random.Random,
) -> None:
    """Each charge's answer next to our own standard row in the load in
    force, and a `duty_rate_disagreed` where both are rates and differ."""
    in_force = await _market_in_force(conn)
    line = Line(lookup.hs_code, lookup.origin, frozenset())
    for rate in rates.rates:
        load_id: MarketLoadId | None = None
        own_rate: Fraction | None = None
        own_line_no: int | None = None
        if in_force is not None:
            load_id = in_force.load_id
            own = own_standard_row(
                in_force.market, lookup.destination, rate.charge, line, now.date()
            )
            if own is not None:
                own_rate = own.rate
                own_line_no = own.line_no
        await conn.execute(
            """
            INSERT INTO duty_answer
              (lookup_id, charge, formula, rate_numerator, rate_denominator, note,
               hs_code_used, compared_load_id, own_rate_numerator,
               own_rate_denominator, own_line_no, answered_at)
            VALUES (%(lookup_id)s, %(charge)s, %(formula)s, %(rate_numerator)s,
                %(rate_denominator)s, %(note)s, %(hs_code_used)s, %(compared_load_id)s,
                %(own_rate_numerator)s, %(own_rate_denominator)s, %(own_line_no)s,
                %(answered_at)s)
            """,
            {
                "lookup_id": lookup.id,
                "charge": rate.charge.value,
                "formula": rate.formula,
                "rate_numerator": None if rate.rate is None else rate.rate.numerator,
                "rate_denominator": None
                if rate.rate is None
                else rate.rate.denominator,
                "note": rate.note,
                "hs_code_used": rates.hs_code_used,
                "compared_load_id": load_id,
                "own_rate_numerator": None if own_rate is None else own_rate.numerator,
                "own_rate_denominator": None
                if own_rate is None
                else own_rate.denominator,
                "own_line_no": own_line_no,
                "answered_at": now,
            },
        )
        if (
            rate.rate is not None
            and own_rate is not None
            and own_line_no is not None
            and rate.rate != own_rate
        ):
            await append_fact(
                conn,
                DutyRateDisagreedV1(
                    duty_lookup_id=lookup.id,
                    charge=rate.charge.value,
                    vendor_rate=f"{rate.rate.numerator}/{rate.rate.denominator}",
                    own_rate=f"{own_rate.numerator}/{own_rate.denominator}",
                    own_line_no=own_line_no,
                ),
                ACTOR,
                now,
                rng,
            )
    await _set_state(conn, lookup.id, LookupState.ANSWERED, None, now)
    await append_fact(conn, DutyRateFoundV1(duty_lookup_id=lookup.id), ACTOR, now, rng)


# --- agreement --------------------------------------------------------------


@dataclass(frozen=True, kw_only=True)
class Agreement:
    """Per destination and charge, how the vendor's answers compare with
    our own rows: the count a switch to `own_first` is judged on."""

    destination: CountryCode
    charge: Charge
    matched: int
    differed: int
    own_none: int  # we had no row
    not_a_rate: int  # the vendor's formula is not a plain percentage


async def agreement(conn: Connection) -> list[Agreement]:
    async with conn.cursor(row_factory=class_row(Agreement)) as cur:
        await cur.execute(
            """
            SELECT l.destination, a.charge,
              count(*) FILTER (WHERE a.rate_numerator IS NOT NULL
                AND a.own_rate_numerator IS NOT NULL
                AND a.rate_numerator * a.own_rate_denominator
                  = a.own_rate_numerator * a.rate_denominator) AS matched,
              count(*) FILTER (WHERE a.rate_numerator IS NOT NULL
                AND a.own_rate_numerator IS NOT NULL
                AND a.rate_numerator * a.own_rate_denominator
                  <> a.own_rate_numerator * a.rate_denominator) AS differed,
              count(*) FILTER (WHERE a.rate_numerator IS NOT NULL
                AND a.own_rate_numerator IS NULL) AS own_none,
              count(*) FILTER (WHERE a.rate_numerator IS NULL) AS not_a_rate
            FROM duty_answer a JOIN duty_lookup l ON l.id = a.lookup_id
            GROUP BY l.destination, a.charge
            ORDER BY l.destination, a.charge
            """
        )
        return await cur.fetchall()


type Comparison = Literal["differs", "not_a_rate", "own_none", "agrees"]


@dataclass(frozen=True, kw_only=True)
class AnswerRow:
    """One vendor answer beside our own row in force when it came."""

    vendor: DutyVendorName
    destination: CountryCode
    origin: CountryCode
    hs_code: HsCode
    charge: Charge
    formula: str
    note: str | None
    own_rate: Fraction | None
    own_line_no: int | None
    comparison: Comparison
    answered_at: datetime


@dataclass(frozen=True, kw_only=True)
class _VendorAnswerRow:
    vendor_name: DutyVendorName
    destination: CountryCode
    origin: CountryCode
    hs_code: HsCode
    charge: Charge
    formula: str
    note: str | None
    own_rate_numerator: int | None
    own_rate_denominator: int | None
    own_line_no: int | None
    answered_at: datetime
    comparison: str


async def vendor_answers(conn: Connection, limit: int) -> list[AnswerRow]:
    """The answers, differences first, then those that are not a plain
    rate, those we had no row for, and agreements; newest first in each."""
    async with conn.cursor(row_factory=class_row(_VendorAnswerRow)) as cur:
        await cur.execute(
            """
            SELECT l.vendor_name, l.destination, l.origin, l.hs_code, a.charge,
              a.formula, a.note, a.own_rate_numerator, a.own_rate_denominator,
              a.own_line_no, a.answered_at,
              CASE
                WHEN a.rate_numerator IS NULL THEN 'not_a_rate'
                WHEN a.own_rate_numerator IS NULL THEN 'own_none'
                WHEN a.rate_numerator * a.own_rate_denominator
                  = a.own_rate_numerator * a.rate_denominator THEN 'agrees'
                ELSE 'differs'
              END AS comparison
            FROM duty_answer a JOIN duty_lookup l ON l.id = a.lookup_id
            ORDER BY
              CASE
                WHEN a.rate_numerator IS NULL THEN 1
                WHEN a.own_rate_numerator IS NULL THEN 2
                WHEN a.rate_numerator * a.own_rate_denominator
                  = a.own_rate_numerator * a.rate_denominator THEN 3
                ELSE 0
              END,
              a.answered_at DESC, l.destination, l.origin, l.hs_code,
              l.vendor_name, a.charge
            LIMIT %(limit)s
            """,
            {"limit": limit},
        )
        found = await cur.fetchall()
    rows: list[AnswerRow] = []
    for row in found:
        rows.append(
            AnswerRow(
                vendor=row.vendor_name,
                destination=row.destination,
                origin=row.origin,
                hs_code=row.hs_code,
                charge=row.charge,
                formula=row.formula,
                note=row.note,
                own_rate=_fraction(row.own_rate_numerator, row.own_rate_denominator),
                own_line_no=row.own_line_no,
                comparison=_comparison(row.comparison),
                answered_at=row.answered_at,
            )
        )
    return rows


def _comparison(text: str) -> Comparison:
    match text:
        case "differs" | "not_a_rate" | "own_none" | "agrees":
            return text
        case _:
            raise AssertionError(f"comparison {text!r} from our own query")

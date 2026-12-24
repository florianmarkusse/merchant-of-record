"""The stored quote (docs/design-quote.md §5, 4d-2; design-architecture §8):
immutable, with every part exact and rounded, and the inputs it used.

`stored_from` is the pure projection of a built `Quote` into what is
stored; `read_quote` gives the same record back, which a property checks.
"""

from dataclasses import dataclass
from datetime import datetime
from fractions import Fraction

from postgresql_kit.rows import fetch_all
from psycopg.rows import class_row

from mor.checkout.records import QuoteState
from mor.db.connect import Connection
from mor.ids import (
    CheckoutAddressId,
    CheckoutSessionId,
    DutyLookupId,
    MarketLoadId,
    QuoteId,
    ServiceCode,
    ShippingPriceLookupId,
)
from mor.markets.records import Collector, ServiceTier, Standing
from mor.money.amount import Money
from mor.money.currency import Currency
from mor.money.rounding import RoundingMode
from mor.quote.build import Part, Quote, TransitDays
from mor.quote.groups import PartKind
from mor.quote.refusals import RefusalCode
from mor.quote.shipping import NotOfferedReason


@dataclass(frozen=True, kw_only=True)
class StoredOption:
    key: str
    service: ServiceCode
    service_name: str
    tier: ServiceTier
    transit: TransitDays | None
    total_minor: int
    standing: Standing
    parts: tuple[Part, ...]  # shipping, then duties and taxes


@dataclass(frozen=True)
class StoredNotOffered:
    """A route left out of the quote."""

    key: str  # the route's: its card, or `live:<service>`
    reason: NotOfferedReason


@dataclass(frozen=True)
class QuoteInputs:
    """The vendor answers the quote used."""

    duty_lookups: tuple[DutyLookupId, ...]
    price_lookups: tuple[ShippingPriceLookupId, ...]


@dataclass(frozen=True, kw_only=True)
class MadeQuote:
    id: QuoteId
    session_id: CheckoutSessionId
    address_id: CheckoutAddressId
    load_id: MarketLoadId
    made_at: datetime
    valid_until: datetime
    currency: Currency
    goods: tuple[Part, ...]  # each line's price, then the fees
    options: tuple[StoredOption, ...]  # cheapest first
    return_window_days: int
    placeholders: tuple[str, ...]
    not_offered: tuple[StoredNotOffered, ...]
    inputs: QuoteInputs


@dataclass(frozen=True, kw_only=True)
class RefusedQuote:
    id: QuoteId
    session_id: CheckoutSessionId
    address_id: CheckoutAddressId
    load_id: MarketLoadId
    made_at: datetime
    code: RefusalCode
    message: str


type StoredQuote = MadeQuote | RefusedQuote


def _in_quote_currency(part: Part, currency: Currency) -> Part:
    # A part row keeps only the minor amount: its currency is the quote's.
    assert part.amount.currency == currency, part
    return part


def stored_from(
    quote: Quote,
    quote_id: QuoteId,
    session_id: CheckoutSessionId,
    address_id: CheckoutAddressId,
    load_id: MarketLoadId,
    made_at: datetime,
    valid_until: datetime,
    inputs: QuoteInputs,
) -> MadeQuote:
    """What is stored of a built quote. Pure."""
    goods: list[Part] = []
    for part in quote.goods:
        goods.append(_in_quote_currency(part, quote.currency))
    options: list[StoredOption] = []
    for option in quote.options:
        parts: list[Part] = []
        for part in option.parts:
            parts.append(_in_quote_currency(part, quote.currency))
        options.append(
            StoredOption(
                key=option.key,
                service=option.service,
                service_name=option.service_name,
                tier=option.tier,
                transit=option.transit_days,
                total_minor=option.total.amount_minor,
                standing=option.standing,
                parts=tuple(parts),
            )
        )
    not_offered: list[StoredNotOffered] = []
    for refused in quote.not_offered:
        not_offered.append(StoredNotOffered(refused.key, refused.reason))
    return MadeQuote(
        id=quote_id,
        session_id=session_id,
        address_id=address_id,
        load_id=load_id,
        made_at=made_at,
        valid_until=valid_until,
        currency=quote.currency,
        goods=tuple(goods),
        options=tuple(options),
        return_window_days=quote.return_window_days,
        placeholders=quote.placeholders,
        not_offered=tuple(not_offered),
        inputs=inputs,
    )


async def _insert_part(
    conn: Connection,
    quote_id: QuoteId,
    option_no: int | None,
    part_no: int,
    part: Part,
) -> None:
    collector = None if part.collector is None else part.collector.value
    await conn.execute(
        """
        INSERT INTO quote_part
          (quote_id, option_no, part_no, kind, label, line, exact_numerator,
           exact_denominator, amount_minor, rounding, collector, source)
        VALUES (%(quote_id)s, %(option_no)s, %(part_no)s, %(kind)s, %(label)s, %(line)s,
                %(exact_numerator)s, %(exact_denominator)s, %(amount_minor)s,
                %(rounding)s, %(collector)s, %(source)s)
        """,
        {
            "quote_id": quote_id,
            "option_no": option_no,
            "part_no": part_no,
            "kind": part.kind.value,
            "label": part.label,
            "line": part.line,
            "exact_numerator": part.exact.numerator,
            "exact_denominator": part.exact.denominator,
            "amount_minor": part.amount.amount_minor,
            "rounding": part.mode.value,
            "collector": collector,
            "source": part.source,
        },
    )


async def store_made(conn: Connection, made: MadeQuote) -> None:
    """Never commits."""
    await conn.execute(
        """
        INSERT INTO quote
          (id, session_id, address_id, market_load_id, state, made_at, currency,
           valid_until, return_window_days)
        VALUES (%(id)s, %(session_id)s, %(address_id)s, %(market_load_id)s, %(state)s,
                %(made_at)s, %(currency)s, %(valid_until)s,
                %(return_window_days)s)
        """,
        {
            "id": made.id,
            "session_id": made.session_id,
            "address_id": made.address_id,
            "market_load_id": made.load_id,
            "state": QuoteState.MADE,
            "made_at": made.made_at,
            "currency": made.currency.value,
            "valid_until": made.valid_until,
            "return_window_days": made.return_window_days,
        },
    )
    for part_no, part in enumerate(made.goods):
        await _insert_part(conn, made.id, None, part_no, part)
    for option_no, option in enumerate(made.options):
        transit_min: int | None = None
        transit_max: int | None = None
        if option.transit is not None:
            transit_min = option.transit.low
            transit_max = option.transit.high
        await conn.execute(
            """
            INSERT INTO quote_option
              (quote_id, option_no, key, service, service_name, tier,
               transit_min, transit_max, total_minor, standing)
            VALUES (%(quote_id)s, %(option_no)s, %(key)s, %(service)s, %(service_name)s,
                    %(tier)s, %(transit_min)s, %(transit_max)s, %(total_minor)s,
                    %(standing)s)
            """,
            {
                "quote_id": made.id,
                "option_no": option_no,
                "key": option.key,
                "service": option.service,
                "service_name": option.service_name,
                "tier": option.tier.value,
                "transit_min": transit_min,
                "transit_max": transit_max,
                "total_minor": option.total_minor,
                "standing": option.standing.value,
            },
        )
        for part_no, part in enumerate(option.parts):
            await _insert_part(conn, made.id, option_no, part_no, part)
    for placeholder_no, placeholder in enumerate(made.placeholders):
        await conn.execute(
            """
            INSERT INTO quote_placeholder (quote_id, placeholder_no, key)
            VALUES (%(quote_id)s, %(placeholder_no)s, %(key)s)
            """,
            {"quote_id": made.id, "placeholder_no": placeholder_no, "key": placeholder},
        )
    for not_offered_no, left_out in enumerate(made.not_offered):
        await conn.execute(
            """
            INSERT INTO quote_not_offered (quote_id, not_offered_no, key, reason)
            VALUES (%(quote_id)s, %(not_offered_no)s, %(key)s, %(reason)s)
            """,
            {
                "quote_id": made.id,
                "not_offered_no": not_offered_no,
                "key": left_out.key,
                "reason": left_out.reason,
            },
        )
    for lookup_id in made.inputs.duty_lookups:
        await conn.execute(
            "INSERT INTO quote_input (quote_id, duty_lookup_id)"
            " VALUES (%(quote_id)s, %(duty_lookup_id)s)",
            {"quote_id": made.id, "duty_lookup_id": lookup_id},
        )
    for lookup_id in made.inputs.price_lookups:
        await conn.execute(
            "INSERT INTO quote_input (quote_id, shipping_price_lookup_id)"
            " VALUES (%(quote_id)s, %(shipping_price_lookup_id)s)",
            {"quote_id": made.id, "shipping_price_lookup_id": lookup_id},
        )


async def store_refused(conn: Connection, refused: RefusedQuote) -> None:
    """Never commits."""
    await conn.execute(
        """
        INSERT INTO quote
          (id, session_id, address_id, market_load_id, state, made_at,
           refusal_code, refusal_message)
        VALUES (%(id)s, %(session_id)s, %(address_id)s, %(market_load_id)s, %(state)s,
                %(made_at)s, %(refusal_code)s, %(refusal_message)s)
        """,
        {
            "id": refused.id,
            "session_id": refused.session_id,
            "address_id": refused.address_id,
            "market_load_id": refused.load_id,
            "state": QuoteState.REFUSED,
            "made_at": refused.made_at,
            "refusal_code": refused.code,
            "refusal_message": refused.message,
        },
    )


@dataclass(frozen=True)
class _PlaceholderRow:
    key: str


@dataclass(frozen=True)
class _QuoteIdRow:
    id: QuoteId


@dataclass(frozen=True, kw_only=True)
class _QuoteRow:
    id: QuoteId
    session_id: CheckoutSessionId
    address_id: CheckoutAddressId
    market_load_id: MarketLoadId
    state: QuoteState
    made_at: datetime
    currency: Currency | None
    valid_until: datetime | None
    return_window_days: int | None
    refusal_code: str | None
    refusal_message: str | None


@dataclass(frozen=True, kw_only=True)
class _PartRow:
    option_no: int | None
    kind: PartKind
    label: str
    line: int | None
    exact_numerator: int
    exact_denominator: int
    amount_minor: int
    rounding: RoundingMode
    collector: Collector | None
    source: str


@dataclass(frozen=True)
class _QuoteInputRow:
    duty_lookup_id: DutyLookupId | None
    shipping_price_lookup_id: ShippingPriceLookupId | None


@dataclass(frozen=True, kw_only=True)
class _OptionRow:
    option_no: int
    key: str
    service: ServiceCode
    service_name: str
    tier: ServiceTier
    transit_min: int | None
    transit_max: int | None
    total_minor: int
    standing: Standing


REFUSAL_CODES: tuple[RefusalCode, ...] = (
    "country_not_supported",
    "country_closed",
    "classification_needed",
    "duty_rate_unavailable",
    "no_service_for_lane",
    "pricing_unavailable",
)


def _refusal_code(text: str) -> RefusalCode:
    for code in REFUSAL_CODES:
        if code == text:
            return code
    raise AssertionError(f"unknown refusal code {text!r}")


def _part(row: _PartRow, currency: Currency) -> Part:
    return Part(
        kind=row.kind,
        label=row.label,
        line=row.line,
        exact=Fraction(row.exact_numerator, row.exact_denominator),
        amount=Money(row.amount_minor, currency),
        mode=row.rounding,
        collector=row.collector,
        source=row.source,
    )


async def read_quote(conn: Connection, quote_id: QuoteId) -> StoredQuote | None:
    async with conn.cursor(row_factory=class_row(_QuoteRow)) as cur:
        await cur.execute(
            """
            SELECT id, session_id, address_id, market_load_id, state,
                   made_at, currency, valid_until, return_window_days,
                   refusal_code, refusal_message
            FROM quote WHERE id = %(quote_id)s
            """,
            {"quote_id": quote_id},
        )
        row = await cur.fetchone()
    if row is None:
        return None
    if row.state == QuoteState.REFUSED:
        assert row.refusal_code is not None and row.refusal_message is not None
        return RefusedQuote(
            id=row.id,
            session_id=row.session_id,
            address_id=row.address_id,
            load_id=row.market_load_id,
            made_at=row.made_at,
            code=_refusal_code(row.refusal_code),
            message=row.refusal_message,
        )
    assert row.currency is not None and row.valid_until is not None
    assert row.return_window_days is not None
    async with conn.cursor(row_factory=class_row(_PartRow)) as cur:
        await cur.execute(
            """
            SELECT option_no, kind, label, line, exact_numerator,
                   exact_denominator, amount_minor, rounding,
                   collector, source
            FROM quote_part WHERE quote_id = %(quote_id)s
            ORDER BY option_no NULLS FIRST, part_no
            """,
            {"quote_id": quote_id},
        )
        part_rows = await cur.fetchall()
    async with conn.cursor(row_factory=class_row(_OptionRow)) as cur:
        await cur.execute(
            """
            SELECT option_no, key, service, service_name, tier,
                   transit_min, transit_max, total_minor, standing
            FROM quote_option WHERE quote_id = %(quote_id)s ORDER BY option_no
            """,
            {"quote_id": quote_id},
        )
        option_rows = await cur.fetchall()
    goods: list[Part] = []
    by_option: dict[int, list[Part]] = {}
    for part_row in part_rows:
        if part_row.option_no is None:
            goods.append(_part(part_row, row.currency))
        else:
            by_option.setdefault(part_row.option_no, []).append(
                _part(part_row, row.currency)
            )
    options: list[StoredOption] = []
    for option_row in option_rows:
        transit: TransitDays | None = None
        if option_row.transit_min is not None and option_row.transit_max is not None:
            transit = TransitDays(option_row.transit_min, option_row.transit_max)
        options.append(
            StoredOption(
                key=option_row.key,
                service=option_row.service,
                service_name=option_row.service_name,
                tier=option_row.tier,
                transit=transit,
                total_minor=option_row.total_minor,
                standing=option_row.standing,
                parts=tuple(by_option.get(option_row.option_no, [])),
            )
        )
    placeholder_rows = await fetch_all(
        conn,
        "SELECT key FROM quote_placeholder WHERE quote_id = %(quote)s"
        " ORDER BY placeholder_no",
        {"quote": quote_id},
        _PlaceholderRow,
    )
    placeholders: list[str] = []
    for placeholder in placeholder_rows:
        placeholders.append(placeholder.key)
    async with conn.cursor(row_factory=class_row(StoredNotOffered)) as cur:
        await cur.execute(
            """
            SELECT key, reason FROM quote_not_offered
            WHERE quote_id = %(quote_id)s ORDER BY not_offered_no
            """,
            {"quote_id": quote_id},
        )
        not_offered = await cur.fetchall()
    async with conn.cursor(row_factory=class_row(_QuoteInputRow)) as cur:
        await cur.execute(
            """
            SELECT duty_lookup_id, shipping_price_lookup_id FROM quote_input
            WHERE quote_id = %(quote_id)s
            ORDER BY duty_lookup_id, shipping_price_lookup_id
            """,
            {"quote_id": quote_id},
        )
        inputs = await cur.fetchall()
    duty_lookups: list[DutyLookupId] = []
    price_lookups: list[ShippingPriceLookupId] = []
    for quote_input in inputs:
        if quote_input.duty_lookup_id is not None:
            duty_lookups.append(quote_input.duty_lookup_id)
        else:
            # A CHECK keeps exactly one of the two set.
            assert quote_input.shipping_price_lookup_id is not None
            price_lookups.append(quote_input.shipping_price_lookup_id)
    return MadeQuote(
        id=row.id,
        session_id=row.session_id,
        address_id=row.address_id,
        load_id=row.market_load_id,
        made_at=row.made_at,
        valid_until=row.valid_until,
        currency=row.currency,
        goods=tuple(goods),
        options=tuple(options),
        return_window_days=row.return_window_days,
        placeholders=tuple(placeholders),
        not_offered=tuple(not_offered),
        inputs=QuoteInputs(tuple(duty_lookups), tuple(price_lookups)),
    )


async def read_made_quote(conn: Connection, quote_id: QuoteId) -> MadeQuote:
    """A quote that a payment, an order or an invoice was made from: those
    only ever point at a made quote, so anything else is a bug."""
    quote = await read_quote(conn, quote_id)
    match quote:
        case MadeQuote():
            return quote
        case RefusedQuote() | None:
            raise AssertionError(f"quote {quote_id} is not a made quote: {quote!r}")


async def session_quotes(
    conn: Connection, session_id: CheckoutSessionId
) -> list[StoredQuote]:
    """Every quote of a session, newest first: for the staff page."""
    quote_ids = await fetch_all(
        conn,
        "SELECT id FROM quote WHERE session_id = %(session)s"
        " ORDER BY made_at DESC, id DESC",
        {"session": session_id},
        _QuoteIdRow,
    )
    found: list[StoredQuote] = []
    for quote_row in quote_ids:
        stored = await read_quote(conn, quote_row.id)
        assert stored is not None
        found.append(stored)
    return found

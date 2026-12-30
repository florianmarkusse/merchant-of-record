"""The quote flow (docs/design-quote.md §5, 4d-2; design-architecture §8,
"Waiting"): a buyer's address in, a stored quote or refusal out, or the
missing inputs asked for and waited on. Every step locks the session row
and decides under that lock; no step calls a vendor.

    open ──address──▶ quoting ──inputs held──▶ quoted
                         └──────refused──────▶ refused
    a new address (from open, quoting, quoted, refused) quotes again
    any of those ──expiry due, now >= expires_at──▶ expired
    quoted ──pay──▶ paying ──captured──▶ completed   (mor.payments, mor.orders)
    paying ──the attempt ended without money──▶ quoted, or expired if its
        time passed meanwhile (`end_payment`). `paying` never expires by
        itself: a payment made is always honoured.

A finished lookup is announced to the sessions waiting on it by
`notify_waiting`, which locks no session; each session then builds again
in `build_waiting`, under its own lock (one step locks one aggregate).
"""

import random
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta

from messaging_kit.outcome import Applied, ConsumerOutcome, Stale
from postgresql_kit.rows import fetch_all, one_value

from mor.audit import Actor, ActorKind
from mor.carriers.records import Parcel
from mor.checkout.addresses import Address
from mor.checkout.quotes import (
    MadeQuote,
    QuoteInputs,
    RefusedQuote,
    read_quote,
    store_made,
    store_refused,
    stored_from,
)
from mor.checkout.records import (
    MAX_ADDRESSES,
    CheckoutSession,
    LockedSession,
    SessionState,
    SoldLine,
)
from mor.checkout.sessions import (
    add_address,
    address_count,
    lock_session,
    read_address,
    set_session_state,
)
from mor.config import Environment
from mor.db.connect import Connection
from mor.duties.records import LookupState
from mor.ids import (
    ActorId,
    CheckoutAddressId,
    CheckoutSessionId,
    CountryCode,
    DutyLookupId,
    MarketLoadId,
    PaymentAttemptId,
    QuoteId,
    ShippingPriceLookupId,
    new_uuid7,
)
from mor.markets.fx import FxMissing
from mor.markets.store import load_in_force
from mor.merchants.ship_from import ship_from_in_force
from mor.messaging.facts import (
    CheckoutSessionExpiredV1,
    CheckoutSessionExpiryDueV1,
    DutyRateFoundV1,
    DutyRateNeedsPersonV1,
    DutyRateUnknownCodeV1,
    QuoteInputsArrivedV1,
    QuoteMadeV1,
    QuoteRefusedV1,
    QuoteRequestedV1,
    ShippingPriceFoundV1,
    ShippingPriceNeedsPersonV1,
    ShippingPriceNotServedV1,
)
from mor.messaging.store import append_fact
from mor.quote.build import (
    CountryClosed,
    InputsMissing,
    LineRateRefused,
    NoCurrency,
    NoFeeRule,
    NoReturnWindow,
    NoServiceForLane,
    Quote,
    QuoteLine,
    QuoteRequest,
    build_quote,
)
from mor.quote.inputs import (
    Asked,
    account_name,
    ask_missing,
    held_lookups,
    held_prices,
    still_open,
)
from mor.quote.refusals import Refusal, offered_in, refusal_of


QUOTE_VALID_FOR = timedelta(minutes=30)  # answered 19-Nov-2026
# Builds in one step when a lookup finishes between building and waiting;
# past this the step asks the worker to build again.
MAX_BUILD_ROUNDS = 3
FLOW = Actor(ActorKind.SYSTEM, ActorId("quote_flow"))

# The states a buyer may still give an address in, and that expire.
LIVE_STATES = (
    SessionState.OPEN,
    SessionState.QUOTING,
    SessionState.QUOTED,
    SessionState.REFUSED,
)


@dataclass(frozen=True)
class Quoted:
    quote_id: QuoteId


@dataclass(frozen=True)
class Refused:
    quote_id: QuoteId
    code: str


@dataclass(frozen=True)
class Waiting:
    pass


type Attempt = Quoted | Refused | Waiting


@dataclass(frozen=True)
class NoSession:
    pass


@dataclass(frozen=True)
class SessionOver:
    """Expired or canceled: no more quotes."""


@dataclass(frozen=True)
class TooManyAddresses:
    pass


@dataclass(frozen=True)
class NotRefreshable:
    """Nothing to refresh: no address, or the quote still holds."""


type SubmitResult = Attempt | NoSession | SessionOver | TooManyAddresses
type RefreshResult = Attempt | NoSession | SessionOver | NotRefreshable


def quote_request(
    lines: tuple[SoldLine, ...],
    parcel: Parcel,
    ship_from: CountryCode,
    country: CountryCode,
    now: datetime,
) -> QuoteRequest:
    """What a checkout and an estimate alike are priced from."""
    quoted: list[QuoteLine] = []
    for line in lines:
        quoted.append(
            QuoteLine(
                category=line.category,
                hs_code=line.customs.hs_code,
                origin=line.customs.origin_country,
                quantity=line.quantity,
                unit_price=line.unit_price,
            )
        )
    return QuoteRequest(
        origin=ship_from,
        destination=country,
        lines=tuple(quoted),
        parcel=parcel,
        on=now.date(),
        now=now,
    )


async def _refuse(
    conn: Connection,
    session: LockedSession,
    address_id: CheckoutAddressId,
    load_id: MarketLoadId,
    refusal: Refusal,
    actor: Actor,
    now: datetime,
    rng: random.Random,
) -> Refused:
    quote_id = QuoteId(new_uuid7(now, rng))
    await store_refused(
        conn,
        RefusedQuote(
            id=quote_id,
            session_id=session.id,
            address_id=address_id,
            load_id=load_id,
            made_at=now,
            code=refusal.code,
            message=refusal.message,
        ),
    )
    await set_session_state(conn, session, SessionState.REFUSED, address_id, quote_id)
    await append_fact(
        conn,
        QuoteRefusedV1(
            checkout_session_id=session.id, quote_id=quote_id, code=refusal.code
        ),
        actor,
        now,
        rng,
    )
    return Refused(quote_id, refusal.code)


async def _wait(
    conn: Connection,
    session: LockedSession,
    address_id: CheckoutAddressId,
    asked: Asked,
) -> Waiting:
    for lookup_id in asked.duty_lookups:
        await conn.execute(
            """
            INSERT INTO quote_wait (session_id, address_id, duty_lookup_id)
            VALUES (%(session_id)s, %(address_id)s, %(duty_lookup_id)s)
            ON CONFLICT DO NOTHING
            """,
            {
                "session_id": session.id,
                "address_id": address_id,
                "duty_lookup_id": lookup_id,
            },
        )
    for lookup_id in asked.price_lookups:
        await conn.execute(
            """
            INSERT INTO quote_wait (session_id, address_id, shipping_price_lookup_id)
            VALUES (%(session_id)s, %(address_id)s, %(shipping_price_lookup_id)s)
            ON CONFLICT DO NOTHING
            """,
            {
                "session_id": session.id,
                "address_id": address_id,
                "shipping_price_lookup_id": lookup_id,
            },
        )
    await set_session_state(conn, session, SessionState.QUOTING, address_id, None)
    return Waiting()


def _inputs(quote: Quote, lookups_used: list[DutyLookupId]) -> QuoteInputs:
    """The answered duty lookups the quote read, and the carrier prices
    its options charge; sorted, as they are read back."""
    prices: set[ShippingPriceLookupId] = set()
    for option in quote.options:
        if option.live is not None:
            prices.add(option.live.lookup_id)
    return QuoteInputs(tuple(sorted(set(lookups_used))), tuple(sorted(prices)))


async def _attempt(
    conn: Connection,
    session: LockedSession,
    address_id: CheckoutAddressId,
    country: CountryCode,
    environment: Environment,
    actor: Actor,
    now: datetime,
    rng: random.Random,
) -> Attempt:
    """Build the quote for the session's address and decide: store it,
    store the refusal, or ask and wait. Under the session's lock."""
    loaded = await load_in_force(conn)
    assert loaded is not None, "an address is only taken with market data loaded"
    market = loaded.market
    # A session opens only for a merchant with one, and the rows are
    # append-only.
    ship_from = await ship_from_in_force(conn, session.merchant_id)
    assert ship_from is not None, f"no ship-from for {session.merchant_id}"
    request = quote_request(
        session.lines, session.parcel, ship_from.country, country, now
    )
    for _ in range(MAX_BUILD_ROUNDS):
        lookups = await held_lookups(conn, market, request)
        prices = await held_prices(
            conn, market, request.origin, country, request.parcel
        )
        result = build_quote(market, request, lookups, prices)
        match result:
            case Quote():
                offered = offered_in(result, environment)
                if isinstance(offered, Refusal):
                    return await _refuse(
                        conn,
                        session,
                        address_id,
                        loaded.load_id,
                        offered,
                        actor,
                        now,
                        rng,
                    )
                answered: list[DutyLookupId] = []
                for lookup in lookups.values():
                    if lookup.state == LookupState.ANSWERED:
                        answered.append(lookup.id)
                quote_id = QuoteId(new_uuid7(now, rng))
                made = stored_from(
                    offered,
                    quote_id,
                    session.id,
                    address_id,
                    loaded.load_id,
                    now,
                    now + QUOTE_VALID_FOR,
                    _inputs(offered, answered),
                )
                await store_made(conn, made)
                await set_session_state(
                    conn, session, SessionState.QUOTED, address_id, quote_id
                )
                await append_fact(
                    conn,
                    QuoteMadeV1(checkout_session_id=session.id, quote_id=quote_id),
                    actor,
                    now,
                    rng,
                )
                return Quoted(quote_id)
            case InputsMissing():
                asked = await ask_missing(conn, result, actor, now, rng)
                if not isinstance(asked, Asked):
                    refusal = Refusal(
                        code="pricing_unavailable",
                        message=(
                            f"pricing through {account_name(asked)} is not set up here"
                        ),
                        param=None,
                        ours=True,
                    )
                    return await _refuse(
                        conn,
                        session,
                        address_id,
                        loaded.load_id,
                        refusal,
                        actor,
                        now,
                        rng,
                    )
                if await still_open(conn, asked):
                    return await _wait(conn, session, address_id, asked)
                # One finished meanwhile: build again with it.
            case (
                CountryClosed()
                | NoCurrency()
                | FxMissing()
                | NoFeeRule()
                | NoReturnWindow()
                | LineRateRefused()
                | NoServiceForLane()
            ):
                return await _refuse(
                    conn,
                    session,
                    address_id,
                    loaded.load_id,
                    refusal_of(result, country),
                    actor,
                    now,
                    rng,
                )
    # Lookups kept finishing under this step: let the worker build again.
    await set_session_state(conn, session, SessionState.QUOTING, address_id, None)
    await append_fact(
        conn,
        QuoteInputsArrivedV1(checkout_session_id=session.id, address_id=address_id),
        actor,
        now,
        rng,
    )
    return Waiting()


def _over(session: CheckoutSession, now: datetime) -> bool:
    return session.state not in LIVE_STATES or now >= session.expires_at


def shown_as_over(session: CheckoutSession, now: datetime) -> bool:
    """For a page, even before the expiry step has run: the step decides the state under
    its lock, a page only reads the time. A session being paid or paid is never over."""
    if session.state in (SessionState.EXPIRED, SessionState.CANCELED):
        return True
    return session.state in LIVE_STATES and now >= session.expires_at


async def submit_address(
    conn: Connection,
    session_id: CheckoutSessionId,
    address: Address,
    environment: Environment,
    now: datetime,
    rng: random.Random,
) -> SubmitResult:
    """A buyer's address for the session, and its quote decided. Never
    commits."""
    session = await lock_session(conn, session_id)
    if session is None:
        return NoSession()
    if _over(session, now):
        return SessionOver()
    if await address_count(conn, session_id) >= MAX_ADDRESSES:
        return TooManyAddresses()
    address_id = await add_address(conn, session, address, now, rng)
    attempt = await _attempt(
        conn, session, address_id, address.country, environment, FLOW, now, rng
    )
    if isinstance(attempt, Waiting):
        await append_fact(
            conn,
            QuoteRequestedV1(checkout_session_id=session_id, address_id=address_id),
            FLOW,
            now,
            rng,
        )
    return attempt


async def refresh_quote(
    conn: Connection,
    session_id: CheckoutSessionId,
    environment: Environment,
    now: datetime,
    rng: random.Random,
) -> RefreshResult:
    """Quote the same address again once its quote no longer holds. Never
    commits."""
    session = await lock_session(conn, session_id)
    if session is None:
        return NoSession()
    if _over(session, now):
        return SessionOver()
    if session.state != SessionState.QUOTED or session.quote_id is None:
        return NotRefreshable()
    assert session.address_id is not None
    stored = await read_quote(conn, session.quote_id)
    if not isinstance(stored, MadeQuote) or now < stored.valid_until:
        return NotRefreshable()
    address = await read_address(conn, session.address_id)
    return await _attempt(
        conn, session, session.address_id, address.country, environment, FLOW, now, rng
    )


# The facts `quote_wait_notify` gets: a lookup's outcome.
type LookupFinished = (
    DutyRateFoundV1
    | DutyRateUnknownCodeV1
    | DutyRateNeedsPersonV1
    | ShippingPriceFoundV1
    | ShippingPriceNotServedV1
    | ShippingPriceNeedsPersonV1
)


@dataclass(frozen=True)
class _Waiting:
    session_id: CheckoutSessionId
    address_id: CheckoutAddressId


async def notify_waiting(
    conn: Connection, finished: LookupFinished, now: datetime, rng: random.Random
) -> ConsumerOutcome:
    """Consumer `quote_wait_notify`, on a lookup's outcome: tell each
    session waiting on it. Locks nothing: it only appends facts, and a
    session decides under its own lock when the fact arrives."""
    match finished:
        case (
            DutyRateFoundV1(duty_lookup_id=lookup_id)
            | DutyRateUnknownCodeV1(duty_lookup_id=lookup_id)
            | DutyRateNeedsPersonV1(duty_lookup_id=lookup_id)
        ):
            waiting = await fetch_all(
                conn,
                """
                SELECT DISTINCT session_id, address_id FROM quote_wait
                WHERE duty_lookup_id = %(lookup)s ORDER BY session_id, address_id
                """,
                {"lookup": lookup_id},
                _Waiting,
            )
        case (
            ShippingPriceFoundV1(shipping_price_lookup_id=lookup_id)
            | ShippingPriceNotServedV1(shipping_price_lookup_id=lookup_id)
            | ShippingPriceNeedsPersonV1(shipping_price_lookup_id=lookup_id)
        ):
            waiting = await fetch_all(
                conn,
                """
                SELECT DISTINCT session_id, address_id FROM quote_wait
                WHERE shipping_price_lookup_id = %(lookup)s
                ORDER BY session_id, address_id
                """,
                {"lookup": lookup_id},
                _Waiting,
            )
    for wait in waiting:
        await append_fact(
            conn,
            QuoteInputsArrivedV1(
                checkout_session_id=wait.session_id, address_id=wait.address_id
            ),
            FLOW,
            now,
            rng,
        )
    if not waiting:
        return Stale()
    return Applied()


async def build_waiting(
    conn: Connection,
    session: LockedSession | None,
    arrived: QuoteInputsArrivedV1,
    environment: Environment,
    now: datetime,
    rng: random.Random,
) -> ConsumerOutcome:
    """Consumer `quote_build`, the session locked: build again for a
    session still quoting the address the fact names. Anything else (a new
    address since, already quoted, expired) makes it a no-op, so a late or
    repeated fact is harmless."""
    address_id = arrived.address_id
    if (
        session is None
        or session.state != SessionState.QUOTING
        or session.address_id != address_id
        or _over(session, now)
    ):
        return Stale()
    address = await read_address(conn, address_id)
    await _attempt(
        conn, session, address_id, address.country, environment, FLOW, now, rng
    )
    return Applied()


async def expire_session(
    conn: Connection,
    session: LockedSession | None,
    due: CheckoutSessionExpiryDueV1,
    now: datetime,
    rng: random.Random,
) -> ConsumerOutcome:
    """Consumer `checkout_session_expire`, delivered at `expires_at`: expire
    the session if it is still live and its time has come, decided under
    its lock."""
    if session is None or session.state not in LIVE_STATES:
        return Stale()
    if now < session.expires_at:
        # Delivered early (a clock behind): try again at the time.
        await append_fact(conn, due, FLOW, now, rng, deliver_at=session.expires_at)
        return Stale()
    await set_session_state(
        conn, session, SessionState.EXPIRED, session.address_id, session.quote_id
    )
    await append_fact(
        conn, CheckoutSessionExpiredV1(checkout_session_id=session.id), FLOW, now, rng
    )
    return Applied()


async def end_payment(
    conn: Connection,
    session: LockedSession | None,
    ended: PaymentAttemptId,
    now: datetime,
    rng: random.Random,
) -> ConsumerOutcome:
    """Consumer `session_payment_ended`: an attempt ended without money
    taken, so the buyer may pay another way, or the session expires now if
    its time passed while it was paying. Decided under the session's
    lock, and only for the session's newest attempt: an earlier one's end,
    met again, must not end the payment open now. `ended` is the attempt
    that ended."""
    if session is None or session.state != SessionState.PAYING:
        return Stale()
    # Attempts are only made under this lock (`pay`), so the newest cannot
    # change while it is held.
    newest = await one_value(
        conn,
        "SELECT id FROM payment_attempt WHERE session_id = %(session)s"
        " ORDER BY number DESC LIMIT 1",
        {"session": session.id},
        uuid.UUID,
    )
    if newest != ended:
        return Stale()
    if now >= session.expires_at:
        await set_session_state(
            conn, session, SessionState.EXPIRED, session.address_id, session.quote_id
        )
        await append_fact(
            conn,
            CheckoutSessionExpiredV1(checkout_session_id=session.id),
            FLOW,
            now,
            rng,
        )
        return Applied()
    await set_session_state(
        conn, session, SessionState.QUOTED, session.address_id, session.quote_id
    )
    return Applied()

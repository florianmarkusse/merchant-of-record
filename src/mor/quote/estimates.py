"""A quote that is shown and not stored: for the API's estimates and a storefront's cart
(docs/design-quote.md §5, 4d-1; docs/design-storefront.md §6). What a vendor or carrier
has to be asked for is counted against the merchant's day."""

import random
from dataclasses import dataclass
from datetime import datetime

from mor.audit import Actor
from mor.config import Environment
from mor.db.connect import Connection
from mor.ids import MerchantId
from mor.markets.fx import FxMissing
from mor.markets.records import MarketSet
from mor.merchants.records import (
    DAILY_STOREFRONT_ASKS,
    DAILY_STOREFRONT_ASKS_UNAPPROVED,
    KybState,
    VendorAskSource,
)
from mor.merchants.vendor_asks import take_vendor_asks
from mor.quote.build import (
    CountryClosed,
    InputsMissing,
    LineRateRefused,
    NoCurrency,
    NoFeeRule,
    NoReturnWindow,
    NoServiceForLane,
    Quote,
    QuoteRequest,
    build_quote,
)
from mor.quote.inputs import (
    Asked,
    account_name,
    ask_missing,
    held_lookups,
    held_prices,
    new_asks,
)
from mor.quote.refusals import Refusal, no_account, offered_in, refusal_of


async def estimate(
    conn: Connection,
    market: MarketSet,
    request: QuoteRequest,
    environment: Environment,
) -> Quote | Refusal | InputsMissing:
    """From what we hold now; it asks nobody."""
    lookups = await held_lookups(conn, market, request)
    prices = await held_prices(
        conn, market, request.origin, request.destination, request.parcel
    )
    result = build_quote(market, request, lookups, prices)
    match result:
        case Quote():
            return offered_in(result, environment)
        case InputsMissing():
            return result
        case (
            CountryClosed()
            | NoCurrency()
            | FxMissing()
            | NoFeeRule()
            | NoReturnWindow()
            | LineRateRefused()
            | NoServiceForLane()
        ):
            return refusal_of(result, request.destination)


@dataclass(frozen=True)
class DayLimit:
    source: VendorAskSource
    asks: int  # new lookups per UTC day


def storefront_limit(kyb_state: KybState) -> DayLimit:
    match kyb_state:
        case KybState.APPROVED:
            asks = DAILY_STOREFRONT_ASKS
        case KybState.PENDING | KybState.SUSPENDED:
            asks = DAILY_STOREFRONT_ASKS_UNAPPROVED
    return DayLimit(VendorAskSource.STOREFRONT, asks)


@dataclass(frozen=True)
class LimitReached:
    """More new lookups than the day has left: none was asked."""


async def ask_within_limit(
    conn: Connection,
    merchant_id: MerchantId,
    limit: DayLimit,
    missing: InputsMissing,
    actor: Actor,
    now: datetime,
    rng: random.Random,
) -> Asked | LimitReached | Refusal:
    """Ask for all that is missing and count what is new. Anything but `Asked`: the
    caller rolls back, as some of it may be written. Never commits."""
    count = new_asks(missing)
    if count > 0:
        within = await take_vendor_asks(
            conn, merchant_id, limit.source, now.date(), count, limit.asks
        )
        if not within:
            return LimitReached()
    asked = await ask_missing(conn, missing, actor, now, rng)
    if not isinstance(asked, Asked):
        return no_account(account_name(asked))
    return asked

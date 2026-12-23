"""Properties of `build_quote` for any order (docs/design-quote.md §4, 4c-1;
conventions: fuzz every pure function with a property worth stating), on
the synthetic set and on the research files themselves:

- the parts sum to each option's total, in the quote's currency;
- every part is its exact value rounded by its named mode, so the
  rounding remainder is the difference and nothing else is lost;
- the merchant's price is never short: each goods part is at least the
  exact conversion of what the merchant asked;
- duties and taxes are never negative, the duty-paid fee is charged
  exactly when something is paid at the border, and options come
  cheapest first;
- with a service priced by its carrier (4c-2), each part the carrier gave
  is charged at its exact conversion, rounded up.
"""

import uuid
from datetime import UTC, date, datetime, timedelta
from fractions import Fraction

from hypothesis import given, strategies

from mor.carriers.records import (
    FinishedLookup,
    Parcel,
    PriceHeld,
    PricePart,
    PricePartKind,
    PriceQuestion,
    PriceState,
    StoredPrice,
)
from mor.duties.port import RateQuestion
from mor.duties.records import LookupState, StoredAnswer, VendorLookup
from mor.ids import (
    CarrierCode,
    CountryCode,
    DutyLookupId,
    DutyVendorName,
    GoodsCategory,
    HsCode,
    ServiceCode,
    ShippingPriceLookupId,
)
from mor.markets.fx import convert_minor
from mor.markets.load import MARKETS_DIR
from mor.markets.records import Charge, Collector, MarketSet
from mor.markets.source import parse, read_texts
from mor.money.amount import Money
from mor.money.currency import Currency
from mor.money.rounding import RoundingMode, round_fraction
from mor.quote.build import Quote, QuoteLine, QuoteRequest, build_quote
from mor.quote.groups import PartKind
from tests.quote.fixtures import live_market, quote_market


SYNTHETIC = quote_market()
LIVE = live_market()
NOW = datetime(2026, 11, 18, 9, 30, tzinfo=UTC)
_texts = read_texts(MARKETS_DIR)
assert not isinstance(_texts, list)
_research = parse(_texts)
assert not isinstance(_research, list)
RESEARCH: MarketSet = _research

HS_CODES = (None, HsCode("610910"), HsCode("640399"), HsCode("6910"))
PRICED_IN = (Currency.SGD, Currency.USD, Currency.VND, Currency.EUR, Currency.THB)


def _lookups(destinations: tuple[CountryCode, ...]) -> dict[RateQuestion, VendorLookup]:
    """An answered lookup for every combination the strategies make, so
    vendor-mode countries quote."""
    lookups: dict[RateQuestion, VendorLookup] = {}
    for destination in destinations:
        for hs_code in HS_CODES:
            if hs_code is None:
                continue
            question = RateQuestion(destination, CountryCode("VN"), hs_code)
            lookups[question] = VendorLookup(
                id=DutyLookupId(uuid.UUID(int=1)),
                vendor=DutyVendorName("zonos"),
                state=LookupState.ANSWERED,
                calls=1,
                detail=None,
                answers=(
                    StoredAnswer(
                        charge=Charge.DUTY,
                        formula="12%",
                        rate=Fraction(12, 100),
                        note=None,
                        hs_code_used=hs_code,
                        own_rate=None,
                        own_line_no=None,
                    ),
                    StoredAnswer(
                        charge=Charge.IMPORT_TAX,
                        formula="8%",
                        rate=Fraction(8, 100),
                        note=None,
                        hs_code_used=hs_code,
                        own_rate=None,
                        own_line_no=None,
                    ),
                ),
            )
    return lookups


# The countries open for apparel in the research files today.
RESEARCH_PLACES = (CountryCode("SG"), CountryCode("TH"))
RESEARCH_LOOKUPS = _lookups(RESEARCH_PLACES)

lines = strategies.lists(
    strategies.builds(
        QuoteLine,
        category=strategies.just(GoodsCategory("apparel")),
        hs_code=strategies.sampled_from(HS_CODES),
        origin=strategies.just("VN"),
        quantity=strategies.integers(min_value=1, max_value=20),
        unit_price=strategies.builds(
            Money,
            amount_minor=strategies.integers(min_value=0, max_value=50_000_000),
            currency=strategies.sampled_from(PRICED_IN),
        ),
    ),
    min_size=1,
    max_size=4,
)
# Mostly parcels the cards price (up to 2 kg in the synthetic set, 30 kg
# in the research cards), now and then one no card takes.
parcels = strategies.builds(
    Parcel,
    weight_g=strategies.one_of(
        strategies.integers(min_value=1, max_value=2_000),
        strategies.integers(min_value=1, max_value=40_000),
    ),
    length_mm=strategies.integers(min_value=10, max_value=400),
    width_mm=strategies.integers(min_value=10, max_value=300),
    height_mm=strategies.integers(min_value=5, max_value=200),
)
# From the research fee rules' start; the synthetic cards start 01-Jan-2026.
days = strategies.dates(min_value=date(2026, 11, 1), max_value=date(2027, 6, 30))
days_start = date(2026, 11, 18)


def _check(market: MarketSet, request: QuoteRequest, quote: Quote) -> None:
    for index, part in enumerate(quote.goods):
        assert part.amount.currency == quote.currency
        assert part.amount.amount_minor == round_fraction(part.exact, part.mode)
        if part.kind == PartKind.GOODS:
            line = request.lines[index]
            price = Money(
                line.unit_price.amount_minor * line.quantity, line.unit_price.currency
            )
            exact = convert_minor(market, price, quote.currency)
            assert isinstance(exact, Fraction)
            assert part.amount.amount_minor >= exact
    goods_total = 0
    for part in quote.goods:
        goods_total += part.amount.amount_minor
    previous: int | None = None
    for option in quote.options:
        total = goods_total
        at_border = False
        duty_paid = False
        for part in option.parts:
            assert part.amount.currency == quote.currency
            assert part.amount.amount_minor == round_fraction(part.exact, part.mode)
            assert part.exact >= 0
            total += part.amount.amount_minor
            if part.collector == Collector.BORDER:
                at_border = True
            if part.kind == PartKind.DUTY_PAID_FEE:
                duty_paid = True
        assert option.total == Money(total, quote.currency)
        if duty_paid:
            assert at_border
        if previous is not None:
            assert option.total.amount_minor >= previous
        previous = option.total.amount_minor


@given(
    destination=strategies.sampled_from(("SG", "SG", "TH", "TH", "DE")),
    order=lines,
    parcel=parcels,
    on=days,
)
def test_any_order_on_the_synthetic_set_quotes_consistently_or_is_refused(
    destination: CountryCode, order: list[QuoteLine], parcel: Parcel, on: date
) -> None:
    request = QuoteRequest(
        origin=CountryCode("VN"),
        destination=destination,
        lines=tuple(order),
        parcel=parcel,
        on=on,
        now=NOW,
    )
    result = build_quote(SYNTHETIC, request, _lookups((destination,)), {})
    if isinstance(result, Quote):
        _check(SYNTHETIC, request, result)


@given(
    destination=strategies.sampled_from(RESEARCH_PLACES),
    order=lines,
    parcel=parcels,
    on=days,
)
def test_any_order_on_the_research_files_quotes_consistently_or_is_refused(
    destination: CountryCode, order: list[QuoteLine], parcel: Parcel, on: date
) -> None:
    request = QuoteRequest(
        origin=CountryCode("VN"),
        destination=destination,
        lines=tuple(order),
        parcel=parcel,
        on=on,
        now=NOW,
    )
    result = build_quote(RESEARCH, request, RESEARCH_LOOKUPS, {})
    if isinstance(result, Quote):
        _check(RESEARCH, request, result)


carrier_parts = strategies.lists(
    strategies.builds(
        PricePart,
        kind=strategies.sampled_from(PricePartKind),
        name=strategies.sampled_from(("freight", "fuel", "peak")),
        amount_minor=strategies.integers(min_value=0, max_value=5_000_000),
    ),
    min_size=1,
    max_size=4,
)


@given(
    destination=strategies.sampled_from(("SG", "TH")),
    order=lines,
    parcel=parcels,
    parts=carrier_parts,
    currency=strategies.sampled_from((Currency.SGD, Currency.VND, Currency.USD)),
)
def test_any_carrier_price_quotes_consistently_with_each_part_charged(
    destination: CountryCode,
    order: list[QuoteLine],
    parcel: Parcel,
    parts: list[PricePart],
    currency: Currency,
) -> None:
    total = 0
    for part in parts:
        total += part.amount_minor
    price = StoredPrice(
        total=Money(total, currency),
        parts=tuple(parts),
        carrier_valid_until=None,
        own=None,
    )
    held = PriceHeld(
        FinishedLookup(
            id=ShippingPriceLookupId(uuid.UUID(int=2)),
            state=PriceState.ANSWERED,
            calls=1,
            detail=None,
            finished_at=NOW,
            usable_until=NOW + timedelta(hours=1),
            price=price,
        ),
        None,
    )
    question = PriceQuestion(
        carrier=CarrierCode("carrier"),
        service=ServiceCode("exp"),
        origin=CountryCode("VN"),
        destination=destination,
        parcel=parcel,
    )
    request = QuoteRequest(
        origin=CountryCode("VN"),
        destination=destination,
        lines=tuple(order),
        parcel=parcel,
        on=days_start,
        now=NOW,
    )
    result = build_quote(LIVE, request, _lookups((destination,)), {question: held})
    if not isinstance(result, Quote):
        return
    _check(LIVE, request, result)
    for option in result.options:
        if option.live is None:
            continue
        for index, part in enumerate(parts):
            charged = option.parts[index]
            exact = convert_minor(
                LIVE, Money(part.amount_minor, currency), result.currency
            )
            assert charged.exact == exact
            assert charged.mode == RoundingMode.CEILING

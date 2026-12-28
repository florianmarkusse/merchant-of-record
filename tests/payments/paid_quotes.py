"""Quotes a buyer paid, drawn: what the properties of the capture, the invoice and
the carrier's bill are about. Every amount is made up."""

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from fractions import Fraction

from hypothesis import strategies

from mor.checkout.quotes import MadeQuote, QuoteInputs, StoredOption
from mor.checkout.records import Customs, SoldLine
from mor.ids import (
    CheckoutAddressId,
    CheckoutSessionId,
    CountryCode,
    GoodsCategory,
    HsCode,
    MarketLoadId,
    MerchantSku,
    QuoteId,
    ServiceCode,
    SkuClassificationId,
)
from mor.markets.records import Collector, ServiceTier, Standing
from mor.money.amount import Money
from mor.money.currency import Currency
from mor.money.rounding import RoundingMode
from mor.quote.build import Part
from mor.quote.groups import PartKind


NOW = datetime(2026, 11, 18, 9, 30, tzinfo=UTC)


def _part(
    kind: PartKind, amount: int, line: int | None, collector: Collector | None
) -> Part:
    return Part(
        kind=kind,
        label=kind.value,
        line=line,
        exact=Fraction(amount),
        amount=Money(amount, Currency.SGD),
        mode=RoundingMode.HALF_EVEN,
        collector=collector,
        source="test",
    )


SHIPPING_KINDS = (PartKind.FREIGHT, PartKind.SURCHARGE, PartKind.FUEL)
TAX_KINDS = (
    PartKind.DUTY,
    PartKind.ADDITIONAL_DUTY,
    PartKind.CUSTOMS_FEE,
    PartKind.IMPORT_TAX,
    PartKind.OTHER_TAX,
)


@dataclass(frozen=True)
class PaidQuote:
    quote: MadeQuote
    lines: tuple[SoldLine, ...]


@strategies.composite
def paid_quotes(draw: strategies.DrawFn) -> PaidQuote:
    """A quote option in SGD whose parts sum to its total, for lines priced
    in SGD or in other currencies."""
    count = draw(strategies.integers(1, 4))
    lines: list[SoldLine] = []
    goods: list[Part] = []
    for number in range(count):
        currency = draw(
            strategies.sampled_from((Currency.SGD, Currency.USD, Currency.VND))
        )
        price = Money(draw(strategies.integers(0, 10**7)), currency)
        quantity = draw(strategies.integers(1, 5))
        lines.append(
            SoldLine(
                name="Item",
                quantity=quantity,
                unit_price=price,
                category=GoodsCategory("apparel"),
                merchant_sku=MerchantSku(f"ITEM-{number}"),
                customs=Customs(
                    description="Item",
                    origin_country=CountryCode("VN"),
                    weight_g=100,
                    hs_code=HsCode("610910"),
                    merchant_hs_code=None,
                ),
                # Pure: no row stands behind it.
                classification_id=SkuClassificationId(uuid.UUID(int=1)),
                maker_id=None,
                variant_id=None,
            )
        )
        goods.append(
            _part(PartKind.GOODS, draw(strategies.integers(0, 10**8)), number, None)
        )
    for kind in (PartKind.PSP_FEE, PartKind.FX, PartKind.MOR_MARGIN):
        goods.append(_part(kind, draw(strategies.integers(0, 10**6)), None, None))
    option_parts: list[Part] = []
    for kind in draw(
        strategies.lists(
            strategies.sampled_from(SHIPPING_KINDS + (PartKind.DUTY_PAID_FEE,)),
            max_size=4,
        )
    ):
        option_parts.append(
            _part(kind, draw(strategies.integers(0, 10**6)), None, None)
        )
    for kind in draw(strategies.lists(strategies.sampled_from(TAX_KINDS), max_size=4)):
        collector = draw(strategies.sampled_from((Collector.BORDER, Collector.SELLER)))
        taxed = draw(strategies.none() | strategies.integers(0, count - 1))
        option_parts.append(
            _part(kind, draw(strategies.integers(0, 10**6)), taxed, collector)
        )
    total = sum(part.amount.amount_minor for part in goods + option_parts)
    if total == 0:
        option_parts.append(_part(PartKind.FREIGHT, 1, None, None))
        total = 1
    option = StoredOption(
        key="opt",
        service=ServiceCode("exp"),
        service_name="Express",
        tier=ServiceTier.EXPRESS,
        transit=None,
        total_minor=total,
        standing=Standing.AGREED,
        parts=tuple(option_parts),
    )
    quote = MadeQuote(
        id=QuoteId(uuid.UUID(int=2)),
        session_id=CheckoutSessionId(uuid.UUID(int=3)),
        address_id=CheckoutAddressId(uuid.UUID(int=4)),
        load_id=MarketLoadId(uuid.UUID(int=5)),
        made_at=NOW,
        valid_until=NOW,
        currency=Currency.SGD,
        goods=tuple(goods),
        options=(option,),
        return_window_days=14,
        placeholders=(),
        not_offered=(),
        inputs=QuoteInputs((), ()),
    )
    return PaidQuote(quote, tuple(lines))

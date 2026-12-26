"""A credit note's lines, from what a refund gives back of each order line
(docs/design-refunds.md §6). Pure.

They are the invoice's own lines, in its words and its order, for the amount given
back: a goods line with the units refunded, then shipping, tax and what was paid at
the border. A refund holds one amount of tax for an order line; where the invoice
has several charges for it, `allocate` shares that amount by them.
"""

from collections.abc import Sequence

from mor.checkout.quotes import MadeQuote
from mor.checkout.records import SoldLine
from mor.invoices.lines import charge_line, goods_line, shipping_line
from mor.invoices.records import InvoiceLine
from mor.markets.records import Collector
from mor.money.amount import Money
from mor.money.rounding import allocate
from mor.quote.build import Part
from mor.refunds.amounts import RefundPart


def _charges(
    quote: MadeQuote,
    option_no: int,
    sold: tuple[SoldLine, ...],
    line: int | None,
    collector: Collector,
    amount_minor: int,
) -> list[InvoiceLine]:
    if amount_minor == 0:
        return []
    charged: list[Part] = []
    weights: list[int] = []
    for part in quote.options[option_no].parts:
        # Only a duty or a tax has a collector.
        if part.line == line and part.collector == collector:
            charged.append(part)
            weights.append(part.amount.amount_minor)
    lines: list[InvoiceLine] = []
    shares = allocate(Money(amount_minor, quote.currency), weights)
    for part, share in zip(charged, shares, strict=True):
        if share.amount_minor != 0:
            lines.append(charge_line(part, sold, share.amount_minor))
    return lines


def credit_lines(
    quote: MadeQuote,
    option_no: int,
    sold: tuple[SoldLine, ...],
    parts: Sequence[RefundPart],
) -> tuple[InvoiceLine, ...]:
    """They add up to what the refund gives back."""
    lines: list[InvoiceLine] = []
    tax: list[InvoiceLine] = []
    border: list[InvoiceLine] = []
    shipping = 0
    for part in parts:
        share = part.share
        if part.line is not None and part.units is not None:
            goods = share.goods + share.fees + share.conversion_fee
            lines.append(goods_line(sold[part.line], part.units, goods))
        shipping += share.shipping + share.duty_paid_fee
        tax.extend(
            _charges(quote, option_no, sold, part.line, Collector.SELLER, share.tax)
        )
        border.extend(
            _charges(quote, option_no, sold, part.line, Collector.BORDER, share.border)
        )
    if shipping != 0:
        lines.append(shipping_line(quote.options[option_no], shipping))
    return (*lines, *tax, *border)

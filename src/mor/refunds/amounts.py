"""What a refund gives back (docs/design-refunds.md §3). Pure.

An order line's share is its goods line on the invoice (`mor.invoices.lines`), split
into the merchant's price, our fees and the conversion fee, and its own duty and
tax. What belongs to no line (shipping, a charge per parcel) goes back with the
order's last unit.

Each refund is the share of the units refunded so far, less what was refunded
before. So the parts of a line add up to its share in any order, and all of them
to what the capture collected.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from fractions import Fraction

from mor.checkout.quotes import MadeQuote
from mor.checkout.records import SoldLine
from mor.invoices.lines import invoice_lines
from mor.invoices.records import InvoiceSection
from mor.markets.records import Collector
from mor.money.amount import Money
from mor.money.rounding import RoundingMode, allocate, round_fraction
from mor.quote.build import Part
from mor.quote.groups import PartKind


SHARE_ROUNDING = RoundingMode.HALF_EVEN


@dataclass(frozen=True, kw_only=True)
class Share:
    """Minor units of the order's currency, by what they were charged for."""

    goods: int = 0  # the merchant's price
    fees: int = 0  # the estimated PSP fee and our margin
    conversion_fee: int = 0
    shipping: int = 0
    duty_paid_fee: int = 0  # the carrier's, for paying at the border
    border: int = 0  # duty and tax paid at the border
    tax: int = 0  # what we collect ourselves


def total_of(share: Share) -> int:
    return (
        share.goods
        + share.fees
        + share.conversion_fee
        + share.shipping
        + share.duty_paid_fee
        + share.border
        + share.tax
    )


def plus(first: Share, second: Share) -> Share:
    return Share(
        goods=first.goods + second.goods,
        fees=first.fees + second.fees,
        conversion_fee=first.conversion_fee + second.conversion_fee,
        shipping=first.shipping + second.shipping,
        duty_paid_fee=first.duty_paid_fee + second.duty_paid_fee,
        border=first.border + second.border,
        tax=first.tax + second.tax,
    )


def _charge(part: Part) -> Share:
    """A part of the shipping option, as a share of its own."""
    amount = part.amount.amount_minor
    match part.kind:
        case PartKind.FREIGHT | PartKind.SURCHARGE | PartKind.FUEL:
            return Share(shipping=amount)
        case PartKind.DUTY_PAID_FEE:
            return Share(duty_paid_fee=amount)
        case (
            PartKind.DUTY
            | PartKind.ADDITIONAL_DUTY
            | PartKind.CUSTOMS_FEE
            | PartKind.IMPORT_TAX
            | PartKind.OTHER_TAX
        ):
            match part.collector:
                case Collector.BORDER:
                    return Share(border=amount)
                case Collector.SELLER:
                    return Share(tax=amount)
                case None:
                    raise AssertionError(f"{part.kind} part without a collector")
        case PartKind.GOODS | PartKind.PSP_FEE | PartKind.FX | PartKind.MOR_MARGIN:
            raise AssertionError(f"an option holds a {part.kind} part")


@dataclass(frozen=True)
class OrderShares:
    lines: tuple[Share, ...]  # one per order line, all its units
    rest: Share  # what belongs to no line


def order_shares(
    quote: MadeQuote, option_no: int, sold: tuple[SoldLine, ...]
) -> OrderShares:
    """Everything the capture collected, by order line."""
    prices = [0] * len(sold)
    conversion = 0
    for part in quote.goods:
        if part.kind == PartKind.GOODS:
            assert part.line is not None, "a goods part names its line"
            prices[part.line] += part.amount.amount_minor
        elif part.kind == PartKind.FX:
            conversion += part.amount.amount_minor
    # What each line's invoice amount holds above the merchant's price: never
    # negative, as `allocate` shares out the prices and more by those prices.
    added: list[int] = []
    for line in invoice_lines(quote, option_no, sold):
        if line.section == InvoiceSection.GOODS:
            added.append(line.amount_minor - prices[len(added)])
    conversions = [0] * len(sold)
    if conversion > 0:
        # By what each line has above its price, so no line gets more than that.
        shared = allocate(Money(conversion, quote.currency), added)
        for number, share in enumerate(shared):
            conversions[number] = share.amount_minor
    lines: list[Share] = []
    for number, price in enumerate(prices):
        lines.append(
            Share(
                goods=price,
                fees=added[number] - conversions[number],
                conversion_fee=conversions[number],
            )
        )
    rest = Share()
    for part in quote.options[option_no].parts:
        if part.line is None:
            rest = plus(rest, _charge(part))
        else:
            lines[part.line] = plus(lines[part.line], _charge(part))
    return OrderShares(tuple(lines), rest)


@dataclass(frozen=True)
class RefundedLine:
    """An order line's units refunded so far, and what they gave back."""

    units: int
    share: Share


@dataclass(frozen=True, kw_only=True)
class RefundPart:
    line: int | None  # None: what goes back with the last unit
    units: int | None
    share: Share


def _so_far(amount: int, refunded: Fraction) -> int:
    return round_fraction(amount * refunded, SHARE_ROUNDING)


def _part_of(whole: Share, sold: int, before: RefundedLine, units: int) -> Share:
    refunded = Fraction(before.units + units, sold)
    return Share(
        goods=_so_far(whole.goods, refunded) - before.share.goods,
        fees=_so_far(whole.fees, refunded) - before.share.fees,
        conversion_fee=(
            _so_far(whole.conversion_fee, refunded) - before.share.conversion_fee
        ),
        border=_so_far(whole.border, refunded) - before.share.border,
        tax=_so_far(whole.tax, refunded) - before.share.tax,
    )


def refund_parts(
    shares: OrderShares,
    sold: tuple[SoldLine, ...],
    before: Sequence[RefundedLine],
    units: Sequence[int],
) -> tuple[RefundPart, ...]:
    """`before` and `units` have one entry per order line; 0 units leave a line out.
    The caller has checked that no line gives back more units than are left."""
    parts: list[RefundPart] = []
    all_back = True
    for number, line in enumerate(sold):
        back = before[number].units + units[number]
        assert back <= line.quantity, (number, back)
        if back < line.quantity:
            all_back = False
        if units[number] > 0:
            share = _part_of(
                shares.lines[number], line.quantity, before[number], units[number]
            )
            parts.append(RefundPart(line=number, units=units[number], share=share))
    if all_back and parts and total_of(shares.rest) > 0:
        parts.append(RefundPart(line=None, units=None, share=shares.rest))
    return tuple(parts)

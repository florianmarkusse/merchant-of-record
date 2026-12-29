"""A refund's journal entries (docs/design-refunds.md §5). Pure.

on request, in the buyer's currency:
  Dr tax_payable:{country}                the tax we collected on it
  Dr shipping_payable, duties_payable     only when cancelled before pickup
  Dr fx_fee_collected                     its conversion fee, when it is the merchant's
  Dr merchant_payable or refund_borne     the rest
  Cr refund_payable:{psp account}         the refund

What the merchant bears in another currency goes through `fx_position`: the goods at
the exact price the capture credited, the rest as `Passed` says.

an order cancelled after earlier refunds: what those gave back of what we held for
the carrier, whom it is not owed any more, goes to whoever bore it
  Dr shipping_payable, duties_payable
  Cr merchant_payable or refund_borne

a second capture:
  Dr psp_clearing:{psp account}           what the PSP took
  Cr refund_payable:{psp account}         the same

each try the PSP paid, and the reverse when its money came back:
  Dr refund_payable:{psp account}
  Cr psp_clearing:{psp account}
"""

import random
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from fractions import Fraction

from mor.audit import Actor
from mor.checkout.records import SoldLine
from mor.ids import (
    CarrierCode,
    CountryCode,
    JournalKey,
    MerchantId,
    OrderId,
    PspAccountId,
    RefundId,
)
from mor.ledger.account import (
    Account,
    DutiesPayable,
    FxFeeCollected,
    FxPosition,
    MerchantPayable,
    PspClearing,
    RefundBorne,
    RefundPayable,
    ShippingPayable,
    TaxPayable,
)
from mor.ledger.entry import JournalEntry, Line, build_entry, credit, debit, post
from mor.money.amount import Money, negated
from mor.money.convert import converted_minor
from mor.money.currency import Currency
from mor.money.rounding import RoundingMode
from mor.refunds.amounts import RefundPart, Share, plus, total_of
from mor.refunds.records import OrderRefundReason, RefundBearer, bearer_of, never_sent


PASSING_ROUNDING = RoundingMode.HALF_EVEN


@dataclass(frozen=True)
class Passed:
    """What the merchant bears besides the goods: in the order's currency, and in
    that of the order's first line. Either may come to nothing."""

    of_refund: Money
    merchant: Money


def sum_of(parts: Sequence[RefundPart]) -> Share:
    summed = Share()
    for part in parts:
        summed = plus(summed, part.share)
    return summed


def besides_goods(reason: OrderRefundReason, share: Share) -> int:
    """What the merchant bears of a refund besides the goods, when it is the
    merchant's (§4): not the tax we collected, never the conversion fee, and not
    what we still hold for the carrier."""
    borne = share.fees
    if not never_sent(reason):
        borne += share.shipping + share.duty_paid_fee + share.border
    return borne


def passed_on(borne: Money, before: Passed, rate: Fraction) -> Passed:
    """`before`: what earlier refunds of the order passed on. Converted so far, less
    what was converted before, so the parts add up to the whole. `rate`: units of
    the merchant's currency per unit of the order's."""
    to = before.merchant.currency
    so_far = Money(before.of_refund.amount_minor + borne.amount_minor, borne.currency)
    converted = converted_minor(so_far, to, rate, PASSING_ROUNDING)
    return Passed(borne, Money(converted - before.merchant.amount_minor, to))


@dataclass(frozen=True, kw_only=True)
class OrderScope:
    """The order, and whose accounts its capture was booked on."""

    order_id: OrderId
    psp_account_id: PspAccountId
    merchant_id: MerchantId
    country: CountryCode
    carrier: CarrierCode


@dataclass(frozen=True)
class _Balance:
    account: Account
    currency: Currency


def request_entry(
    refund_id: RefundId,
    reason: OrderRefundReason,
    parts: Sequence[RefundPart],
    sold: tuple[SoldLine, ...],
    currency: Currency,
    passed: Passed | None,
    scope: OrderScope,
    actor: Actor,
    now: datetime,
    rng: random.Random,
) -> JournalEntry:
    """`passed`: None when the refund is ours."""
    sums: dict[_Balance, int] = {}

    def add(account: Account, amount: Money) -> None:
        key = _Balance(account, amount.currency)
        sums[key] = sums.get(key, 0) + amount.amount_minor

    share = sum_of(parts)
    total = total_of(share)
    add(TaxPayable(scope.country), Money(share.tax, currency))
    match bearer_of(reason):
        case RefundBearer.OURS:
            assert passed is None, refund_id
            add(RefundBorne(), Money(total - share.tax, currency))
        case RefundBearer.MERCHANT:
            assert passed is not None, refund_id
            if never_sent(reason):
                add(ShippingPayable(scope.carrier), Money(share.shipping, currency))
                held = share.duty_paid_fee + share.border
                add(DutiesPayable(scope.carrier), Money(held, currency))
            add(FxFeeCollected(), Money(share.conversion_fee, currency))
            seller = MerchantPayable(scope.merchant_id)
            for part in parts:
                if part.line is None or part.units is None:
                    continue
                goods = Money(part.share.goods, currency)
                price = sold[part.line].unit_price
                if price.currency == currency:
                    add(seller, goods)
                    continue
                exact = price.amount_minor * part.units
                add(FxPosition(), goods)
                add(FxPosition(), Money(-exact, price.currency))
                add(seller, Money(exact, price.currency))
            if passed.merchant.currency == currency:
                add(seller, passed.of_refund)
            else:
                converted = passed.merchant
                add(FxPosition(), passed.of_refund)
                add(FxPosition(), negated(converted))
                add(seller, converted)
    add(RefundPayable(scope.psp_account_id), Money(-total, currency))
    lines: list[Line] = []
    for balance, amount in sums.items():
        if amount != 0:
            lines.append(Line(balance.account, Money(amount, balance.currency)))
    return build_entry(
        JournalKey(f"refund:{refund_id}"),
        f"refund {refund_id}: {reason.value}",
        now,
        actor,
        lines,
        now,
        rng,
        order_id=scope.order_id,
    )


@dataclass(frozen=True, kw_only=True)
class Released:
    """Of the refunds of a cancelled order made before it was: what they gave back
    of what we held for the carrier, in the order's currency."""

    shipping: int
    duties: int
    ours: int  # of the two, what we bore
    merchant: Passed | None  # the rest, negative: the merchant is given it back


def released_key(order_id: OrderId) -> JournalKey:
    return JournalKey(f"cancelled:{order_id}")


def released_entry(
    order_id: OrderId,
    released: Released,
    currency: Currency,
    carrier: CarrierCode,
    merchant_id: MerchantId,
    actor: Actor,
    now: datetime,
    rng: random.Random,
) -> JournalEntry:
    lines: list[Line] = []
    post(lines, ShippingPayable(carrier), Money(released.shipping, currency))
    post(lines, DutiesPayable(carrier), Money(released.duties, currency))
    post(lines, RefundBorne(), Money(-released.ours, currency))
    if released.merchant is not None:
        given = released.merchant
        if given.merchant.currency != currency:
            post(lines, FxPosition(), given.of_refund)
            post(lines, FxPosition(), negated(given.merchant))
        post(lines, MerchantPayable(merchant_id), given.merchant)
    return build_entry(
        released_key(order_id),
        f"order {order_id} cancelled: held for the carrier, refunded before",
        now,
        actor,
        lines,
        now,
        rng,
        order_id=order_id,
    )


def second_capture_entry(
    refund_id: RefundId,
    psp_account_id: PspAccountId,
    captured: Money,
    actor: Actor,
    now: datetime,
    rng: random.Random,
) -> JournalEntry:
    return build_entry(
        JournalKey(f"refund:{refund_id}"),
        f"refund {refund_id}: a capture without an order",
        now,
        actor,
        [
            debit(PspClearing(psp_account_id), captured),
            credit(RefundPayable(psp_account_id), captured),
        ],
        now,
        rng,
    )


def paid_entry(
    refund_id: RefundId,
    number: int,
    psp_account_id: PspAccountId,
    amount: Money,
    paid_at: datetime,
    actor: Actor,
    now: datetime,
    rng: random.Random,
) -> JournalEntry:
    """Try `number` paid the buyer."""
    return build_entry(
        JournalKey(f"refund-paid:{refund_id}:{number}"),
        f"try {number} of refund {refund_id} paid",
        paid_at,
        actor,
        [
            debit(RefundPayable(psp_account_id), amount),
            credit(PspClearing(psp_account_id), amount),
        ],
        now,
        rng,
    )


def returned_entry(
    refund_id: RefundId,
    number: int,
    psp_account_id: PspAccountId,
    amount: Money,
    returned_at: datetime,
    actor: Actor,
    now: datetime,
    rng: random.Random,
) -> JournalEntry:
    """What try `number` paid came back: the buyer is owed it again."""
    return build_entry(
        JournalKey(f"refund-returned:{refund_id}:{number}"),
        f"try {number} of refund {refund_id} came back",
        returned_at,
        actor,
        [
            debit(PspClearing(psp_account_id), amount),
            credit(RefundPayable(psp_account_id), amount),
        ],
        now,
        rng,
    )

"""Properties of a refund's amount, entries and states (docs/design-refunds.md §3 to
§5), over drawn quotes refunded in drawn steps."""

import random
import uuid
from dataclasses import dataclass
from fractions import Fraction

import pytest
from hypothesis import given, strategies

from mor.audit import Actor, ActorKind
from mor.ids import (
    ActorId,
    CarrierCode,
    CountryCode,
    MerchantId,
    OrderId,
    PaymentAttemptId,
    PspAccountId,
    PspIdempotencyKey,
    PspRefundId,
    RefundId,
    RefundRequestId,
    SkuClassificationId,
)
from mor.invoices.credit_lines import credit_lines
from mor.invoices.lines import invoice_lines
from mor.invoices.records import InvoiceLine, InvoiceSection
from mor.ledger.account import (
    Account,
    DutiesPayable,
    FxFeeCollected,
    MerchantPayable,
    RefundBorne,
    RefundPayable,
    ShippingPayable,
    TaxPayable,
)
from mor.ledger.entry import JournalEntry
from mor.messaging.guard import VendorRequestState
from mor.money.amount import Money, add
from mor.money.convert import converted_minor
from mor.money.currency import Currency
from mor.orders.posting import capture_entry
from mor.psp.port import LineType, RefundStatus
from mor.quote.groups import PartKind
from mor.refunds.amounts import (
    OrderShares,
    RefundedLine,
    RefundPart,
    Share,
    order_shares,
    plus,
    refund_parts,
    total_of,
)
from mor.refunds.entries import (
    PASSING_ROUNDING,
    OrderScope,
    Passed,
    besides_goods,
    passed_on,
    request_entry,
    sum_of,
)
from mor.refunds.records import (
    OrderRefundReason,
    RefundBearer,
    RefundReason,
    RefundState,
    StaleNews,
    after_status,
    bearer_of,
    refund_state,
)
from mor.refunds.store import RefundTry
from mor.settlement.refund_lines import line_standing
from tests.payments.paid_quotes import NOW, PaidQuote, paid_quotes
from tests.payments.support import line


ACTOR = Actor(ActorKind.SYSTEM, ActorId("test"))
MERCHANT = MerchantId(uuid.UUID(int=6))
PSP = PspAccountId(uuid.UUID(int=8))
SCOPE = OrderScope(
    order_id=OrderId(uuid.UUID(int=5)),
    psp_account_id=PSP,
    merchant_id=MERCHANT,
    country=CountryCode("SG"),
    carrier=CarrierCode("carrier"),
)
REASONS: tuple[OrderRefundReason, ...] = (
    RefundReason.WITHDRAWAL,
    RefundReason.DEFECTIVE,
    RefundReason.NOT_AS_DESCRIBED,
    RefundReason.LOST,
    RefundReason.UNDELIVERABLE,
)


@dataclass(frozen=True)
class RefundedOrder:
    """A paid order refunded to its last unit, one refund after the other."""

    paid: PaidQuote
    shares: OrderShares
    refunds: tuple[tuple[RefundPart, ...], ...]


@strategies.composite
def refunded_orders(draw: strategies.DrawFn) -> RefundedOrder:
    paid = draw(paid_quotes())
    shares = order_shares(paid.quote, 0, paid.lines)
    left = [sold.quantity for sold in paid.lines]
    before = [RefundedLine(0, Share())] * len(left)
    refunds: list[tuple[RefundPart, ...]] = []
    while sum(left) > 0:
        units = [draw(strategies.integers(0, most)) for most in left]
        if sum(units) == 0:
            units = list(left)
        parts = refund_parts(shares, paid.lines, before, units)
        for part in parts:
            if part.line is not None and part.units is not None:
                so_far = before[part.line]
                before[part.line] = RefundedLine(
                    so_far.units + part.units, plus(so_far.share, part.share)
                )
                left[part.line] -= part.units
        refunds.append(parts)
    return RefundedOrder(paid, shares, tuple(refunds))


def _amounts(share: Share) -> tuple[int, ...]:
    return (
        share.goods,
        share.fees,
        share.conversion_fee,
        share.shipping,
        share.duty_paid_fee,
        share.border,
        share.tax,
    )


@given(refunded_orders())
def test_the_refunds_of_an_order_add_up_to_what_the_capture_collected(
    order: RefundedOrder,
) -> None:
    quote = order.paid.quote
    whole = Share()
    for parts in order.refunds:
        for part in parts:
            assert min(_amounts(part.share)) >= 0, part
        whole = plus(whole, sum_of(parts))
    everything = order.shares.rest
    for share in order.shares.lines:
        everything = plus(everything, share)
    assert whole == everything
    assert total_of(whole) == quote.options[0].total_minor
    fees = {PartKind.PSP_FEE: 0, PartKind.FX: 0, PartKind.MOR_MARGIN: 0}
    for goods in quote.goods:
        if goods.kind in fees:
            fees[goods.kind] += goods.amount.amount_minor
    assert whole.conversion_fee == fees[PartKind.FX]
    assert whole.fees == fees[PartKind.PSP_FEE] + fees[PartKind.MOR_MARGIN]


@given(refunded_orders())
def test_the_credit_notes_of_an_order_add_up_to_its_invoice(
    order: RefundedOrder,
) -> None:
    quote = order.paid.quote
    sold = order.paid.lines
    invoiced = invoice_lines(quote, 0, sold)
    left: dict[InvoiceSection, int] = dict.fromkeys(InvoiceSection, 0)
    for billed in invoiced:
        left[billed.section] += billed.amount_minor
    for parts in order.refunds:
        credited = credit_lines(quote, 0, sold, parts)
        assert sum(each.amount_minor for each in credited) == total_of(sum_of(parts))
        for each in credited:
            assert each.amount_minor >= 0, each
            left[each.section] -= each.amount_minor
    assert set(left.values()) == {0}, left


@given(paid_quotes())
def test_a_whole_refund_is_credited_line_by_line_as_it_was_invoiced(
    paid: PaidQuote,
) -> None:
    units = [sold.quantity for sold in paid.lines]
    before = [RefundedLine(0, Share())] * len(units)
    parts = refund_parts(
        order_shares(paid.quote, 0, paid.lines), paid.lines, before, units
    )
    credited = credit_lines(paid.quote, 0, paid.lines, parts)
    invoiced: list[InvoiceLine] = []
    for billed in invoice_lines(paid.quote, 0, paid.lines):
        if billed.amount_minor != 0 or billed.section == InvoiceSection.GOODS:
            invoiced.append(billed)
    # A note lists the charges by order line, an invoice as the quote has them.
    assert sorted(credited, key=repr) == sorted(invoiced, key=repr)


def _try(outcome: RefundState, theirs: PspRefundId | None) -> RefundTry:
    return RefundTry(
        id=RefundRequestId(uuid.UUID(int=1)),
        number=1,
        idempotency_key=PspIdempotencyKey("refund:1"),
        state=VendorRequestState.SENT,
        outcome=outcome,
        provider_refund_id=theirs,
        detail=None,
        actor_id=ACTOR.id,
        created_at=NOW,
    )


@pytest.mark.parametrize(
    ("outcome", "named", "taken", "returned"),
    [
        (RefundState.REQUESTED, False, "wait", "wait"),
        (RefundState.NEEDS_PERSON, False, "wait", "wait"),
        (RefundState.FAILED, False, "not_asked", "not_asked"),
        (RefundState.REQUESTED, True, "wait", "wait"),
        (RefundState.PENDING, True, "wait", "wait"),
        (RefundState.SUCCEEDED, True, "book", "wait"),
        (RefundState.FAILED, True, "book", "book"),
        (RefundState.NEEDS_PERSON, True, "not_refunded", "not_refunded"),
    ],
)
def test_a_settled_line_is_booked_once_its_try_stands_as_it_says(
    outcome: RefundState, named: bool, taken: str, returned: str
) -> None:
    theirs = PspRefundId("rfd-1")
    tries = [_try(outcome, theirs if named else None)]
    assert line_standing(LineType.REFUND, tries, theirs) == taken
    assert line_standing(LineType.REFUND_RETURNED, tries, theirs) == returned


def test_a_unit_gives_back_its_line_s_share_of_the_conversion_fee() -> None:
    shares = OrderShares((Share(goods=1000, fees=41, conversion_fee=15),), Share())
    whole = shares.lines[0]
    # Two units. Pure: no row stands behind the classification.
    sold = (line(Money(500, Currency.SGD), SkuClassificationId(uuid.UUID(int=1))),)
    first = sum_of(refund_parts(shares, sold, [RefundedLine(0, Share())], [1]))
    second = sum_of(refund_parts(shares, sold, [RefundedLine(1, first)], [1]))
    assert plus(first, second) == whole
    # Half of 15 and of 41, half to even. The second unit takes what is left.
    assert first == Share(goods=500, fees=20, conversion_fee=8)
    assert second == Share(goods=500, fees=21, conversion_fee=7)


def _add(sums: dict[Account, dict[Currency, int]], entry: JournalEntry) -> None:
    per_currency: dict[Currency, int] = {}
    for booked in entry.lines:
        currency = booked.amount.currency
        amount = booked.amount.amount_minor
        per_currency[currency] = per_currency.get(currency, 0) + amount
        balances = sums.setdefault(booked.account, {})
        balances[currency] = balances.get(currency, 0) + amount
    assert set(per_currency.values()) == {0}, entry


@given(
    refunded_orders(),
    strategies.sampled_from(REASONS),
    strategies.fractions(Fraction(1, 1000), 20_000, max_denominator=10**6),
    strategies.randoms(use_true_random=True),
)
def test_a_whole_refund_undoes_what_its_bearer_does_not_keep(
    order: RefundedOrder,
    reason: OrderRefundReason,
    drawn_rate: Fraction,
    rng: random.Random,
) -> None:
    _check_entries(order, reason, drawn_rate, rng)


@given(
    refunded_orders(),
    strategies.fractions(Fraction(1, 1000), 20_000, max_denominator=10**6),
    strategies.randoms(use_true_random=True),
)
def test_a_cancelled_order_gives_back_what_the_carrier_never_got(
    order: RefundedOrder, drawn_rate: Fraction, rng: random.Random
) -> None:
    # A cancelled order goes back in one, whatever was refunded before: here all.
    units = [sold.quantity for sold in order.paid.lines]
    before = [RefundedLine(0, Share())] * len(units)
    parts = refund_parts(order.shares, order.paid.lines, before, units)
    whole = RefundedOrder(order.paid, order.shares, (parts,))
    _check_entries(whole, RefundReason.CANCELLED, drawn_rate, rng)


def _check_entries(
    order: RefundedOrder,
    reason: OrderRefundReason,
    drawn_rate: Fraction,
    rng: random.Random,
) -> None:
    """The balances after the capture and every refund, by the table of §4."""
    quote = order.paid.quote
    sold = order.paid.lines
    sums: dict[Account, dict[Currency, int]] = {}
    captured = capture_entry(
        SCOPE.order_id,
        PaymentAttemptId(uuid.UUID(int=7)),
        quote,
        0,
        sold,
        MERCHANT,
        PSP,
        SCOPE.country,
        SCOPE.carrier,
        NOW,
        ACTOR,
        NOW,
        rng,
    )
    _add(sums, captured)
    owed_before = dict(sums.get(MerchantPayable(MERCHANT), {}))
    to = sold[0].unit_price.currency
    rate = Fraction(1) if to == quote.currency else drawn_rate
    passed = Passed(Money(0, quote.currency), Money(0, to))
    whole = Share()
    kept_prices = dict.fromkeys(Currency, 0)
    for number, parts in enumerate(order.refunds, start=1):
        share = sum_of(parts)
        if total_of(share) == 0:
            # Refused before any entry, as these units cost the buyer nothing: the
            # merchant keeps their price, a cent that rounded to none of the order's.
            for part in parts:
                if part.line is not None and part.units is not None:
                    price = sold[part.line].unit_price
                    if price.currency != quote.currency:
                        kept_price = price.amount_minor * part.units
                        kept_prices[price.currency] += kept_price
            continue
        whole = plus(whole, share)
        borne: Passed | None = None
        if bearer_of(reason) == RefundBearer.MERCHANT:
            besides = Money(besides_goods(reason, share), quote.currency)
            borne = passed_on(besides, passed, rate)
            assert borne.merchant.amount_minor >= 0
            passed = Passed(
                add(passed.of_refund, borne.of_refund),
                add(passed.merchant, borne.merchant),
            )
        entry = request_entry(
            RefundId(uuid.UUID(int=number)),
            reason,
            parts,
            sold,
            quote.currency,
            borne,
            SCOPE,
            ACTOR,
            NOW,
            rng,
        )
        _add(sums, entry)

    def balance(account: Account, currency: Currency = quote.currency) -> int:
        return sums.get(account, {}).get(currency, 0)

    assert balance(RefundPayable(PSP)) == -total_of(whole)
    assert balance(TaxPayable(SCOPE.country)) == 0
    match bearer_of(reason):
        case RefundBearer.OURS:
            assert sums.get(MerchantPayable(MERCHANT), {}) == owed_before
            assert balance(RefundBorne()) == total_of(whole) - whole.tax
            assert balance(FxFeeCollected()) == -whole.conversion_fee
        case RefundBearer.MERCHANT:
            assert RefundBorne() not in sums
            assert balance(FxFeeCollected()) == 0
            # The merchant gives its prices back, and pays the rest.
            besides = Money(besides_goods(reason, whole), quote.currency)
            rest = converted_minor(besides, to, rate, PASSING_ROUNDING)
            for currency in Currency:
                owes = (rest if currency == to else 0) - kept_prices[currency]
                assert balance(MerchantPayable(MERCHANT), currency) == owes, currency
    kept = reason != RefundReason.CANCELLED
    assert balance(ShippingPayable(SCOPE.carrier)) == (-whole.shipping if kept else 0)
    held = whole.duty_paid_fee + whole.border
    assert balance(DutiesPayable(SCOPE.carrier)) == (-held if kept else 0)


# --- states -------------------------------------------------------------------------


def test_every_state_and_status_has_an_answer() -> None:
    for outcome in RefundState:
        for status in RefundStatus:
            answer = after_status(outcome, status)
            if isinstance(answer, StaleNews):
                assert outcome not in (RefundState.REQUESTED, RefundState.NEEDS_PERSON)
                continue
            assert answer.value == status.value
            assert outcome != RefundState.FAILED
            if outcome == RefundState.SUCCEEDED:
                assert answer == RefundState.FAILED


@given(strategies.lists(strategies.sampled_from(list(RefundState)), min_size=1))
def test_a_refund_that_paid_or_may_still_pay_is_never_asked_for_again(
    outcomes: list[RefundState],
) -> None:
    state = refund_state(outcomes)
    if RefundState.SUCCEEDED in outcomes:
        assert state == RefundState.SUCCEEDED
    elif RefundState.PENDING in outcomes:
        assert state == RefundState.PENDING
    else:
        assert state == outcomes[-1]

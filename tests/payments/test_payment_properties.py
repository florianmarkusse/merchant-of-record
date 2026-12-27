"""Pure properties of payments (docs/design-payments.md §8): the attempt's
transition table answers every pair and only moves forward; the capture
entry balances per currency and pays the merchant exactly its prices; the
fake PSP's amounts round-trip, or are refused when not whole in ours; an
invoice's lines sum to what was paid, as the buyer saw it."""

import random
import uuid
from datetime import UTC, datetime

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
    PspDisputeId,
    PspEventId,
    PspRefundId,
)
from mor.invoices.lines import invoice_lines
from mor.invoices.records import InvoiceSection
from mor.ledger.account import MerchantPayable, kind_of
from mor.markets.records import Collector
from mor.money.amount import Money
from mor.money.currency import Currency
from mor.orders.posting import capture_entry
from mor.payments.transitions import AttemptState, StaleEvent, after_event
from mor.psp.dev_client import (
    decode_events,
    decode_thin_webhook,
    from_provider_amount,
    to_provider_amount,
)
from mor.psp.port import (
    DisputeEvent,
    DisputeEventKind,
    DisputeNotice,
    DisputeReason,
    PspEvent,
    PspEventKind,
    PspNotice,
    RefundEvent,
    RefundEventKind,
    RefundNotice,
    ThinNotice,
)
from mor.quote.groups import PartKind
from mor.vendor_failures import UndecodableBody
from tests.payments.paid_quotes import NOW, PaidQuote, paid_quotes


KINDS = tuple(PspEventKind)
# Where an event can never take an attempt: those are our own steps.
NEVER_BY_EVENT = (
    AttemptState.REQUESTED,
    AttemptState.ACTION_REQUIRED,
    AttemptState.CANCELLING,
)
RANK = {
    AttemptState.REQUESTED: 0,
    AttemptState.ACTION_REQUIRED: 1,
    AttemptState.CANCELLING: 2,
    AttemptState.AUTHORISED: 2,
    AttemptState.CAPTURED: 3,
    AttemptState.DECLINED: 3,
    AttemptState.EXPIRED: 3,
    AttemptState.CANCELLED: 3,
    AttemptState.NEEDS_PERSON: 4,
    AttemptState.CAPTURED_AGAIN: 4,
}


def test_every_state_and_event_has_an_answer_that_only_moves_forward() -> None:
    for state in AttemptState:
        for kind in KINDS:
            answer = after_event(state, kind)
            if isinstance(answer, StaleEvent):
                continue
            assert answer not in NEVER_BY_EVENT, (state, kind)
            assert RANK[answer] > RANK[state], (state, kind, answer)


def test_a_capture_is_never_undone_by_a_later_event() -> None:
    for kind in KINDS:
        assert isinstance(after_event(AttemptState.CAPTURED, kind), StaleEvent)


@given(paid_quotes())
def test_the_capture_entry_balances_and_pays_the_merchant_exactly(
    paid: PaidQuote,
) -> None:
    quote = paid.quote
    lines = paid.lines
    merchant_id = MerchantId(uuid.UUID(int=6))
    entry = capture_entry(
        OrderId(uuid.UUID(int=5)),
        PaymentAttemptId(uuid.UUID(int=7)),
        quote,
        0,
        lines,
        merchant_id,
        PspAccountId(uuid.UUID(int=8)),
        CountryCode("SG"),
        CarrierCode("carrier"),
        NOW,
        Actor(ActorKind.SYSTEM, ActorId("test")),
        NOW,
        random.Random(0),
    )
    # build_entry refuses an unbalanced entry; check per currency anyway.
    totals: dict[Currency, int] = {}
    owed: dict[Currency, int] = {}
    for line in entry.lines:
        currency = line.amount.currency
        totals[currency] = totals.get(currency, 0) + line.amount.amount_minor
        if isinstance(line.account, MerchantPayable):
            owed[currency] = owed.get(currency, 0) - line.amount.amount_minor
    assert set(totals.values()) <= {0}
    for currency in (Currency.USD, Currency.VND):
        expected = sum(
            line.unit_price.amount_minor * line.quantity
            for line in lines
            if line.unit_price.currency == currency
        )
        assert owed.get(currency, 0) == expected
    # Each fee has an account of its own, so what we pass on is never our margin.
    booked: dict[str, int] = {}
    for line in entry.lines:
        booked[kind_of(line.account).value] = -line.amount.amount_minor
    for kind, account in (
        (PartKind.PSP_FEE, "psp_fee_collected"),
        (PartKind.FX, "fx_fee_collected"),
        (PartKind.MOR_MARGIN, "revenue_mor_margin"),
    ):
        charged = sum(
            part.amount.amount_minor for part in quote.goods if part.kind == kind
        )
        assert booked.get(account, 0) == charged


@given(paid_quotes())
def test_invoice_lines_sum_to_the_total_and_its_goods_lines_to_the_items(
    paid: PaidQuote,
) -> None:
    quote = paid.quote
    lines = paid.lines
    option = quote.options[0]
    billed = invoice_lines(quote, 0, lines)
    assert sum(line.amount_minor for line in billed) == option.total_minor
    goods = [line for line in billed if line.section == InvoiceSection.GOODS]
    assert len(goods) == len(lines)
    assert sum(line.amount_minor for line in goods) == sum(
        part.amount.amount_minor for part in quote.goods
    )
    for line in goods:
        assert line.amount_minor >= 0
    shipping = [line for line in billed if line.section == InvoiceSection.SHIPPING]
    assert len(shipping) == 1
    # Each duty and tax on its own line, in the section of who collects it.
    for collector, section in (
        (Collector.SELLER, InvoiceSection.TAX),
        (Collector.BORDER, InvoiceSection.BORDER),
    ):
        parts = [part for part in option.parts if part.collector == collector]
        shown = [line for line in billed if line.section == section]
        assert [line.amount_minor for line in shown] == [
            part.amount.amount_minor for part in parts
        ]


@given(strategies.integers(0, 10**12), strategies.sampled_from(list(Currency)))
def test_fake_psp_amounts_round_trip(amount: int, currency: Currency) -> None:
    money = Money(amount, currency)
    assert from_provider_amount(to_provider_amount(money), currency.value) == money


@given(strategies.integers(0, 10**12).filter(lambda n: n % 100 != 0))
def test_a_fraction_of_a_rupiah_is_refused_not_rounded(amount: int) -> None:
    assert isinstance(from_provider_amount(amount, "IDR"), UndecodableBody)


def test_a_psp_event_time_is_taken_in_utc_and_one_without_an_offset_refused() -> None:
    event = (
        b'{"events": [{"id": "e", "payment_id": "p", "reference": "r",'
        b' "kind": "captured", "amount_minor": 100, "currency": "SGD",'
        b' "occurred_at": "%s"}]}'
    )
    decoded = decode_events(event % b"2026-11-18T16:30:00+07:00")
    assert not isinstance(decoded, UndecodableBody)
    assert decoded[0].occurred_at.tzinfo == UTC
    assert decoded[0].occurred_at == datetime(2026, 11, 18, 9, 30, tzinfo=UTC)
    assert isinstance(decode_events(event % b"2026-11-18T16:30:00"), UndecodableBody)


@given(body=strategies.binary(max_size=400))
def test_any_bytes_from_the_psp_decode_or_are_a_typed_error(body: bytes) -> None:
    events = decode_events(body)
    if not isinstance(events, UndecodableBody):
        for event in events:
            assert isinstance(event, PspEvent | RefundEvent | DisputeEvent)
    notice = decode_thin_webhook(body)
    assert isinstance(
        notice, ThinNotice | RefundNotice | DisputeNotice | UndecodableBody
    )


DISPUTE_WORDS = {
    "inquiry_opened": DisputeEventKind.INQUIRY_OPENED,
    "inquiry_closed": DisputeEventKind.INQUIRY_CLOSED,
    "dispute_opened": DisputeEventKind.OPENED,
    "dispute_under_review": DisputeEventKind.UNDER_REVIEW,
    "dispute_won": DisputeEventKind.WON,
    "dispute_lost": DisputeEventKind.LOST,
    "dispute_accepted": DisputeEventKind.ACCEPTED,
    "dispute_funds_taken": DisputeEventKind.FUNDS_TAKEN,
    "dispute_funds_returned": DisputeEventKind.FUNDS_RETURNED,
}


def test_every_kind_of_dispute_news_has_a_word_at_the_fake() -> None:
    assert sorted(DISPUTE_WORDS.values()) == sorted(DisputeEventKind)


@given(
    kind=strategies.sampled_from(
        [
            *(kind.value for kind in PspEventKind),
            "refund_succeeded",
            "refund_failed",
            *DISPUTE_WORDS,
        ]
    ),
    names_a_refund=strategies.booleans(),
    names_a_dispute=strategies.booleans(),
)
def test_an_event_is_of_what_both_its_kind_and_its_ids_say(
    kind: str, names_a_refund: bool, names_a_dispute: bool
) -> None:
    named = b', "refund_id": "rfd_1"' if names_a_refund else b""
    if names_a_dispute:
        named += (
            b', "dispute_id": "dsp_1", "reason": "fraudulent",'
            b' "respond_by": "2026-11-25T16:30:00+07:00"'
        )
    decoded = decode_events(
        b'{"events": [{"id": "e", "payment_id": "p", "reference": "r",'
        b' "kind": "%s", "amount_minor": 100, "currency": "SGD",'
        b' "occurred_at": "2026-11-18T16:30:00Z"%s}]}' % (kind.encode(), named)
    )
    if (kind.startswith("refund_"), kind in DISPUTE_WORDS) != (
        names_a_refund,
        names_a_dispute,
    ):
        assert isinstance(decoded, UndecodableBody)
        return
    assert not isinstance(decoded, UndecodableBody)
    match decoded[0]:
        case RefundEvent() as event:
            assert event.provider_refund_id == "rfd_1"
            assert event.kind == RefundEventKind(kind.removeprefix("refund_"))
        case DisputeEvent() as event:
            assert event.provider_dispute_id == "dsp_1"
            assert event.kind == DISPUTE_WORDS[kind]
            assert event.reason == DisputeReason.FRAUD
            assert event.respond_by == datetime(2026, 11, 25, 9, 30, tzinfo=UTC)
        case PspEvent() as event:
            assert event.kind == kind


@pytest.mark.parametrize(
    "without", [b'"reason": "general"', b'"respond_by": "2026-11-25T16:30:00Z"']
)
def test_dispute_news_without_its_reason_or_deadline_is_refused(
    without: bytes,
) -> None:
    decoded = decode_events(
        b'{"events": [{"id": "e", "payment_id": "p", "reference": "r",'
        b' "kind": "dispute_opened", "amount_minor": 100, "currency": "SGD",'
        b' "occurred_at": "2026-11-18T16:30:00Z", "dispute_id": "d", %s}]}' % without
    )
    assert isinstance(decoded, UndecodableBody)


@pytest.mark.parametrize(
    ("ids", "notice"),
    [
        (b"", ThinNotice(PspEventId("e"), "r")),
        (
            b', "refund_id": "x"',
            RefundNotice(PspEventId("e"), PspRefundId("x"), "r"),
        ),
        (
            b', "dispute_id": "x"',
            DisputeNotice(PspEventId("e"), PspDisputeId("x"), "r"),
        ),
        (b', "refund_id": "x", "dispute_id": "y"', None),
    ],
)
def test_a_notice_is_of_what_it_names(ids: bytes, notice: PspNotice | None) -> None:
    decoded = decode_thin_webhook(
        b'{"id": "e", "payment_id": "p", "reference": "r"%s}' % ids
    )
    if notice is None:
        assert isinstance(decoded, UndecodableBody)
    else:
        assert decoded == notice

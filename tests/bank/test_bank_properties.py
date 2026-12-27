"""Properties of the bank's pure parts (docs/design-payments.md §7, the bank
statement): an entry and a match balance and move what they should, the
matching rule pairs only by a whole reference with one candidate on each
side, and the decoder turns any bytes into transactions or a typed error,
reading the bank's decimals exactly."""

import random
import uuid
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta

import msgspec
from hypothesis import given, strategies

from mor.audit import Actor, ActorKind
from mor.bank.dev_client import decode_transactions
from mor.bank.entries import (
    Conversion,
    Expected,
    Pair,
    PspPayout,
    Transfer,
    UnmatchedEntry,
    bank_entry,
    match_entry,
    pairs,
    tokens,
)
from mor.bank.port import BankAccount, BankProvider, BankSide, BankTransaction
from mor.dev_vendors.bank import Page, Transaction, decimal_text, iso_exponent
from mor.ids import (
    ActorId,
    BankAccountId,
    BankEntryId,
    BankTransactionId,
    CarrierCode,
    MerchantId,
    PayoutConversionId,
    PayoutInstructionId,
    PspAccountId,
    RailAccountId,
    SettlementPayoutId,
)
from mor.ledger.account import (
    Account,
    Bank,
    BankSuspense,
    CarrierPayable,
    FundsInTransit,
    MerchantPayoutInTransit,
    PayoutInTransit,
)
from mor.ledger.entry import JournalEntry
from mor.money.amount import Money
from mor.money.currency import Currency, exponent
from mor.provider_accounts import ProviderAccountKind
from mor.vendor_failures import UndecodableBody


BANK = BankAccountId(uuid.UUID("01a1fac0-0000-7000-8000-0000000000b1"))
CLEARED: tuple[Account, ...] = (
    PayoutInTransit(PspAccountId(uuid.UUID(int=1))),
    MerchantPayoutInTransit(MerchantId(uuid.UUID(int=2))),
    FundsInTransit(RailAccountId(uuid.UUID(int=3))),
    CarrierPayable(CarrierCode("carrier_1")),
)
ACTOR = Actor(ActorKind.SYSTEM, ActorId("test"))
NOW = datetime(2026, 11, 25, 9, 0, tzinfo=UTC)
DAY = date(2026, 11, 25)


def _account(currency: Currency) -> BankAccount:
    return BankAccount(
        id=BANK,
        name="bank",
        provider=BankProvider.FAKE,
        kind=ProviderAccountKind.FAKE,
        base_url="http://bank",
        timeout=timedelta(seconds=5),
        external_ref="FAKE-0001",
        currency=currency,
        statement_interval=timedelta(hours=1),
    )


def _moved(entry: JournalEntry, account: Account) -> int:
    total = 0
    for line in entry.lines:
        if line.account == account:
            total += line.amount.amount_minor
    return total


_amounts = strategies.integers(-(10**12), 10**12).filter(lambda amount: amount != 0)


@given(amount=_amounts)
def test_an_entry_puts_what_the_bank_shows_in_bank_against_suspense(
    amount: int,
) -> None:
    entry = bank_entry(
        BANK,
        BankTransactionId("txn-1"),
        Money(amount, Currency.SGD),
        DAY,
        ACTOR,
        NOW,
        random.Random(0),
    )
    assert _moved(entry, Bank(BANK)) == amount
    assert _moved(entry, BankSuspense(BANK)) == -amount


@given(amount=_amounts, clears=strategies.sampled_from(CLEARED))
def test_a_match_moves_what_the_bank_shows_from_suspense_to_what_it_clears(
    amount: int, clears: Account
) -> None:
    entry = match_entry(
        BANK,
        BankTransactionId("txn-1"),
        clears,
        "payout po-1",
        Money(amount, Currency.SGD),
        DAY,
        ACTOR,
        NOW,
        random.Random(0),
    )
    assert _moved(entry, BankSuspense(BANK)) == amount
    assert _moved(entry, clears) == -amount


_ids = strategies.text(
    alphabet="abcdefghijklmnopqrstuvwxyz0123456789_-", min_size=1, max_size=12
)
_texts = strategies.text(
    alphabet="abcdefghijklmnopqrstuvwxyz0123456789_- .,/:", max_size=60
)


@dataclass(frozen=True)
class _Books:
    entries: list[UnmatchedEntry]
    expected: list[Expected]


_BOTH = (BankSide.OUT, BankSide.IN)
_sides = strategies.sampled_from(_BOTH)


@strategies.composite
def _books(draw: strategies.DrawFn) -> _Books:
    """What is expected, of every kind and on either side, each with one or two
    references of its own; entries whose texts name some of them, or parts of them, or
    nothing."""
    names = draw(strategies.lists(_ids, max_size=8, unique=True))
    expected: list[Expected] = []
    left = list(names)
    while left:
        references = [left.pop()]
        if left and draw(strategies.booleans()):
            references.append(left.pop())
        named_id = uuid.UUID(int=len(expected) + 1)
        named = draw(
            strategies.sampled_from(
                (
                    PspPayout(SettlementPayoutId(named_id)),
                    Transfer(PayoutInstructionId(named_id)),
                    Conversion(PayoutConversionId(named_id)),
                )
            )
        )
        sides = draw(strategies.sampled_from(((BankSide.OUT,), (BankSide.IN,), _BOTH)))
        for side in sides:
            expected.append(Expected(named, side, tuple(references)))
    entries: list[UnmatchedEntry] = []
    for number in range(draw(strategies.integers(0, 5))):
        words: list[str] = []
        for _ in range(draw(strategies.integers(0, 3))):
            if names and draw(strategies.booleans()):
                words.append(draw(strategies.sampled_from(names)))
            else:
                words.append(draw(_texts))
        entries.append(
            UnmatchedEntry(
                BankEntryId(uuid.UUID(int=100 + number)), draw(_sides), " ".join(words)
            )
        )
    return _Books(entries, expected)


def _names(entry: UnmatchedEntry, each: Expected) -> bool:
    if entry.side != each.side:
        return False
    for reference in each.references:
        if reference in tokens(entry.remittance):
            return True
    return False


@given(books=_books())
def test_a_pair_is_a_whole_reference_with_one_candidate_on_each_side(
    books: _Books,
) -> None:
    wanted: list[Pair] = []
    for entry in books.entries:
        mine = [each for each in books.expected if _names(entry, each)]
        if len(mine) != 1:
            continue
        claimants = [other for other in books.entries if _names(other, mine[0])]
        if len(claimants) == 1:
            wanted.append(Pair(entry.entry_id, mine[0].named))
    assert pairs(books.entries, books.expected) == wanted


@given(reference=_ids, cut=strategies.integers(1, 11), side=_sides)
def test_a_reference_cut_short_matches_nothing(
    reference: str, cut: int, side: BankSide
) -> None:
    shortened = reference[: max(len(reference) - cut, 0)]
    each = Expected(Transfer(PayoutInstructionId(uuid.UUID(int=1))), side, (reference,))
    seen = UnmatchedEntry(
        BankEntryId(uuid.UUID(int=2)), side, f"PAYOUT {shortened}X {shortened}"
    )
    assert pairs([seen], [each]) == []


@given(
    minor=strategies.integers(-(10**12), 10**12).filter(lambda amount: amount != 0),
    currency=strategies.sampled_from(list(Currency)),
)
def test_the_banks_decimals_are_read_exactly_or_refused(
    minor: int, currency: Currency
) -> None:
    """The fake shows ISO 4217's minor units (IDR has 2); ours may have
    fewer, and an amount that is not whole in ours is refused, never
    rounded."""
    page = Page(
        [
            Transaction(
                transaction_id="txn-1",
                amount=decimal_text(minor, currency.value),
                currency=currency.value,
                balance_after_mutation=decimal_text(minor, currency.value),
                description_lines=["PAYOUT po-1"],
                counter_party_name="Fake PSP",
                book_date=DAY,
            )
        ],
        "1",
        False,
    )
    decoded = decode_transactions(_account(currency), msgspec.json.encode(page))
    scale = 10 ** (iso_exponent(currency.value) - exponent(currency))
    if minor % scale != 0:
        assert isinstance(decoded, UndecodableBody)
        return
    assert not isinstance(decoded, UndecodableBody), decoded
    (transaction,) = decoded
    assert transaction.amount == Money(minor // scale, currency)


@given(body=strategies.binary(max_size=400))
def test_any_bytes_decode_to_transactions_or_a_typed_error(body: bytes) -> None:
    decoded = decode_transactions(_account(Currency.SGD), body)
    if not isinstance(decoded, UndecodableBody):
        for transaction in decoded:
            assert isinstance(transaction, BankTransaction)

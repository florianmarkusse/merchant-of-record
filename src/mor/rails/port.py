"""The payout rail port: our records and result unions, no provider words
(docs/design-payouts.md §8).

A rail account sends money from an account of ours to a merchant's. A provider module
translates to and from its API and never touches our database.
"""

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import StrEnum
from fractions import Fraction

from mor.ids import (
    RailAccountId,
    RailConversionId,
    RailEventId,
    RailIdempotencyKey,
    RailTransferId,
)
from mor.messaging.guard import DuplicateGuard
from mor.money.amount import Money
from mor.money.currency import Currency
from mor.payouts.records import PayoutMethod
from mor.provider_accounts import ProviderAccountKind
from mor.vendor_failures import CallFailure, OutcomeUnknown, Unavailable


class RailProvider(StrEnum):
    """The module that speaks to a rail; matches `rail_provider`."""

    FAKE = "fake"


class RailStatusMode(StrEnum):
    """How we hear what became of a transfer; matches `rail_status_mode`."""

    PUSH = "push"
    POLL = "poll"


class TransferStatus(StrEnum):
    """Of a transfer, as the rail shows it."""

    PENDING = "pending"
    PAID = "paid"
    FAILED = "failed"  # it never arrived
    RETURNED = "returned"  # it arrived, and the money came back


class ConversionStatus(StrEnum):
    """Of a conversion, as the rail shows it."""

    PENDING = "pending"  # made, and what it bought not there yet
    SETTLED = "settled"


class RailEventKind(StrEnum):
    """Matches the `rail_event_kind` enum type."""

    PAID = "paid"
    FAILED = "failed"
    RETURNED = "returned"


@dataclass(frozen=True, kw_only=True)
class RailAccount:
    id: RailAccountId
    name: str
    provider: RailProvider
    kind: ProviderAccountKind
    base_url: str
    timeout: timedelta
    status_mode: RailStatusMode
    transfer_guard: DuplicateGuard  # never `compensable`: this is money
    convert_guard: DuplicateGuard  # as `transfer_guard`
    poll_interval: timedelta
    webhook_secret: str = field(repr=False)


@dataclass(frozen=True, kw_only=True)
class TransferRequest:
    reference: str
    amount: Money
    method: PayoutMethod
    holder: str
    bank: str
    account_number: str = field(repr=False)
    idempotency_key: RailIdempotencyKey


@dataclass(frozen=True, kw_only=True)
class RailTransfer:
    provider_transfer_id: RailTransferId
    amount: Money
    status: TransferStatus
    failure: str | None


@dataclass(frozen=True)
class TransferRefused:
    """The rail made no transfer: it does not take the merchant's account."""

    reason: str


type TransferResult = RailTransfer | TransferRefused | CallFailure


@dataclass(frozen=True)
class FoundTransfers:
    """Every transfer under our reference, oldest first."""

    transfers: tuple[RailTransfer, ...]


type FindTransfersResult = FoundTransfers | CallFailure


@dataclass(frozen=True)
class TransferPage:
    """One transfer with its events, raw: decoded on the webhook's path."""

    body: bytes


type TransferPageResult = TransferPage | Unavailable | OutcomeUnknown


@dataclass(frozen=True, kw_only=True)
class RailEvent:
    vendor_event_id: RailEventId
    provider_transfer_id: RailTransferId
    reference: str
    kind: RailEventKind
    amount: Money
    failure: str | None
    occurred_at: datetime


# --- the money it holds for us, and converting it -------------------------------------


@dataclass(frozen=True)
class RailBalances:
    """What the account can spend, one amount per currency."""

    amounts: tuple[Money, ...]


type RailBalancesResult = RailBalances | CallFailure


@dataclass(frozen=True, kw_only=True)
class ConversionRequest:
    reference: str
    sell: Currency
    buy: Currency
    asked: Money  # in one of the two: the side that is exact
    idempotency_key: RailIdempotencyKey


@dataclass(frozen=True, kw_only=True)
class RailConversion:
    provider_conversion_id: RailConversionId
    sold: Money
    bought: Money
    rate: Fraction  # units bought per unit sold
    status: ConversionStatus
    converted_at: datetime


@dataclass(frozen=True)
class ConversionRefused:
    """The rail sold nothing: the account holds too little, or the amount is too
    small."""

    reason: str


type ConversionResult = RailConversion | ConversionRefused | CallFailure


@dataclass(frozen=True)
class FoundConversions:
    """Every conversion under our reference, oldest first."""

    conversions: tuple[RailConversion, ...]


type FindConversionsResult = FoundConversions | CallFailure

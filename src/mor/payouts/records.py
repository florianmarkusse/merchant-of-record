"""What a payout run writes and what it goes by, and what becomes of a payout
(docs/design-payouts.md §3 to §6)."""

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum

from mor.ids import (
    MerchantPayoutDestinationId,
    MerchantPayoutTermsId,
    RailAccountId,
    ReserveHoldId,
)
from mor.money.amount import Money
from mor.money.currency import Currency


class PayoutMethod(StrEnum):
    """Matches the `payout_method` enum type."""

    LOCAL_TRANSFER = "local_transfer"
    SWIFT = "swift"


class RunState(StrEnum):
    """What became of a merchant's month. All but the first are its last. Matches the
    `payout_run_state` enum type."""

    WAITING_FOR_RATE = "waiting_for_rate"
    NOT_APPROVED = "not_approved"  # by us (KYB)
    NO_TERMS = "no_terms"  # nobody set its reserve
    NOTHING_DUE = "nothing_due"
    CARRIED_OVER = "carried_over"  # below the minimum
    PAYOUT_MADE = "payout_made"


class PayoutState(StrEnum):
    """Matches the `payout_state` enum type. From `instructed` on it follows from the
    payout's transfers (`mor.payouts.transfers`)."""

    AWAITING_APPROVAL = "awaiting_approval"
    FUNDING = "funding"  # approved: its rail account has to hold the money
    INSTRUCTED = "instructed"
    PAID = "paid"
    FAILED = "failed"
    RETURNED = "returned"
    WITHDRAWN = "withdrawn"  # nothing was sent


class PayoutDecision(StrEnum):
    """Matches the `payout_decision` enum type."""

    APPROVED = "approved"
    WITHDRAWN = "withdrawn"


class WithdrawnReason(StrEnum):
    """Matches the `payout_withdrawn_reason` enum type."""

    BALANCE_CHANGED = "balance_changed"  # it no longer covers the payout
    CURRENCY_CHANGED = "currency_changed"  # the merchant is now paid in another
    REFUSED = "refused"  # by a person


class FundingWait(StrEnum):
    """What an approved payout waits for before its money is there. Matches the
    `payout_funding_wait` enum type."""

    TURN = "turn"  # nobody knows yet whether another payout's conversion was made
    RATE = "rate"  # our reference rates are too old
    MONEY = "money"  # all the account holds is too little


class ConversionState(StrEnum):
    """Matches the `payout_conversion_state` enum type."""

    REQUESTED = "requested"
    BOOKED = "booked"  # made, and what it bought not there yet
    SETTLED = "settled"
    REFUSED = "refused"  # by the rail: nothing was sold
    NEEDS_PERSON = "needs_person"
    GIVEN_UP = "given_up"  # a person found that it was never made


class ReserveUseReason(StrEnum):
    """Matches the `reserve_use_reason` enum type."""

    ENDED = "ended"
    DEBT = "debt"


@dataclass(frozen=True)
class PayoutCurrency:
    """What paying in a currency takes."""

    method: PayoutMethod
    minimum: Money  # less moves to the next month
    transfer_fee: Money  # the merchant's only for a payout below the minimum


@dataclass(frozen=True)
class PayoutRail:
    """What sends a currency's payouts."""

    account_id: RailAccountId
    most_per_transfer: Money | None  # none: the rail names no limit


@dataclass(frozen=True)
class PayoutTerms:
    id: MerchantPayoutTermsId
    number: int  # from 1 per merchant
    reserve_bps: int  # of what the newly paid orders add: 0 to 1000


@dataclass(frozen=True, kw_only=True)
class Destination:
    """Where a merchant is paid. Of its account number only the end: the whole is read
    for the transfer alone."""

    id: MerchantPayoutDestinationId
    number: int  # from 1 per merchant
    currency: Currency
    holder: str
    bank: str
    last_four: str
    created_at: datetime


@dataclass(frozen=True)
class Hold:
    """What is left of one payout's reserve in one currency."""

    id: ReserveHoldId
    left: Money
    ends_at: datetime

"""A return's closed sets and records, apart from the steps that import the database,
so that `mor.db.enums` can load them (docs/design-refunds.md §8)."""

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Literal, NewType

from mor.ids import MarketLoadId, MerchantReturnChoiceId, OrderId, ReturnRequestId
from mor.refunds.records import RefundReason


class ReturnState(StrEnum):
    """Matches the `return_state` enum type: what we decided. Where the parcel is, its
    shipment says, and whether the buyer has the money, its refund."""

    REQUESTED = "requested"  # a claim, for the merchant or staff to judge
    APPROVED = "approved"
    REJECTED = "rejected"
    CLOSED = "closed"  # not sent in time


type ClaimReason = Literal[RefundReason.DEFECTIVE, RefundReason.NOT_AS_DESCRIBED]
type ReturnReason = Literal[RefundReason.WITHDRAWAL] | ClaimReason


@dataclass(frozen=True)
class ReturnUnits:
    line: int  # the order line, 0 first
    quantity: int


@dataclass(frozen=True, kw_only=True)
class ReturnRequest:
    id: ReturnRequestId
    order_id: OrderId
    number: int  # of the order's, from 1
    reason: ReturnReason
    explanation: str
    state: ReturnState
    market_load_id: MarketLoadId  # what said that a service carries it back
    choice_id: MerchantReturnChoiceId | None  # none: the merchant had set nothing
    goes_back: bool  # or the buyer keeps the goods
    answer_due_at: datetime | None  # a claim's: staff decide it from then on
    closes_at: datetime | None  # from its label on: the last moment to send it
    requested_at: datetime
    rejected_because: str | None


# A row read under its row lock (`SELECT … FOR UPDATE`), made only by the lock
# function (docs/design-messaging.md §5). The order's lock is taken before it, the
# return's shipment's after it.
LockedReturn = NewType("LockedReturn", ReturnRequest)

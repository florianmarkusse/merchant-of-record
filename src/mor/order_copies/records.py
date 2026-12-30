"""An order kept in its merchant's shop too, as we know of it
(docs/design-in-shop.md §4)."""

from dataclasses import dataclass
from enum import StrEnum

from mor.ids import (
    OrderCopyId,
    OrderCopyRequestId,
    OrderId,
    ShopConnectionId,
    ShopOrderId,
)
from mor.messaging.guard import VendorRequestState


class OrderCopyState(StrEnum):
    """Matches the `order_copy_state` enum type."""

    ASKED = "asked"
    MADE = "made"
    NOT_TAKEN = "not_taken"  # the shop had too few, and made none
    FAILED = "failed"  # refused: the shop has none
    NEEDS_PERSON = "needs_person"  # the shop may have one, or will not cancel it
    DEDUPLICATING = "deduplicating"  # the shop may have two
    CANCELLING = "cancelling"
    CANCELLED = "cancelled"
    NOT_WANTED = "not_wanted"  # the order is not sent, and the shop has none


class LabelBooking(StrEnum):
    """When the label of an order that a shop gets too is booked. Matches the
    `label_booking` enum type."""

    ONCE_CONFIRMED = "once_confirmed"  # by the merchant
    ONCE_TAKEN = "once_taken"  # as soon as the shop took the goods from its stock


class Keeping(StrEnum):
    """What a merchant chooses for a shop: where its orders are, and when their label
    is booked."""

    OURS_ALONE = "ours_alone"
    ONCE_CONFIRMED = "once_confirmed"
    ONCE_TAKEN = "once_taken"


class CopyOperation(StrEnum):
    """Matches the `order_copy_operation` enum type."""

    CREATE = "create"
    CANCEL = "cancel"


@dataclass(frozen=True, kw_only=True)
class OrderCopy:
    id: OrderCopyId
    order_id: OrderId
    connection_id: ShopConnectionId
    state: OrderCopyState
    # Whether the shop was asked to take goods for it; once made, whether it did.
    takes_stock: bool
    shop_order_id: ShopOrderId | None
    made_number: int | None  # the shop's `copy_number`
    had_too_few: bool  # the shop once made none for that: its count is too low
    detail: str | None


@dataclass(frozen=True, kw_only=True)
class LockedCopy(OrderCopy):
    """Read under its order's row lock and its own (`lock_copy`, `lock_copies`)."""


@dataclass(frozen=True, kw_only=True)
class CopyAsk:
    """One request to the shop."""

    id: OrderCopyRequestId
    state: VendorRequestState
    sends: int
    target_shop_order_id: ShopOrderId | None  # exactly of a cancellation

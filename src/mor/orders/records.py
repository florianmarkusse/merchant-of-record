"""Order closed sets apart from the flow, so `mor.db.enums` can load them
(the flow imports the database)."""

from enum import StrEnum


class OrderState(StrEnum):
    """Matches the `order_state` enum type. Refunds (slice 8) add more."""

    PAID = "paid"


class ConfirmationState(StrEnum):
    """Matches the `order_confirmation_state` enum type
    (docs/design-storefront.md §7)."""

    AWAITING_MERCHANT = "awaiting_merchant"
    CONFIRMED = "confirmed"
    OUT_OF_STOCK = "out_of_stock"
    TIMED_OUT = "timed_out"
    CANCELLED = "cancelled"  # by the buyer, or by the merchant without a reason

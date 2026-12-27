"""A merchant's international shop with us, and its buyers' carts
(docs/design-storefront.md §3, §6)."""

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import StrEnum

from mor.ids import (
    CartId,
    CheckoutSessionId,
    MerchantId,
    StorefrontId,
    StorefrontSlug,
    VariantId,
)


CART_LIFETIME = timedelta(days=30)  # after its last change
MOST_LINES = 50
MOST_OF_ONE = 99


class StorefrontState(StrEnum):
    """Matches the `storefront_state` enum type."""

    PREVIEW = "preview"  # by its private link alone, and nothing is sold
    LIVE = "live"
    PAUSED = "paused"  # no new checkout; an open one can be paid
    CLOSED = "closed"  # the merchant's last shop uninstalled our app


@dataclass(frozen=True, kw_only=True)
class Storefront:
    id: StorefrontId
    merchant_id: MerchantId
    slug: StorefrontSlug
    state: StorefrontState
    preview_token: str = field(repr=False)
    marketplace_listed: bool
    example: bool  # ours, with made-up products: open without its token, never live


@dataclass(frozen=True)
class CartItem:
    variant_id: VariantId  # which its shop may have taken away since
    quantity: int


@dataclass(frozen=True, kw_only=True)
class Cart:
    id: CartId
    storefront_id: StorefrontId
    items: tuple[CartItem, ...]  # in the order they were added
    session_id: CheckoutSessionId | None  # the newest made from it
    changed_at: datetime


@dataclass(frozen=True, kw_only=True)
class LockedCart(Cart):
    """Read under the cart's row lock (`mor.storefront.carts.lock_cart`)."""

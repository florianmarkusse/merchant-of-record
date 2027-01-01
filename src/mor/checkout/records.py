"""Checkout sessions and what was sold (design-merchant-surfaces §3;
docs/design-quote.md §5, 4d-1)."""

from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from typing import NewType

from mor.carriers.records import Parcel
from mor.ids import (
    CheckoutAddressId,
    CheckoutSessionId,
    CountryCode,
    GoodsCategory,
    HsCode,
    MakerId,
    MerchantId,
    MerchantSku,
    QuoteId,
    ShopConnectionId,
    SkuClassificationId,
    StorefrontId,
    VariantId,
)
from mor.money.amount import Money


SESSION_LIFETIME = timedelta(hours=24)

# The only category we sell until the product gate is built
# (docs/design-shipments.md §12); the others stay in the market data.
OFFERED_CATEGORIES = frozenset({GoodsCategory("apparel")})


class SessionState(StrEnum):
    """Matches the `checkout_session_state` enum type (docs/design-quote.md §5,
    4d-2; docs/design-payments.md §4)."""

    OPEN = "open"  # no address yet
    QUOTING = "quoting"  # an address, and an input being fetched
    QUOTED = "quoted"  # its quote is made
    REFUSED = "refused"  # its quote is refused
    PAYING = "paying"  # an attempt is open; never expires meanwhile
    COMPLETED = "completed"  # paid: its order exists
    EXPIRED = "expired"
    CANCELED = "canceled"


class QuoteState(StrEnum):
    """Matches the `quote_state` enum type."""

    MADE = "made"
    REFUSED = "refused"


class AfterPayment(StrEnum):
    """Where the buyer lands once paid, as the merchant chose for the
    session (docs/design-payments.md §6). Matches the `after_payment` enum
    type."""

    OUR_PAGE = "our_page"  # the order page, with the invoice
    MERCHANT_PAGE = "merchant_page"  # return_url, with `session_id` added


# A buyer may give this many addresses per session (answered 19-Nov-2026),
# so a script cannot sweep countries through one cart.
MAX_ADDRESSES = 10


@dataclass(frozen=True, kw_only=True)
class Customs:
    description: str
    origin_country: CountryCode
    weight_g: int  # one unit's
    hs_code: HsCode  # ours: what we price and declare
    merchant_hs_code: HsCode | None  # the merchant's, as sent: only a hint


@dataclass(frozen=True, kw_only=True)
class SoldLine:
    """A line as the merchant sent it, under our classification of its
    SKU, snapshotted: a later change on the merchant's side, or a
    reclassification, never changes what was sold."""

    name: str
    quantity: int
    unit_price: Money  # tax-exclusive
    category: GoodsCategory
    merchant_sku: MerchantSku
    customs: Customs
    classification_id: SkuClassificationId  # gave `customs.hs_code`
    maker_id: MakerId | None  # None: a line of the API, which names none
    variant_id: VariantId | None  # the same; its shop may take it away since


@dataclass(frozen=True, kw_only=True)
class SessionDraft:
    lines: tuple[SoldLine, ...]
    parcel: Parcel
    merchant_reference: str | None
    return_url: str
    cancel_url: str
    after_payment: AfterPayment
    # Both None: of the API.
    storefront_id: StorefrontId | None  # the one we host, from its cart
    connection_id: ShopConnectionId | None  # the merchant's own shop, from its cart
    country: CountryCode | None  # where the buyer said to live, before an address
    framed_by: str | None  # the origin of the shop's page that may frame it


@dataclass(frozen=True, kw_only=True)
class CheckoutSession:
    id: CheckoutSessionId
    merchant_id: MerchantId
    state: SessionState
    lines: tuple[SoldLine, ...]
    parcel: Parcel
    merchant_reference: str | None
    return_url: str
    cancel_url: str
    after_payment: AfterPayment
    storefront_id: StorefrontId | None
    connection_id: ShopConnectionId | None
    country: CountryCode | None
    framed_by: str | None
    created_at: datetime
    expires_at: datetime
    address_id: CheckoutAddressId | None  # the newest address given
    quote_id: QuoteId | None  # its quote, once made or refused


# A row read under its row lock (`SELECT … FOR UPDATE`), made only by
# the lock function: the functions that change the row take this type, so
# pyright refuses a read-then-write on a row read without its lock
# (docs/design-messaging.md §5). It says the row was locked when
# read, not that the transaction holding the lock is still open.
LockedSession = NewType("LockedSession", CheckoutSession)

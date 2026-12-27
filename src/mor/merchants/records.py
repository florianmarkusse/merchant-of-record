"""Merchants and their API keys (docs/design-quote.md §5, 4d-1)."""

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum

from mor.ids import ApiKeyId, CountryCode, MerchantId


DEFAULT_DAILY_VENDOR_ASKS = 100  # decided 19-Nov-2026
# For all visitors of a merchant's storefront together. Past it a cart leaves shipping
# to checkout, which has no such limit, so no buyer is stopped.
DAILY_STOREFRONT_ASKS = 1000
# While its KYB is not approved, as anyone who installs our app becomes a merchant.
DAILY_STOREFRONT_ASKS_UNAPPROVED = 100


class VendorAskSource(StrEnum):
    """What a new vendor lookup was started for, each with a daily limit of its own.
    Matches the `vendor_ask_source` enum type."""

    API = "api"  # the merchant's estimates
    STOREFRONT = "storefront"


class KybState(StrEnum):
    """Ours, never the merchant's: only `approved` may take a new payment
    (docs/design-payments.md §6). Matches the `merchant_kyb_state` enum
    type."""

    PENDING = "pending"
    APPROVED = "approved"
    SUSPENDED = "suspended"


@dataclass(frozen=True, kw_only=True)
class Merchant:
    id: MerchantId
    legal_name: str
    display_name: str  # what buyers see
    country: CountryCode
    daily_vendor_asks: int  # new vendor lookups its estimates may start a day
    created_at: datetime
    kyb_state: KybState
    support_email: str | None  # shown to its buyers; set by the merchant


class KeyEnv(StrEnum):
    """Where a key works, as its text shows: `sk_test_…`. Matches the
    `api_key_env` enum type."""

    DEV = "dev"
    TEST = "test"
    LIVE = "live"


class KeyState(StrEnum):
    """Matches the `api_key_state` enum type."""

    ACTIVE = "active"
    REVOKED = "revoked"


@dataclass(frozen=True)
class NewKey:
    """A key as created: `text` is shown once and never stored."""

    id: ApiKeyId
    text: str


@dataclass(frozen=True)
class Authenticated:
    key_id: ApiKeyId
    merchant: Merchant


class ReturnChoice(StrEnum):
    """Matches the `return_choice` enum type."""

    KEEP_IT = "keep_it"
    RETURN_TO = "return_to"

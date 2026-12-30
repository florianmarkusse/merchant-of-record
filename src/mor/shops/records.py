"""Our app in merchants' shops, and the shops that installed it
(docs/design-storefront.md §3, §9). No secret shows in a `repr`."""

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import StrEnum

from mor.ids import (
    MerchantId,
    ShopAppId,
    ShopClientId,
    ShopConnectionId,
    ShopDomain,
    ShopPersonId,
    ShopSigningKeyId,
)
from mor.messaging.guard import DuplicateGuard
from mor.provider_accounts import ProviderAccountKind


class ShopPlatform(StrEnum):
    """Matches the `shop_platform` enum type."""

    FAKE = "fake"
    SHOPIFY = "shopify"
    MAGENTO = "magento"
    BIGCOMMERCE = "bigcommerce"
    WOOCOMMERCE = "woocommerce"


class TokenMode(StrEnum):
    """How a platform gives us a shop's tokens. Matches the `shop_token_mode` enum
    type."""

    SIGNED_KEY = "signed_key"  # for a request we sign, at any time
    REFRESH_TOKEN = "refresh_token"  # for the merchant's session, then by refreshing
    STATIC_CREDENTIAL = "static_credential"  # per-shop non-expiring credentials


class SyncMode(StrEnum):
    """How a platform tells us of changes. Matches the `shop_sync_mode` enum type."""

    WEBHOOKS = "webhooks"  # webhooks plus nightly comparison
    POLLING = "polling"  # no webhooks; frequent scheduled comparison


class CopyStock(StrEnum):
    """What an order we make in a shop does to its stock (docs/design-in-shop.md §1).
    Matches the `copy_stock` enum type."""

    TAKES_STOCK = "takes_stock"  # in one transaction there; refused if too few are left
    RECORDS_ONLY = "records_only"


@dataclass(frozen=True)
class OrderCopies:
    """A platform that takes orders from us, and what it promises of one sent twice."""

    stock: CopyStock
    guard: DuplicateGuard


class ConnectionState(StrEnum):
    """Matches the `shop_connection_state` enum type."""

    CONNECTED = "connected"
    NEEDS_RECONNECT = "needs_reconnect"  # until the merchant opens our app
    UNINSTALLED = "uninstalled"


class RedactionEnd(StrEnum):
    """Matches the `shop_redaction_end` enum type."""

    DELETED = "deleted"
    STILL_INSTALLED = "still_installed"  # it has our app: it asked long ago


class CatalogRunState(StrEnum):
    """Matches the `catalog_run_state` enum type."""

    RUNNING = "running"
    FINISHED = "finished"
    STOPPED = "stopped"  # the shop was lost while it ran
    REPLACED = "replaced"  # by a newer one, once the shop connected again


@dataclass(frozen=True)
class SigningKey:
    key_id: ShopSigningKeyId
    private_pem: str = field(repr=False)


@dataclass(frozen=True, kw_only=True)
class ShopApp:
    id: ShopAppId
    platform: ShopPlatform
    kind: ProviderAccountKind
    name: str
    # The platform's own. Shopify's is its admin's, as each shop has an address there.
    base_url: str
    timeout: timedelta
    token_mode: TokenMode
    sync_mode: SyncMode
    client_id: ShopClientId | None  # None in `static_credential`
    client_secret: str | None = field(repr=False)  # None in `static_credential`
    signing_key: SigningKey | None  # exactly in `signed_key`
    copies: OrderCopies | None  # as stored: `registry.order_copies` says what holds


@dataclass(frozen=True)
class OpenedShop:
    """Who opened our app, and in which shop, as the platform signed it."""

    shop_domain: ShopDomain
    person: ShopPersonId


@dataclass(frozen=True, kw_only=True)
class ShopAccess:
    """The tokens a shop gave us, in force."""

    token: str = field(repr=False)
    ends_at: datetime | None  # None in `static_credential`
    refresh_token: str | None = field(repr=False)  # exactly in `refresh_token`


@dataclass(frozen=True, kw_only=True)
class ShopConnection:
    id: ShopConnectionId
    app_id: ShopAppId
    merchant_id: MerchantId
    shop_domain: ShopDomain
    state: ConnectionState
    access_number: int
    access: ShopAccess | None  # exactly while connected
    write_key: str | None = field(repr=False)  # for order copies; None: it gets none
    copy_number: int  # the copies made and cancelled there so far


@dataclass(frozen=True, kw_only=True)
class LockedConnection(ShopConnection):
    """Read under the connection's row lock (`lock_connection`)."""

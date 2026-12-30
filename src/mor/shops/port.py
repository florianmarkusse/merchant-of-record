"""The shop port: whose session opened our app, a shop's tokens, what the shop is
called and looks like, its products, and what its webhooks say
(docs/design-storefront.md §2, §5, §9).
Our records and result unions, no platform's words.

A token call moves nothing and may always be sent again: a platform either gives a new
token, or refuses. So it has no duplicate guard, and a lost answer is only asked
again. Reading changes nothing either."""

import re
from dataclasses import dataclass, field
from datetime import timedelta
from urllib.parse import urlsplit

from mor.catalog.records import VariantDetails
from mor.ids import (
    BrandColor,
    CountryCode,
    LanguageCode,
    PublicOrderId,
    ShopDomain,
    ShopItemId,
    ShopOrderId,
    ShopProductId,
    ShopVariantId,
)
from mor.money.amount import Money
from mor.vendor_failures import CallFailure


_SHOP_DOMAIN = re.compile(r"[a-z0-9][a-z0-9.-]*")
_MEDIA_ORIGIN = re.compile(r"https://[a-z0-9.-]+(:[0-9]+)?")


def parse_shop_domain(text: str) -> ShopDomain | None:
    """A shop's permanent address there, as the tables' CHECK takes it."""
    if _SHOP_DOMAIN.fullmatch(text) is None:
        return None
    return ShopDomain(text)


def parse_media_origin(url: str) -> str | None:
    """The `https://host[:port]` origin of a self-hosted shop's media URL, for
    storefront `img-src` CSP, as `shop_connection`'s CHECK takes it."""
    parts = urlsplit(url)
    if parts.scheme != "https" or not parts.netloc:
        return None
    origin = f"https://{parts.netloc.lower()}"
    if _MEDIA_ORIGIN.fullmatch(origin) is None:
        return None
    return origin


@dataclass(frozen=True)
class SessionRefused:
    """Not a session the platform signed for our app, or one that has ended."""

    detail: str


@dataclass(frozen=True, kw_only=True)
class AccessGranted:
    token: str = field(repr=False)
    lasts: timedelta | None  # None: does not expire (`static_credential`)
    refresh_token: str | None = field(repr=False)


@dataclass(frozen=True)
class AccessRefused:
    """The shop does not have our app, or what we hold is no longer good. The
    platforms do not say which."""

    detail: str


@dataclass(frozen=True, kw_only=True)
class AdminFrame:
    """How a page of ours stands in a shop's admin."""

    script_url: str  # the platform's own, which gives our requests their session
    client_id_meta: str  # the `<meta>` in which that script looks for our client id
    framed_by: tuple[str, ...]  # the origins that may frame it, each in full


@dataclass(frozen=True)
class RetryHeader:
    """Beside a 401, it makes the platform's script ask again with a new session."""

    name: str
    value: str


type AccessResult = AccessGranted | AccessRefused | SessionRefused | CallFailure


@dataclass(frozen=True)
class SignedRequest:
    """A request for a token, signed with our own key, good for one try."""

    assertion: str = field(repr=False)


@dataclass(frozen=True)
class RefreshRequest:
    refresh_token: str = field(repr=False)


@dataclass(frozen=True)
class SessionRequest:
    session_token: str = field(repr=False)


@dataclass(frozen=True)
class StaticProbeRequest:
    """Checks whether a shop's non-expiring credential is still accepted."""

    token: str = field(repr=False)


# How a token is asked for: the first of a shop, the next one, or a probe.
type AccessRequest = (
    SignedRequest | RefreshRequest | SessionRequest | StaticProbeRequest
)


@dataclass(frozen=True, kw_only=True)
class ShopProfile:
    name: str
    country: CountryCode
    prices_include_tax: bool
    media_origin: str | None = None


type ProfileResult = ShopProfile | AccessRefused | CallFailure


@dataclass(frozen=True)
class ShopVariant:
    platform_variant_id: ShopVariantId
    platform_item_id: ShopItemId  # of its product's pools, the one it draws on
    details: VariantDetails


@dataclass(frozen=True)
class ShopPool:
    """What the shop counts, for one variant or several."""

    platform_item_id: ShopItemId  # what news of its stock names
    quantity: int | None  # below zero once oversold; None: the shop does not count it


@dataclass(frozen=True, kw_only=True)
class ShopProduct:
    """A product as the shop has it now, whole."""

    platform_product_id: ShopProductId
    active: bool
    language: LanguageCode
    title: str
    description_html: str  # foreign: `mor.catalog.descriptions`
    product_type: str | None
    option_names: tuple[str, ...]
    image_urls: tuple[str, ...]  # https only
    variants: tuple[ShopVariant, ...]  # in the shop's order, each id once
    pools: tuple[ShopPool, ...]  # each item once, and all that the variants name


@dataclass(frozen=True)
class ProductGone:
    """The shop has no such product any more."""


@dataclass(frozen=True)
class RateLimited:
    """Asked too often: the platform says when to ask again."""

    retry_after: timedelta


@dataclass(frozen=True)
class ShopBrand:
    """How the shop looks. None where it has none, or does not let us read it."""

    logo_url: str | None  # https only
    brand_color: BrandColor | None


type BrandResult = ShopBrand | AccessRefused | RateLimited | CallFailure

type ProductResult = (
    ShopProduct | ProductGone | AccessRefused | RateLimited | CallFailure
)


@dataclass(frozen=True)
class ListedProduct:
    """`product` is None where we cannot read it: reading it alone says why."""

    platform_product_id: ShopProductId
    product: ShopProduct | None


@dataclass(frozen=True, kw_only=True)
class CatalogPage:
    products: tuple[ListedProduct, ...]
    next_page: str | None  # the platform's own mark of it; None after the last
    prices_include_tax: bool  # the shop's setting, for all its products
    media_origin: str | None = None  # self-hosted shop's image origin, if any


type PageResult = CatalogPage | AccessRefused | RateLimited | CallFailure


# --- orders of ours, kept in the shop too (docs/design-in-shop.md §4) ----------------


@dataclass(frozen=True, kw_only=True)
class CopyLine:
    platform_variant_id: ShopVariantId
    name: str
    quantity: int
    unit_price: Money  # what the merchant receives, without tax
    takes_stock: bool


@dataclass(frozen=True, kw_only=True)
class ShippingAddress:
    """Where the parcel goes. The buyer's email and phone are not the shop's, which
    would write to them."""

    name: str
    line1: str
    line2: str | None
    city: str
    region: str | None
    postcode: str | None
    country: CountryCode


@dataclass(frozen=True, kw_only=True)
class CopyRequest:
    """`reference` is the same however often the order is sent."""

    reference: str
    order_number: PublicOrderId
    ships_to: ShippingAddress
    lines: tuple[CopyLine, ...]


@dataclass(frozen=True)
class ShopOrder:
    """One the shop has, made now or before."""

    shop_order_id: ShopOrderId
    took_stock: bool


@dataclass(frozen=True)
class TooFewLeft:
    """It has not as many as the order would take, so it made none."""


@dataclass(frozen=True)
class CopyRefused:
    """The shop will not have it, in its words."""

    detail: str


type CreateCopyResult = (
    ShopOrder | TooFewLeft | CopyRefused | AccessRefused | RateLimited | CallFailure
)


@dataclass(frozen=True)
class CopyCancelled:
    """Now or before, or the shop has no such order any more."""


type CancelCopyResult = (
    CopyCancelled | CopyRefused | AccessRefused | RateLimited | CallFailure
)


@dataclass(frozen=True)
class ShopOrders:
    """Those with our reference that are not cancelled, the oldest first."""

    orders: tuple[ShopOrder, ...]


type FindCopiesResult = ShopOrders | AccessRefused | RateLimited | CallFailure


@dataclass(frozen=True)
class Uninstalled:
    """Said of the shop that sent it."""


@dataclass(frozen=True)
class ProductChanged:
    """Made, changed or deleted."""

    platform_product_id: ShopProductId


@dataclass(frozen=True)
class StockChanged:
    """How much there is, or whether it is counted."""

    platform_item_id: ShopItemId


@dataclass(frozen=True)
class RedactionAsked:
    """The shop that sent it wants its data deleted."""


@dataclass(frozen=True)
class OtherNotice:
    """Nothing of ours listens to it."""


@dataclass(frozen=True)
class UndecodableNotice:
    detail: str


# What a webhook tells us. Never stored: its bytes are.
type ShopNotice = (
    Uninstalled
    | RedactionAsked
    | ProductChanged
    | StockChanged
    | OtherNotice
    | UndecodableNotice
)


@dataclass(frozen=True, kw_only=True)
class WebhookHeaders:
    """The names of the headers a platform sends beside the body. `delivery_header` is
    None where it documents no id."""

    signature_header: str
    shop_header: str
    topic_header: str
    delivery_header: str | None

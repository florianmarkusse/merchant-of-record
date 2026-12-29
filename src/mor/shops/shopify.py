"""Shopify (docs/design-storefront.md §2, §5, §9): its Admin GraphQL API and its signed
sessions and webhooks. Its docs were read on 27-Dec-2026. Our app there may read
products, inventory, locales and the shop's brand, and changes nothing.

The brand is in the Storefront API alone. The shop's Admin token opens that too, in a
header of its own, as it carries the permission `unauthenticated_read_product_listings`.

How a call ends, beside `mor.vendor_calls`:

- a token: `app_not_installed` is `AccessRefused`; on a refresh, 401 with
  `invalid_grant` is `AccessRefused` too (uninstalled, expired or already replaced);
  on a token exchange, 400 with `invalid_subject_token` is `SessionRefused`, so App
  Bridge retries with a fresh ID token. Any other refusal may be about our own key or
  secret, which must not disconnect every shop: `UndecodableBody`;
- a query: 401 is `AccessRefused`. 402 (a frozen shop), 403 and 423 (a locked one) say
  nothing of our app: `UndecodableBody`, so it is asked again;
- a 200 may still be a failure, in `errors`: `THROTTLED` is `RateLimited`, and
  `INTERNAL_SERVER_ERROR` is `OutcomeUnknown`;
- the brand: the Storefront API gives one refusal (403 with `ACCESS_DENIED`, seen on
  28-Dec-2026) to a token without the permission and to one it does not know. So the
  Admin API is asked what the shop granted us, where a token no longer good is a 401. A
  shop that has not granted the permission yet is one without a brand.

An id there is a `gid://` text, and we keep it so. A webhook gives the number alone.

What a query may cost is limited by what it asks for, so a page has few products and few
variants of each. A product with more variants than that is listed without what it is,
and read by itself."""

import math
import random
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from fractions import Fraction

import httpx2
from conventions_core import json_utils
from joserfc import jwt
from joserfc.errors import JoseError
from joserfc.jwk import OctKey, RSAKey

from mor.catalog.records import VariantDetails
from mor.ids import (
    CountryCode,
    LanguageCode,
    ShopDomain,
    ShopItemId,
    ShopPersonId,
    ShopProductId,
    ShopTopic,
    ShopVariantId,
    new_uuid7,
)
from mor.money.amount import InvalidAmount, Money, parse_major
from mor.money.currency import Currency
from mor.shops import reading
from mor.shops.calling import ill_matched, object_of
from mor.shops.port import (
    AccessGranted,
    AccessRefused,
    AccessRequest,
    AccessResult,
    AdminFrame,
    BrandResult,
    CatalogPage,
    ListedProduct,
    OtherNotice,
    PageResult,
    ProductChanged,
    ProductGone,
    ProductResult,
    ProfileResult,
    RateLimited,
    RedactionAsked,
    RefreshRequest,
    RetryHeader,
    SessionRefused,
    SessionRequest,
    ShopBrand,
    ShopNotice,
    ShopPool,
    ShopProduct,
    ShopProfile,
    ShopVariant,
    SignedRequest,
    StaticProbeRequest,
    StockChanged,
    UndecodableNotice,
    Uninstalled,
    WebhookHeaders,
)
from mor.shops.records import OpenedShop, ShopApp
from mor.vendor_calls import answer_to
from mor.vendor_failures import CallFailure, OutcomeUnknown, UndecodableBody
from mor.vendor_inbox import hmac_sha256_signed_base64


API_VERSION = "2026-10"
HEADERS = WebhookHeaders(
    signature_header="X-Shopify-Hmac-Sha256",
    shop_header="X-Shopify-Shop-Domain",
    topic_header="X-Shopify-Topic",
    # `X-Shopify-Event-Id` is shared by several deliveries.
    delivery_header="X-Shopify-Webhook-Id",
)
RETRY = RetryHeader("X-Shopify-Retry-Invalid-Session-Request", "1")
ADMIN = "https://admin.shopify.com"
IMAGE_ORIGIN = "https://cdn.shopify.com"  # each picture of a shop we read is there
APP_BRIDGE = "https://cdn.shopify.com/shopifycloud/app-bridge.js"
ASSERTION_LASTS = timedelta(minutes=4)  # five at most
ASSERTION_TYPE = "urn:ietf:params:oauth:client-assertion-type:jwt-bearer"
TOKEN_EXCHANGE_GRANT = "urn:ietf:params:oauth:grant-type:token-exchange"
ID_TOKEN_TYPE = "urn:ietf:params:oauth:token-type:id_token"
OFFLINE_TOKEN_TYPE = "urn:shopify:params:oauth:token-type:offline-access-token"
CLOCKS_DIFFER = timedelta(seconds=10)  # a session lasts a minute
# A query may cost 1,000 points at most, by what it asks for and not what it gets. Asked
# of a real store on 27-Dec-2026: 164 for a page of the comparison, 49 for a product
# alone, so all pages of the biggest product (441) fit in the 2,000 a shop has.
VARIANTS_ALONE = 250
PRODUCTS_PER_PAGE = 20
VARIANTS_LISTED = 25
MOST_VARIANT_PAGES = 50  # a product has 2,048 variants at most
PRODUCT_TOPICS = ("products/create", "products/update", "products/delete")
CUSTOMER_TOPICS = ("customers/data_request", "customers/redact")

_SHOP = re.compile(r"[a-z0-9][a-z0-9-]*\.myshopify\.com")
_ORIGIN = re.compile(rf"https://({_SHOP.pattern})")
_LOCALE = re.compile(r"([a-z]{2})(?:-[A-Za-z]+)?")
# Filipino has no code of two letters, and Tagalog, which it is based on, has.
_FILIPINO = "fil"
_TAGALOG = LanguageCode("tl")
_COUNTRY = re.compile(r"[A-Z]{2}")


class _Resource(StrEnum):
    PRODUCT = "Product"
    VARIANT = "ProductVariant"
    ITEM = "InventoryItem"


_GOODS = """
fragment Goods on Product {
  id title descriptionHtml productType status hasOnlyDefaultVariant
  options { name position }
  media(first: 10, query: "media_type:IMAGE") {
    nodes { ... on MediaImage { image { url } } }
  }
  variants(first: $variants, after: $after) {
    pageInfo { hasNextPage endCursor }
    nodes {
      id sku price inventoryQuantity
      selectedOptions { name value }
      inventoryItem {
        id tracked countryCodeOfOrigin harmonizedSystemCode
        measurement { weight { value unit } }
      }
    }
  }
}
"""
PRODUCT_QUERY = (
    """
query Product($id: ID!, $variants: Int!, $after: String) {
  shop { currencyCode }
  shopLocales(published: true) { locale primary }
  product(id: $id) { ...Goods }
}
"""
    + _GOODS
)
PAGE_QUERY = (
    """
query Products($first: Int!, $page: String, $variants: Int!, $after: String) {
  shop { currencyCode taxesIncluded }
  shopLocales(published: true) { locale primary }
  products(first: $first, after: $page, sortKey: ID) {
    pageInfo { hasNextPage endCursor }
    nodes { ...Goods }
  }
}
"""
    + _GOODS
)
SHOP_QUERY = """
query Shop { shop { name taxesIncluded shopAddress { countryCodeV2 } } }
"""
# As large as a storefront's header shows it on a sharp screen.
BRAND_QUERY = """
query Brand {
  shop {
    brand {
      logo { image { url(transform: { maxWidth: 720, maxHeight: 144 }) } }
      colors { primary { background } }
    }
  }
}
"""
BRAND_SCOPE = "unauthenticated_read_product_listings"
SCOPES_QUERY = """
query Scopes { currentAppInstallation { accessScopes { handle } } }
"""


# --- whose session, and our own signature --------------------------------------------


def read_session(
    app: ShopApp, session_token: str, now: datetime
) -> OpenedShop | SessionRefused:
    assert app.client_id is not None and app.client_secret is not None, app.name
    checks = jwt.JWTClaimsRegistry(
        now=int(now.timestamp()),
        leeway=int(CLOCKS_DIFFER.total_seconds()),
        aud={"essential": True, "value": str(app.client_id)},
        exp={"essential": True},
        nbf={"essential": True},
    )
    try:
        token = jwt.decode(
            session_token, OctKey.import_key(app.client_secret), algorithms=["HS256"]
        )
        checks.validate(token.claims)
    except (JoseError, ValueError) as error:
        return SessionRefused(type(error).__name__)
    shop, person = token.claims.get("dest"), token.claims.get("sub")
    if not isinstance(shop, str) or not isinstance(person, str):
        return SessionRefused("no `dest` or `sub`")
    origin = _ORIGIN.fullmatch(shop)
    if origin is None:
        return SessionRefused("`dest` is no shop's address")
    if token.claims.get("iss") != f"{shop}/admin":
        return SessionRefused("`iss` is not the shop's admin")
    return OpenedShop(ShopDomain(origin.group(1)), ShopPersonId(person))


def admin_frame(shop: str) -> AdminFrame | None:
    if _SHOP.fullmatch(shop) is None:
        return None
    return AdminFrame(
        script_url=APP_BRIDGE,
        client_id_meta="shopify-api-key",
        framed_by=(f"https://{shop}", ADMIN),
    )


def product_address(platform_product_id: ShopProductId) -> str:
    """App Bridge opens it in the admin around us."""
    return f"shopify://admin/products/{platform_product_id.rpartition('/')[2]}"


def _token_url(shop_domain: ShopDomain) -> str:
    return f"https://{shop_domain}/admin/oauth/access_token"


def sign_request(
    app: ShopApp, shop_domain: ShopDomain, now: datetime, rng: random.Random
) -> SignedRequest:
    """A new one for every try: Shopify takes each `jti` once, over all shops."""
    assert app.signing_key is not None, app.name  # `shop_app`'s CHECK
    issued = int(now.timestamp())
    assertion = jwt.encode(
        {"alg": "RS256", "kid": str(app.signing_key.key_id)},
        {
            "iss": str(app.client_id),
            "sub": str(app.client_id),
            "aud": _token_url(shop_domain),
            "iat": issued,
            "exp": issued + int(ASSERTION_LASTS.total_seconds()),
            "jti": str(new_uuid7(now, rng)),
        },
        RSAKey.import_key(app.signing_key.private_pem),
        algorithms=["RS256"],
    )
    return SignedRequest(assertion)


def _token_refusal(
    request: AccessRequest,
    status: int,
    answer: Mapping[str, object] | UndecodableBody,
) -> AccessRefused | SessionRefused | UndecodableBody:
    error = None if isinstance(answer, UndecodableBody) else answer.get("error")
    if error == "app_not_installed":
        return AccessRefused("app_not_installed")
    match request:
        case SignedRequest():
            pass
        case SessionRequest():
            if status == 400 and error == "invalid_subject_token":
                return SessionRefused("invalid_subject_token")
        case RefreshRequest():
            if status == 401 and error == "invalid_grant":
                return AccessRefused("invalid_grant")
        case StaticProbeRequest():
            raise AssertionError(request)
    return UndecodableBody(f"status {status}, error {error!r}")


async def ask_access(
    http: httpx2.AsyncClient,
    app: ShopApp,
    shop_domain: ShopDomain,
    request: AccessRequest,
) -> AccessResult:
    assert app.client_id is not None and app.client_secret is not None, app.name
    match request:
        case SignedRequest(assertion=assertion):
            # No client secret: Shopify refuses two ways of saying who we are.
            form = {
                "grant_type": "client_credentials",
                "client_id": str(app.client_id),
                "client_assertion": assertion,
                "client_assertion_type": ASSERTION_TYPE,
            }
        case SessionRequest(session_token=session_token):
            form = {
                "grant_type": TOKEN_EXCHANGE_GRANT,
                "client_id": str(app.client_id),
                "client_secret": app.client_secret,
                "subject_token": session_token,
                "subject_token_type": ID_TOKEN_TYPE,
                "requested_token_type": OFFLINE_TOKEN_TYPE,
                "expiring": "1",
            }
        case RefreshRequest(refresh_token=refresh_token):
            form = {
                "grant_type": "refresh_token",
                "client_id": str(app.client_id),
                "client_secret": app.client_secret,
                "refresh_token": refresh_token,
            }
        case StaticProbeRequest():
            raise AssertionError(request)
    # Asked for in JSON, or a refusal comes as a page for people.
    asked = http.build_request(
        "POST",
        _token_url(shop_domain),
        data=form,
        headers={"Accept": "application/json"},
    )
    response = await answer_to(http, app.timeout, asked)
    if not isinstance(response, httpx2.Response):
        return response
    answer = object_of(response.content)
    if response.status_code != 200:
        return _token_refusal(request, response.status_code, answer)
    if isinstance(answer, UndecodableBody):
        return answer
    token, seconds = answer.get("access_token"), answer.get("expires_in")
    if not isinstance(token, str) or token == "":
        return UndecodableBody("no access_token")
    if not reading.is_count(seconds) or seconds <= 0:
        return UndecodableBody(f"expires_in {seconds!r}")
    match request:
        case SignedRequest():
            refresh_token = None
        case SessionRequest() | RefreshRequest():
            refresh_token = answer.get("refresh_token")
            if not isinstance(refresh_token, str) or refresh_token == "":
                return UndecodableBody("no refresh_token")
    return AccessGranted(
        token=token, lasts=timedelta(seconds=seconds), refresh_token=refresh_token
    )


# --- a query, and how it ends --------------------------------------------------------


def _throttled_for(answer: Mapping[str, object]) -> timedelta:
    """Until the points the query asks for are there again."""
    extensions = json_utils.object_or_empty(answer.get("extensions"))
    cost = json_utils.object_or_empty(extensions.get("cost"))
    status = json_utils.object_or_empty(cost.get("throttleStatus"))
    asked = json_utils.finite_number(cost.get("requestedQueryCost"))
    there = json_utils.finite_number(status.get("currentlyAvailable"))
    restored = json_utils.finite_number(status.get("restoreRate"))
    if asked is None or there is None or restored is None or restored <= 0:
        return reading.SOONEST
    return reading.wait_of((asked - there) / restored)


def _codes_of(errors: object) -> list[str]:
    codes: list[str] = []
    for error in json_utils.list_or_empty(errors):
        code = json_utils.get_nested_safe(error, ("extensions", "code"))
        codes.append(code if isinstance(code, str) else "")
    return codes


def data_of(
    answer: Mapping[str, object],
) -> dict[str, object] | RateLimited | OutcomeUnknown | UndecodableBody:
    """What a 200 holds. An answer with any error is none, whatever came with it."""
    errors = answer.get("errors")
    if errors:
        codes = _codes_of(errors)
        if "THROTTLED" in codes:
            return RateLimited(_throttled_for(answer))
        if "INTERNAL_SERVER_ERROR" in codes:
            return OutcomeUnknown("INTERNAL_SERVER_ERROR")
        return UndecodableBody(f"errors {errors!r}"[:500])
    data = answer.get("data")
    if not json_utils.is_object(data):
        return UndecodableBody("no data")
    return data


async def _ask(
    http: httpx2.AsyncClient,
    app: ShopApp,
    shop_domain: ShopDomain,
    access_token: str,
    query: str,
    variables: Mapping[str, object],
) -> dict[str, object] | AccessRefused | RateLimited | CallFailure:
    request = http.build_request(
        "POST",
        f"https://{shop_domain}/admin/api/{API_VERSION}/graphql.json",
        json={"query": query, "variables": dict(variables)},
        headers={"X-Shopify-Access-Token": access_token},
    )
    response = await answer_to(http, app.timeout, request)
    if not isinstance(response, httpx2.Response):
        return response
    match response.status_code:
        case 200:
            answer = object_of(response.content)
            return answer if isinstance(answer, UndecodableBody) else data_of(answer)
        case 401:
            return AccessRefused("status 401")
        case 429:
            return RateLimited(reading.retry_after(response.headers.get("retry-after")))
        case status:
            return UndecodableBody(f"status {status}")


async def read_shop(
    http: httpx2.AsyncClient, app: ShopApp, shop_domain: ShopDomain, access_token: str
) -> ProfileResult:
    data = await _ask(http, app, shop_domain, access_token, SHOP_QUERY, {})
    if isinstance(data, RateLimited):
        return OutcomeUnknown("asked too often")  # the merchant opens our app again
    if not json_utils.is_object(data):
        return data
    shop = json_utils.object_or_empty(data.get("shop"))
    name = reading.text(shop.get("name"))
    if name is None:
        return UndecodableBody("a shop without a name")
    country = json_utils.get_nested_safe(shop, ("shopAddress", "countryCodeV2"))
    if not isinstance(country, str) or _COUNTRY.fullmatch(country) is None:
        return UndecodableBody(f"country {country!r}")
    include_tax = shop.get("taxesIncluded")
    if not isinstance(include_tax, bool):
        return UndecodableBody(f"taxesIncluded {include_tax!r}")
    return ShopProfile(
        name=name, country=CountryCode(country), prices_include_tax=include_tax
    )


async def _brand_refused(
    http: httpx2.AsyncClient, app: ShopApp, shop_domain: ShopDomain, access_token: str
) -> BrandResult:
    """Why, which the refusal itself does not say."""
    data = await _ask(http, app, shop_domain, access_token, SCOPES_QUERY, {})
    if not json_utils.is_object(data):
        return data
    scopes = json_utils.list_or_empty(
        json_utils.get_nested_safe(data, ("currentAppInstallation", "accessScopes"))
    )
    if not scopes:
        return UndecodableBody("no accessScopes")  # our app always has some
    for scope in scopes:
        if json_utils.object_or_empty(scope).get("handle") == BRAND_SCOPE:
            return UndecodableBody("the brand refused, with its permission granted")
    return ShopBrand(None, None)


async def read_brand(
    http: httpx2.AsyncClient, app: ShopApp, shop_domain: ShopDomain, access_token: str
) -> BrandResult:
    """Of its main colors the first."""
    request = http.build_request(
        "POST",
        f"https://{shop_domain}/api/{API_VERSION}/graphql.json",
        json={"query": BRAND_QUERY},
        headers={"Shopify-Storefront-Private-Token": access_token},
    )
    response = await answer_to(http, app.timeout, request)
    if not isinstance(response, httpx2.Response):
        return response
    match response.status_code:
        case 200:
            pass
        case 401:
            return AccessRefused("status 401")
        case 403:
            return await _brand_refused(http, app, shop_domain, access_token)
        case 429 | 430:
            return RateLimited(reading.retry_after(response.headers.get("retry-after")))
        case status:
            return UndecodableBody(f"status {status}")
    answer = object_of(response.content)
    if isinstance(answer, UndecodableBody):
        return answer
    if "ACCESS_DENIED" in _codes_of(answer.get("errors")):
        return await _brand_refused(http, app, shop_domain, access_token)
    data = data_of(answer)
    if not json_utils.is_object(data):
        return data
    shop = data.get("shop")
    if not json_utils.is_object(shop):
        return UndecodableBody("no shop")
    primary = json_utils.list_or_empty(
        json_utils.get_nested_safe(shop, ("brand", "colors", "primary"))
    )
    color = json_utils.object_or_empty(primary[0]) if primary else {}
    return ShopBrand(
        reading.picture(
            json_utils.get_nested_safe(shop, ("brand", "logo", "image", "url"))
        ),
        reading.brand_color(color.get("background")),
    )


# --- a product -----------------------------------------------------------------------


def _id_of(value: object, resource: _Resource) -> str | None:
    if not isinstance(value, str):
        return None
    if re.fullmatch(rf"gid://shopify/{resource}/[0-9]+", value) is None:
        return None
    return value


def _currency_of(data: Mapping[str, object]) -> Currency | UndecodableBody:
    currency = json_utils.get_nested_safe(data, ("shop", "currencyCode"))
    if not isinstance(currency, str) or currency not in Currency:
        return UndecodableBody(f"currency {currency!r}")
    return Currency(currency)


def _language_of(data: Mapping[str, object]) -> LanguageCode | UndecodableBody:
    """The shop's main language, which its products' own texts are in."""
    for listed in json_utils.list_or_empty(data.get("shopLocales")):
        each = json_utils.object_or_empty(listed)
        locale = each.get("locale")
        if each.get("primary") is not True or not isinstance(locale, str):
            continue
        if locale == _FILIPINO:
            return _TAGALOG
        found = _LOCALE.fullmatch(locale)
        if found is None:
            return UndecodableBody(f"language {locale!r}")
        return LanguageCode(found.group(1))
    return UndecodableBody("no main language")


def _price(value: object, currency: Currency) -> Money | None:
    """Decimal text, with as many decimals as Shopify likes. One that is no whole number
    of our minor units is not rounded, as the merchant is paid the price it names."""
    if not isinstance(value, str):
        return None
    digits = value.rstrip("0").rstrip(".") if "." in value else value
    price = parse_major(digits, currency)
    if isinstance(price, InvalidAmount) or not reading.is_price(price.amount_minor):
        return None
    return price


def _weight_g(value: object) -> int | None:
    """Rounded up, as a carrier does."""
    weight = json_utils.object_or_empty(value)
    number = json_utils.finite_number(weight.get("value"))
    if number is None:
        return None
    match weight.get("unit"):
        case "GRAMS":
            grams = Fraction(1)
        case "KILOGRAMS":
            grams = Fraction(1000)
        case "OUNCES":
            grams = Fraction("28.349523125")
        case "POUNDS":
            grams = Fraction("453.59237")
        case _:
            return None
    # Through its text, so that 0.21 is what the merchant wrote.
    return reading.weight_g(math.ceil(Fraction(repr(number)) * grams))


def _option_values(
    value: object, option_names: tuple[str, ...]
) -> tuple[str, ...] | None:
    """One per name of the product's, in that order."""
    if not json_utils.is_list(value):
        return None
    given: dict[str, str] = {}
    for listed in value:
        each = json_utils.object_or_empty(listed)
        name, chosen = reading.text(each.get("name")), reading.text(each.get("value"))
        if name is not None and chosen is not None:
            given[name] = chosen
    values: list[str] = []
    for name in option_names:
        if name not in given:
            return None
        values.append(given[name])
    return tuple(values)


@dataclass(frozen=True)
class _Counted:
    """A variant and its inventory item, which no other variant has."""

    variant: ShopVariant
    pool: ShopPool


def _variant(
    value: object, currency: Currency, option_names: tuple[str, ...]
) -> _Counted | UndecodableBody:
    answer = json_utils.object_or_empty(value)
    variant_id = _id_of(answer.get("id"), _Resource.VARIANT)
    if variant_id is None:
        return UndecodableBody(f"variant {answer.get('id')!r}")
    item = json_utils.object_or_empty(answer.get("inventoryItem"))
    item_id = _id_of(item.get("id"), _Resource.ITEM)
    if item_id is None:
        return UndecodableBody(f"item {item.get('id')!r} of {variant_id}")
    price = _price(answer.get("price"), currency)
    if price is None:
        return UndecodableBody(f"price {answer.get('price')!r} of {variant_id}")
    stock: int | None = None
    match item.get("tracked"):
        case True:
            counted = answer.get("inventoryQuantity")
            if not reading.is_count(counted):
                return UndecodableBody(f"stock {counted!r} of {variant_id}")
            stock = counted
        case False:
            pass  # the number beside it means nothing
        case tracked:
            return UndecodableBody(f"tracked {tracked!r} of {variant_id}")
    option_values = _option_values(answer.get("selectedOptions"), option_names)
    if option_values is None:
        return UndecodableBody(f"option values of {variant_id}")
    measurement = json_utils.object_or_empty(item.get("measurement"))
    variant = ShopVariant(
        ShopVariantId(variant_id),
        ShopItemId(item_id),
        VariantDetails(
            option_values=option_values,
            merchant_sku=reading.sku(answer.get("sku")),
            price=price,
            weight_g=_weight_g(measurement.get("weight")),
            origin_country=reading.country(item.get("countryCodeOfOrigin")),
            merchant_hs_code=reading.hs_code(item.get("harmonizedSystemCode")),
        ),
    )
    return _Counted(variant, ShopPool(ShopItemId(item_id), stock))


def _is_active(status: object) -> bool | None:
    """An unlisted product is sold by a direct link only, so it is not for our shop."""
    match status:
        case "ACTIVE":
            return True
        case "ARCHIVED" | "DRAFT" | "UNLISTED":
            return False
        case _:
            return None


def _option_names(answer: Mapping[str, object]) -> tuple[str, ...] | None:
    """None of a product with one variant only, for which Shopify makes up a name."""
    match answer.get("hasOnlyDefaultVariant"):
        case True:
            return ()
        case False:
            pass
        case _:
            return None
    options = answer.get("options")
    if not json_utils.is_list(options):
        return None
    names: dict[int, str] = {}
    for listed in options:
        each = json_utils.object_or_empty(listed)
        name, position = reading.text(each.get("name")), each.get("position")
        if name is None or not reading.is_count(position) or position in names:
            return None
        names[position] = name
    return tuple(names[position] for position in sorted(names))


def _image_urls(answer: Mapping[str, object]) -> tuple[str, ...]:
    """Without one that Shopify is still working on, which has no address yet."""
    media = json_utils.object_or_empty(answer.get("media"))
    urls: list[str] = []
    for each in json_utils.list_or_empty(media.get("nodes")):
        url = json_utils.get_nested_safe(each, ("image", "url"))
        if isinstance(url, str):
            urls.append(url)
    return reading.https_only(tuple(urls))


def product_of(
    answer: Mapping[str, object],
    variants: list[object],
    currency: Currency,
    language: LanguageCode,
) -> ShopProduct | UndecodableBody:
    """`variants`: all of them, from however many pages."""
    product_id = _id_of(answer.get("id"), _Resource.PRODUCT)
    if product_id is None:
        return UndecodableBody(f"product {answer.get('id')!r}")
    title = reading.text(answer.get("title"))
    if title is None:
        return UndecodableBody(f"no title of {product_id}")
    description = answer.get("descriptionHtml")
    if not isinstance(description, str):
        return UndecodableBody(f"no description of {product_id}")
    active = _is_active(answer.get("status"))
    if active is None:
        return UndecodableBody(f"status {answer.get('status')!r} of {product_id}")
    option_names = _option_names(answer)
    if option_names is None:
        return UndecodableBody(f"options of {product_id}")
    read: list[ShopVariant] = []
    pools: list[ShopPool] = []
    for each in variants:
        counted = _variant(each, currency, option_names)
        if isinstance(counted, UndecodableBody):
            return counted
        read.append(counted.variant)
        pools.append(counted.pool)
    wrong = ill_matched(read, pools)
    if wrong is not None:
        return wrong
    return ShopProduct(
        platform_product_id=ShopProductId(product_id),
        active=active,
        language=language,
        title=title,
        description_html=description,
        product_type=reading.text(answer.get("productType")),
        option_names=option_names,
        image_urls=_image_urls(answer),
        variants=tuple(read),
        pools=tuple(pools),
    )


@dataclass(frozen=True)
class _Nodes:
    """A page of a list."""

    nodes: list[object]
    following: str | None  # the mark of the next page; None after the last


def _nodes_of(value: object) -> _Nodes | None:
    answer = json_utils.object_or_empty(value)
    nodes = answer.get("nodes")
    page = json_utils.object_or_empty(answer.get("pageInfo"))
    if not json_utils.is_list(nodes):
        return None
    match page.get("hasNextPage"):
        case False:
            return _Nodes(nodes, None)
        case True:
            following = page.get("endCursor")
            if isinstance(following, str) and following != "":
                return _Nodes(nodes, following)
            return None
        case _:
            return None


async def read_product(
    http: httpx2.AsyncClient,
    app: ShopApp,
    shop_domain: ShopDomain,
    access_token: str,
    platform_product_id: ShopProductId,
) -> ProductResult:
    """With every page of its variants. What is changed in between comes with its own
    webhook, which reads it anew."""
    variants: list[object] = []
    after: str | None = None
    for _ in range(MOST_VARIANT_PAGES):
        data = await _ask(
            http,
            app,
            shop_domain,
            access_token,
            PRODUCT_QUERY,
            {"id": platform_product_id, "variants": VARIANTS_ALONE, "after": after},
        )
        if not json_utils.is_object(data):
            return data
        if "product" in data and data["product"] is None:
            return ProductGone()
        answer = json_utils.object_or_empty(data.get("product"))
        page = _nodes_of(answer.get("variants"))
        if page is None:
            return UndecodableBody(f"no variants of {platform_product_id}")
        variants.extend(page.nodes)
        if page.following is not None:
            after = page.following
            continue
        currency, language = _currency_of(data), _language_of(data)
        if isinstance(currency, UndecodableBody):
            return currency
        if isinstance(language, UndecodableBody):
            return language
        product = product_of(answer, variants, currency, language)
        if isinstance(product, UndecodableBody):
            return product
        if product.platform_product_id != platform_product_id:
            return UndecodableBody(f"{product.platform_product_id} was not asked for")
        return product
    return UndecodableBody(f"no end to the variants of {platform_product_id}")


async def read_page(
    http: httpx2.AsyncClient,
    app: ShopApp,
    shop_domain: ShopDomain,
    access_token: str,
    page: str | None,
) -> PageResult:
    data = await _ask(
        http,
        app,
        shop_domain,
        access_token,
        PAGE_QUERY,
        {
            "first": PRODUCTS_PER_PAGE,
            "page": page,
            "variants": VARIANTS_LISTED,
            "after": None,
        },
    )
    if not json_utils.is_object(data):
        return data
    currency, language = _currency_of(data), _language_of(data)
    if isinstance(currency, UndecodableBody):
        return currency
    if isinstance(language, UndecodableBody):
        return language
    include_tax = json_utils.get_nested_safe(data, ("shop", "taxesIncluded"))
    if not isinstance(include_tax, bool):
        return UndecodableBody(f"taxesIncluded {include_tax!r}")
    listed = _nodes_of(data.get("products"))
    if listed is None:
        return UndecodableBody("no products")
    products: list[ListedProduct] = []
    for each in listed.nodes:
        answer = json_utils.object_or_empty(each)
        product_id = _id_of(answer.get("id"), _Resource.PRODUCT)
        if product_id is None:
            return UndecodableBody(f"product {answer.get('id')!r}")
        product: ShopProduct | None = None
        variants = _nodes_of(answer.get("variants"))
        if variants is not None and variants.following is None:
            read = product_of(answer, variants.nodes, currency, language)
            if isinstance(read, ShopProduct):
                product = read
        products.append(ListedProduct(ShopProductId(product_id), product))
    return CatalogPage(
        products=tuple(products),
        next_page=listed.following,
        prices_include_tax=include_tax,
    )


# --- webhooks ------------------------------------------------------------------------


def verify_webhook(app: ShopApp, body: bytes, signature: str | None) -> bool:
    assert app.client_secret is not None, app.name
    return hmac_sha256_signed_base64(app.client_secret, body, signature)


def read_notice(topic: ShopTopic, body: bytes | None) -> ShopNotice:
    """Stock news names the item: how much there is of it at one place, or whether it is
    counted at all."""
    if topic == "app/uninstalled":
        return Uninstalled()
    if topic == "shop/redact":
        return RedactionAsked()
    if topic in PRODUCT_TOPICS or topic == "inventory_items/update":
        key = "id"
    elif topic == "inventory_levels/update":
        key = "inventory_item_id"
    else:
        return OtherNotice()
    if body is None:
        return OtherNotice()  # deleted with its shop's data before we read it
    answer = object_of(body)
    if isinstance(answer, UndecodableBody):
        return UndecodableNotice(answer.detail)
    number = answer.get(key)
    if not isinstance(number, int) or isinstance(number, bool) or number <= 0:
        return UndecodableNotice(f"{topic} names nothing")
    if topic in PRODUCT_TOPICS:
        return ProductChanged(
            ShopProductId(f"gid://shopify/{_Resource.PRODUCT}/{number}")
        )
    return StockChanged(ShopItemId(f"gid://shopify/{_Resource.ITEM}/{number}"))

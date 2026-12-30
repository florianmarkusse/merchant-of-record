"""Client for the fake shop platform (mor.dev_vendors.shop), shaped like any real
platform module: our records in, our result union out, never our database.

How a call ends, beside `mor.vendor_calls`:
- 401: `AccessRefused`;
- 429, for the products and the orders: `RateLimited`;
- 409, for a new order: `TooFewLeft`; 422, for an order: `CopyRefused`;
- anything else it does not document: `UndecodableBody`.

A session is a JWT signed with the app's client secret (HS256), and a request for a
token in `signed_key` one signed with the app's own key (RS256), as Shopify's are. A
webhook is signed with HMAC-SHA256 over the raw body under the client secret.
"""

import random
import re
from collections.abc import Mapping
from datetime import datetime, timedelta
from urllib.parse import quote, urlsplit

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
    ShopOrderId,
    ShopPersonId,
    ShopProductId,
    ShopTopic,
    ShopVariantId,
    new_uuid7,
)
from mor.messaging.guard import DuplicateGuard
from mor.money.amount import Money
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
    CancelCopyResult,
    CatalogPage,
    CopyCancelled,
    CopyRefused,
    CopyRequest,
    CreateCopyResult,
    FindCopiesResult,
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
    ShopOrder,
    ShopOrders,
    ShopPool,
    ShopProduct,
    ShopProfile,
    ShopVariant,
    SignedRequest,
    StaticProbeRequest,
    StockChanged,
    TooFewLeft,
    UndecodableNotice,
    Uninstalled,
    WebhookHeaders,
    parse_media_origin,
    parse_shop_domain,
)
from mor.shops.records import OpenedShop, ShopApp, TokenMode
from mor.vendor_calls import answer_to
from mor.vendor_failures import CallFailure, UndecodableBody
from mor.vendor_inbox import hmac_sha256_signed


HEADERS = WebhookHeaders(
    signature_header="Shop-Signature",
    shop_header="Shop-Domain",
    topic_header="Shop-Topic",
    delivery_header="Shop-Delivery-Id",
)
RETRY = RetryHeader("Shop-Retry-Session", "1")
ASSERTION_LASTS = timedelta(minutes=1)
COUNTRY = re.compile(r"[A-Z]{2}")
LANGUAGE = re.compile(r"[a-z]{2}")
PRODUCT_TOPICS = ("products/create", "products/update", "products/delete")
CUSTOMER_TOPICS = ("customers/data_request", "customers/redact")
STOCK_TOPIC = "inventory/update"


def _shop_url(app: ShopApp, shop_domain: ShopDomain) -> str:
    return f"{app.base_url}/{shop_domain}"


def read_session(
    app: ShopApp, session_token: str, now: datetime
) -> OpenedShop | SessionRefused:
    if app.client_id is None or app.client_secret is None:
        return SessionRefused("static_credential has no sessions")
    checks = jwt.JWTClaimsRegistry(
        now=int(now.timestamp()),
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
    shop_domain = parse_shop_domain(shop)
    if shop_domain is None:
        return SessionRefused("`dest` is no shop's address")
    return OpenedShop(shop_domain, ShopPersonId(person))


def admin_frame(app: ShopApp, shop: str) -> AdminFrame | None:
    if app.token_mode == TokenMode.STATIC_CREDENTIAL:
        return None
    if parse_shop_domain(shop) is None:
        return None
    platform = urlsplit(app.base_url)
    origin = f"{platform.scheme}://{platform.netloc}"
    return AdminFrame(
        script_url=f"{origin}/_fake/shop/js/bridge.js",
        client_id_meta="fake-shop-client",
        framed_by=(origin,),
    )


def product_address(
    app: ShopApp, shop_domain: ShopDomain, platform_product_id: ShopProductId
) -> str:
    product = quote(str(platform_product_id), safe="")
    return f"{_shop_url(app, shop_domain)}/admin/products/{product}"


def sign_request(
    app: ShopApp, shop_domain: ShopDomain, now: datetime, rng: random.Random
) -> SignedRequest:
    """A new one for every try: the platform takes each `jti` once."""
    assert app.signing_key is not None, app.name  # `shop_app`'s CHECK
    issued = int(now.timestamp())
    assertion = jwt.encode(
        {"alg": "RS256", "kid": str(app.signing_key.key_id)},
        {
            "iss": str(app.client_id),
            "sub": str(app.client_id),
            "aud": f"{_shop_url(app, shop_domain)}/token",
            "iat": issued,
            "exp": issued + int(ASSERTION_LASTS.total_seconds()),
            "jti": str(new_uuid7(now, rng)),
        },
        RSAKey.import_key(app.signing_key.private_pem),
        algorithms=["RS256"],
    )
    return SignedRequest(assertion)


def _form(app: ShopApp, request: AccessRequest) -> dict[str, str]:
    assert app.client_id is not None and app.client_secret is not None, app.name
    match request:
        case SignedRequest(assertion=assertion):
            return {
                "grant_type": "client_credentials",
                "client_id": str(app.client_id),
                "client_assertion": assertion,
            }
        case RefreshRequest(refresh_token=refresh_token):
            return {
                "grant_type": "refresh_token",
                "client_id": str(app.client_id),
                "client_secret": app.client_secret,
                "refresh_token": refresh_token,
            }
        case SessionRequest(session_token=session_token):
            return {
                "grant_type": "token_exchange",
                "client_id": str(app.client_id),
                "client_secret": app.client_secret,
                "subject_token": session_token,
            }
        case StaticProbeRequest():
            raise AssertionError(request)


async def _answer(
    http: httpx2.AsyncClient,
    app: ShopApp,
    method: str,
    url: str,
    form: Mapping[str, str] | None,
    headers: Mapping[str, str],
) -> httpx2.Response | AccessRefused | CallFailure:
    """An answer that is neither a refusal nor a failure of the platform's."""
    request = http.build_request(method, url, data=form, headers=headers)
    response = await answer_to(http, app.timeout, request)
    if isinstance(response, httpx2.Response) and response.status_code == 401:
        return AccessRefused(response.text)
    return response


async def _send(
    http: httpx2.AsyncClient,
    app: ShopApp,
    method: str,
    url: str,
    form: Mapping[str, str] | None,
    headers: Mapping[str, str],
) -> bytes | AccessRefused | CallFailure:
    """The body of a 200, or how the call ended otherwise."""
    response = await _answer(http, app, method, url, form, headers)
    if not isinstance(response, httpx2.Response):
        return response
    if response.status_code != 200:
        return UndecodableBody(f"status {response.status_code}")
    return response.content


async def ask_access(
    http: httpx2.AsyncClient,
    app: ShopApp,
    shop_domain: ShopDomain,
    request: AccessRequest,
) -> AccessResult:
    if isinstance(request, StaticProbeRequest):
        profile = await read_shop(http, app, shop_domain, request.token)
        if isinstance(profile, ShopProfile):
            return AccessGranted(token=request.token, lasts=None, refresh_token=None)
        return profile
    url = f"{_shop_url(app, shop_domain)}/token"
    response = await _answer(http, app, "POST", url, _form(app, request), {})
    if not isinstance(response, httpx2.Response):
        return response
    answer = object_of(response.content)
    if response.status_code != 200:
        if (
            isinstance(request, SessionRequest)
            and response.status_code == 400
            and not isinstance(answer, UndecodableBody)
            and answer.get("error") == "invalid_subject_token"
        ):
            return SessionRefused("invalid_subject_token")
        return UndecodableBody(f"status {response.status_code}")
    if isinstance(answer, UndecodableBody):
        return answer
    token, seconds = answer.get("access_token"), answer.get("expires_in")
    if not isinstance(token, str) or token == "":
        return UndecodableBody("no access_token")
    if not isinstance(seconds, int) or seconds <= 0:
        return UndecodableBody(f"expires_in {seconds!r}")
    match request:
        case SignedRequest():
            refresh_token = None
        case RefreshRequest() | SessionRequest():
            refresh_token = answer.get("refresh_token")
            if not isinstance(refresh_token, str) or refresh_token == "":
                return UndecodableBody("no refresh_token")
    return AccessGranted(
        token=token,
        lasts=timedelta(seconds=seconds),
        refresh_token=refresh_token,
    )


async def read_shop(
    http: httpx2.AsyncClient, app: ShopApp, shop_domain: ShopDomain, access_token: str
) -> ProfileResult:
    body = await _send(
        http,
        app,
        "GET",
        f"{_shop_url(app, shop_domain)}/shop",
        None,
        {"Shop-Access-Token": access_token},
    )
    if not isinstance(body, bytes):
        return body
    answer = object_of(body)
    if isinstance(answer, UndecodableBody):
        return answer
    name, country = answer.get("name"), answer.get("country")
    if not isinstance(name, str) or name.strip() == "":
        return UndecodableBody("a shop without a name")
    if not isinstance(country, str) or COUNTRY.fullmatch(country) is None:
        return UndecodableBody(f"country {country!r}")
    include_tax = answer.get("taxes_included")
    if not isinstance(include_tax, bool):
        return UndecodableBody(f"taxes_included {include_tax!r}")
    media_raw = answer.get("media_origin")
    media_origin = parse_media_origin(media_raw) if isinstance(media_raw, str) else None
    return ShopProfile(
        name=name,
        country=CountryCode(country),
        prices_include_tax=include_tax,
        media_origin=media_origin,
    )


async def read_brand(
    http: httpx2.AsyncClient, app: ShopApp, shop_domain: ShopDomain, access_token: str
) -> BrandResult:
    body = await _send(
        http,
        app,
        "GET",
        f"{_shop_url(app, shop_domain)}/brand",
        None,
        {"Shop-Access-Token": access_token},
    )
    if not isinstance(body, bytes):
        return body
    answer = object_of(body)
    if isinstance(answer, UndecodableBody):
        return answer
    return ShopBrand(
        reading.picture(answer.get("logo_url")),
        reading.brand_color(answer.get("color")),
    )


def verify_webhook(app: ShopApp, body: bytes, signature: str | None) -> bool:
    if app.client_secret is None:
        return False
    return hmac_sha256_signed(app.client_secret, body, signature)


def _variant(answer: object) -> ShopVariant | UndecodableBody:
    if not json_utils.is_object(answer):
        return UndecodableBody("a variant that is no object")
    platform_variant_id = answer.get("variant")
    if not isinstance(platform_variant_id, str) or platform_variant_id == "":
        return UndecodableBody("a variant without an id")
    platform_item_id = answer.get("item")
    if not isinstance(platform_item_id, str) or platform_item_id == "":
        return UndecodableBody(f"no item of {platform_variant_id}")
    price_minor = answer.get("price_minor")
    if not reading.is_price(price_minor):
        return UndecodableBody(f"price {price_minor!r} of {platform_variant_id}")
    currency = answer.get("currency")
    if not isinstance(currency, str) or currency not in Currency:
        return UndecodableBody(f"currency {currency!r} of {platform_variant_id}")
    option_values = reading.texts(answer.get("option_values"))
    if option_values is None:
        return UndecodableBody(f"option values of {platform_variant_id}")
    return ShopVariant(
        ShopVariantId(platform_variant_id),
        ShopItemId(platform_item_id),
        VariantDetails(
            option_values=option_values,
            merchant_sku=reading.sku(answer.get("sku")),
            price=Money(price_minor, Currency(currency)),
            weight_g=reading.weight_g(answer.get("weight_g")),
            origin_country=reading.country(answer.get("origin_country")),
            merchant_hs_code=reading.hs_code(answer.get("hs_code")),
        ),
    )


def _pool(answer: object) -> ShopPool | UndecodableBody:
    if not json_utils.is_object(answer):
        return UndecodableBody("a pool that is no object")
    platform_item_id = answer.get("item")
    if not isinstance(platform_item_id, str) or platform_item_id == "":
        return UndecodableBody("a pool without an item")
    stock = answer.get("stock", "none given")
    if stock is not None and not reading.is_count(stock):
        return UndecodableBody(f"stock {stock!r} of {platform_item_id}")
    return ShopPool(ShopItemId(platform_item_id), stock)


def product_of(answer: Mapping[str, object]) -> ShopProduct | UndecodableBody:
    """The fake's prices are in our minor units."""
    platform_product_id = answer.get("product")
    if not isinstance(platform_product_id, str) or platform_product_id == "":
        return UndecodableBody("a product without an id")
    title, description = answer.get("title"), answer.get("description")
    if not isinstance(title, str) or reading.text(title) is None:
        return UndecodableBody(f"no title of {platform_product_id}")
    if not isinstance(description, str):
        return UndecodableBody(f"no description of {platform_product_id}")
    active, language = answer.get("active"), answer.get("locale")
    if not isinstance(active, bool):
        return UndecodableBody(f"active {active!r} of {platform_product_id}")
    if not isinstance(language, str) or LANGUAGE.fullmatch(language) is None:
        return UndecodableBody(f"language {language!r} of {platform_product_id}")
    option_names = reading.texts(answer.get("option_names"))
    image_urls = reading.texts(answer.get("image_urls"))
    if option_names is None or image_urls is None:
        return UndecodableBody(f"options or images of {platform_product_id}")
    listed, counted = answer.get("variants"), answer.get("pools")
    if not json_utils.is_list(listed) or not json_utils.is_list(counted):
        return UndecodableBody(f"no variants or pools of {platform_product_id}")
    variants: list[ShopVariant] = []
    for each in listed:
        variant = _variant(each)
        if isinstance(variant, UndecodableBody):
            return variant
        variants.append(variant)
    pools: list[ShopPool] = []
    for each in counted:
        pool = _pool(each)
        if isinstance(pool, UndecodableBody):
            return pool
        pools.append(pool)
    wrong = ill_matched(variants, pools)
    if wrong is not None:
        return wrong
    return ShopProduct(
        platform_product_id=ShopProductId(platform_product_id),
        active=active,
        language=LanguageCode(language),
        title=reading.text(title) or title,
        description_html=description,
        product_type=reading.text(answer.get("product_type")),
        option_names=option_names,
        image_urls=reading.https_only(image_urls),
        variants=tuple(variants),
        pools=tuple(pools),
    )


async def _read(
    http: httpx2.AsyncClient, app: ShopApp, url: str, access_token: str
) -> dict[str, object] | ProductGone | AccessRefused | RateLimited | CallFailure:
    """The object of a 200 to a question about products."""
    response = await _answer(
        http, app, "GET", url, None, {"Shop-Access-Token": access_token}
    )
    if not isinstance(response, httpx2.Response):
        return response
    match response.status_code:
        case 200:
            return object_of(response.content)
        case 404:
            return ProductGone()
        case 429:
            return RateLimited(reading.retry_after(response.headers.get("retry-after")))
        case status:
            return UndecodableBody(f"status {status}")


async def read_product(
    http: httpx2.AsyncClient,
    app: ShopApp,
    shop_domain: ShopDomain,
    access_token: str,
    platform_product_id: ShopProductId,
) -> ProductResult:
    url = (
        f"{_shop_url(app, shop_domain)}/products/{quote(platform_product_id, safe='')}"
    )
    answer = await _read(http, app, url, access_token)
    if not json_utils.is_object(answer):
        return answer
    product = product_of(answer)
    if isinstance(product, UndecodableBody):
        return product
    if product.platform_product_id != platform_product_id:
        return UndecodableBody(f"{product.platform_product_id} was not asked for")
    return product


async def read_page(
    http: httpx2.AsyncClient,
    app: ShopApp,
    shop_domain: ShopDomain,
    access_token: str,
    page: str | None,
) -> PageResult:
    url = f"{_shop_url(app, shop_domain)}/products"
    if page is not None:
        url += f"?after={quote(page, safe='')}"
    answer = await _read(http, app, url, access_token)
    if isinstance(answer, ProductGone):
        return UndecodableBody("status 404")
    if not json_utils.is_object(answer):
        return answer
    listed, following = answer.get("products"), answer.get("next")
    if not json_utils.is_list(listed):
        return UndecodableBody("no products")
    if following is not None and (not isinstance(following, str) or following == ""):
        return UndecodableBody(f"next {following!r}")
    include_tax = answer.get("taxes_included")
    if not isinstance(include_tax, bool):
        return UndecodableBody(f"taxes_included {include_tax!r}")
    products: list[ListedProduct] = []
    for each in listed:
        if not json_utils.is_object(each):
            return UndecodableBody("a product that is no object")
        platform_product_id = each.get("product")
        if not isinstance(platform_product_id, str) or platform_product_id == "":
            return UndecodableBody("a product without an id")
        product = product_of(each)
        if isinstance(product, UndecodableBody):
            product = None
        products.append(ListedProduct(ShopProductId(platform_product_id), product))
    media_raw = answer.get("media_origin")
    media_origin = parse_media_origin(media_raw) if isinstance(media_raw, str) else None
    return CatalogPage(
        products=tuple(products),
        next_page=following,
        prices_include_tax=include_tax,
        media_origin=media_origin,
    )


# --- orders of ours (docs/design-in-shop.md §4) --------------------------------------


async def _write(
    http: httpx2.AsyncClient,
    app: ShopApp,
    method: str,
    url: str,
    write_key: str,
    body: object,
) -> httpx2.Response | AccessRefused | RateLimited | CopyRefused | CallFailure:
    request = http.build_request(
        method, url, json=body, headers={"Shop-Write-Key": write_key}
    )
    response = await answer_to(http, app.timeout, request)
    if not isinstance(response, httpx2.Response):
        return response
    match response.status_code:
        case 401:
            return AccessRefused(response.text)
        case 422:
            return CopyRefused(response.text)
        case 429:
            return RateLimited(reading.retry_after(response.headers.get("retry-after")))
        case _:
            return response


def _shop_order(answer: object) -> ShopOrder | UndecodableBody:
    if not json_utils.is_object(answer):
        return UndecodableBody("an order that is no object")
    named, took_stock = answer.get("order"), answer.get("took_stock")
    if not isinstance(named, str) or named == "":
        return UndecodableBody("an order without an id")
    if not isinstance(took_stock, bool):
        return UndecodableBody(f"took_stock {took_stock!r} of {named}")
    return ShopOrder(ShopOrderId(named), took_stock)


async def create_copy(
    http: httpx2.AsyncClient,
    app: ShopApp,
    shop_domain: ShopDomain,
    write_key: str,
    request: CopyRequest,
) -> CreateCopyResult:
    lines: list[dict[str, object]] = []
    for line in request.lines:
        lines.append(
            {
                "variant": line.platform_variant_id,
                "name": line.name,
                "quantity": line.quantity,
                "price_minor": line.unit_price.amount_minor,
                "currency": line.unit_price.currency,
                "takes_stock": line.takes_stock,
            }
        )
    to = request.ships_to
    body = {
        "reference": request.reference,
        "number": request.order_number,
        "ships_to": {
            "name": to.name,
            "line1": to.line1,
            "line2": to.line2,
            "city": to.city,
            "region": to.region,
            "postcode": to.postcode,
            "country": str(to.country),
        },
        "lines": lines,
        "keyed": app.copies is not None
        and app.copies.guard == DuplicateGuard.VENDOR_CONSTRAINT,
    }
    url = f"{_shop_url(app, shop_domain)}/orders"
    response = await _write(http, app, "POST", url, write_key, body)
    if not isinstance(response, httpx2.Response):
        return response
    match response.status_code:
        case 200:
            return _shop_order(object_of(response.content))
        case 409:
            return TooFewLeft()
        case status:
            return UndecodableBody(f"status {status}")


async def cancel_copy(
    http: httpx2.AsyncClient,
    app: ShopApp,
    shop_domain: ShopDomain,
    write_key: str,
    shop_order_id: ShopOrderId,
    *,
    put_back: bool,
) -> CancelCopyResult:
    named = quote(shop_order_id, safe="")
    url = f"{_shop_url(app, shop_domain)}/orders/{named}/cancel"
    response = await _write(http, app, "POST", url, write_key, {"put_back": put_back})
    if not isinstance(response, httpx2.Response):
        return response
    match response.status_code:
        case 204 | 404:
            return CopyCancelled()
        case status:
            return UndecodableBody(f"status {status}")


async def find_copies(
    http: httpx2.AsyncClient,
    app: ShopApp,
    shop_domain: ShopDomain,
    write_key: str,
    reference: str,
) -> FindCopiesResult:
    url = f"{_shop_url(app, shop_domain)}/orders?reference={quote(reference, safe='')}"
    response = await _write(http, app, "GET", url, write_key, None)
    if isinstance(response, CopyRefused):
        return UndecodableBody("status 422")
    if not isinstance(response, httpx2.Response):
        return response
    if response.status_code != 200:
        return UndecodableBody(f"status {response.status_code}")
    answer = object_of(response.content)
    if isinstance(answer, UndecodableBody):
        return answer
    listed = answer.get("orders")
    if not json_utils.is_list(listed):
        return UndecodableBody("no orders")
    found: list[ShopOrder] = []
    for each in listed:
        order = _shop_order(each)
        if isinstance(order, UndecodableBody):
            return order
        found.append(order)
    return ShopOrders(tuple(found))


def read_notice(topic: ShopTopic, body: bytes | None) -> ShopNotice:
    if topic == "app/uninstalled":
        return Uninstalled()
    if topic == "shop/redact":
        return RedactionAsked()
    if topic not in PRODUCT_TOPICS and topic != STOCK_TOPIC:
        return OtherNotice()
    if body is None:
        return OtherNotice()  # deleted with its shop's data before we read it
    answer = object_of(body)
    if isinstance(answer, UndecodableBody):
        return UndecodableNotice(answer.detail)
    named = answer.get("item" if topic == STOCK_TOPIC else "product")
    if not isinstance(named, str) or named == "":
        return UndecodableNotice(f"{topic} names nothing")
    if topic == STOCK_TOPIC:
        return StockChanged(ShopItemId(named))
    return ProductChanged(ShopProductId(named))

"""BigCommerce store-level REST API: catalog reads and order copies
(docs/design-storefront.md §12, docs/design-in-shop.md §4, §6)."""

import re
from dataclasses import dataclass, field
from fractions import Fraction
from urllib.parse import quote

import httpx2
import msgspec
from conventions_core import json_utils

from mor.catalog.records import VariantDetails
from mor.ids import (
    CountryCode,
    LanguageCode,
    ShopDomain,
    ShopItemId,
    ShopOrderId,
    ShopProductId,
    ShopVariantId,
)
from mor.money.amount import format_major
from mor.money.currency import Currency
from mor.shops import reading
from mor.shops.calling import ill_matched, object_of
from mor.shops.port import (
    AccessRefused,
    CancelCopyResult,
    CatalogPage,
    CopyCancelled,
    CopyRefused,
    CopyRequest,
    CreateCopyResult,
    FindCopiesResult,
    ListedProduct,
    PageResult,
    ProductGone,
    ProductResult,
    ProfileResult,
    RateLimited,
    ShopOrder,
    ShopOrders,
    ShopPool,
    ShopProduct,
    ShopProfile,
    ShopVariant,
)
from mor.shops.records import ShopApp
from mor.vendor_calls import answer_to
from mor.vendor_failures import CallFailure, Unavailable, UndecodableBody


ORDER_EMAIL = "orders@bordertabby.com"
_AWAITING_FULFILLMENT = 11
_CANCELLED_STATUS = 5
_ORDERS_PER_PAGE = 250
_MAX_FIND_PAGES = 100


def _grams_of(unit: str | None) -> Fraction | None:
    """What a store can set its unit to is "LBS | Ounces | KGS | Grams | Tonnes" (the
    units-of-measurement settings, read 29-Dec-2026). The store information gives no
    list of its own, so the full names are read too."""
    match unit:
        case "LBS" | "Pounds":
            return Fraction(45359237, 100000)
        case "Ounces":
            return Fraction(45359237, 1600000)
        case "KGS" | "Kilograms":
            return Fraction(1000)
        case "Grams":
            return Fraction(1)
        case "Tonnes":
            return Fraction(1_000_000)
        case _:
            return None


@dataclass(frozen=True)
class _Store:
    app: ShopApp
    domain: ShopDomain
    token: str = field(repr=False)


@dataclass(frozen=True, kw_only=True)
class _Config:
    profile: ShopProfile
    currency: Currency
    language: LanguageCode
    grams: Fraction


async def _get(
    http: httpx2.AsyncClient, store: _Store, path: str
) -> dict[str, object] | AccessRefused | RateLimited | CallFailure | ProductGone:
    if (
        re.fullmatch("[a-z0-9]+", store.domain) is None
        or re.fullmatch("[!-~]+", store.token) is None
    ):
        return AccessRefused("invalid store hash or token")
    request = http.build_request(
        "GET",
        f"https://api.bigcommerce.com/stores/{store.domain}/{path}",
        headers={"X-Auth-Token": store.token, "Accept": "application/json"},
    )
    answer = await answer_to(http, store.app.timeout, request)
    if not isinstance(answer, httpx2.Response):
        return answer
    if answer.status_code == 401:
        return AccessRefused("unauthorized")
    if answer.status_code == 429:
        delay = answer.headers.get("X-Rate-Limit-Time-Reset-Ms", "")
        if re.fullmatch("[0-9]{1,9}", delay):
            return RateLimited(reading.wait_of(int(delay) / 1000))
        return RateLimited(reading.retry_after(answer.headers.get("Retry-After")))
    if answer.status_code == 404 and path.startswith("v3/catalog/products/"):
        return ProductGone()
    if answer.status_code != 200:
        return UndecodableBody(f"status {answer.status_code}")
    return object_of(answer.content)


async def _config(
    http: httpx2.AsyncClient, store: _Store
) -> _Config | AccessRefused | RateLimited | CallFailure:
    info = await _get(http, store, "v2/store")
    if isinstance(info, ProductGone):
        raise AssertionError(info)
    if not isinstance(info, dict):
        return info
    country = reading.country(info.get("country_code"))
    name = reading.text(info.get("name"))
    language = reading.text(info.get("language"))
    unit = reading.text(info.get("weight_units"))
    grams = _grams_of(unit)
    if (
        country is None
        or name is None
        or language is None
        or not re.fullmatch("[a-z]{2}", language[:2])
        or grams is None
    ):
        return UndecodableBody("store information")
    try:
        currency = Currency(reading.text(info.get("currency")) or "")
    except ValueError:
        return UndecodableBody("unsupported currency")
    taxes = await _get(http, store, "v3/tax/settings")
    if isinstance(taxes, ProductGone):
        raise AssertionError(taxes)
    if not isinstance(taxes, dict):
        return taxes
    included = json_utils.object_or_empty(taxes.get("data")).get(
        "tax_entered_with_prices"
    )
    if not isinstance(included, bool):
        return UndecodableBody("tax_entered_with_prices")
    return _Config(
        profile=ShopProfile(name=name, country=country, prices_include_tax=included),
        currency=currency,
        language=LanguageCode(language[:2]),
        grams=grams,
    )


async def read_shop(
    http: httpx2.AsyncClient, app: ShopApp, shop_domain: ShopDomain, access_token: str
) -> ProfileResult:
    config = await _config(http, _Store(app, shop_domain, access_token))
    if isinstance(config, RateLimited):
        return Unavailable("rate_limited")
    return config.profile if isinstance(config, _Config) else config


def _identifier(value: object) -> str | None:
    if reading.is_count(value) and value > 0:
        return str(value)
    return None


def _products_item(product_key: str) -> ShopItemId:
    """A count that all variants of a product share. A variant with a count of its own
    is that item, under an id that a product may have too."""
    return ShopItemId(f"product-{product_key}")


# The main one first, then the shop's order, then its id.
type _Rank = tuple[int, int, int]


@dataclass(frozen=True)
class _Picture:
    rank: _Rank
    url: str


def _rank_of(picture: _Picture) -> _Rank:
    return picture.rank


def _pictures(images: list[object]) -> tuple[str, ...]:
    """In the shop's own order, its main picture first. The list of products and a
    product alone give them in different orders (seen on a real store on
    01-Jan-2027), and a product has to read the same from both."""
    found: list[_Picture] = []
    for item in images:
        image = json_utils.object_or_empty(item)
        url = reading.picture(image.get("url_standard"))
        if url is None or not re.fullmatch(
            r"https://cdn[0-9]*\.bigcommerce\.com/.*", url
        ):
            continue
        order = image.get("sort_order")
        key = image.get("id")
        rank = (
            0 if image.get("is_thumbnail") is True else 1,
            order if reading.is_count(order) else 0,
            key if reading.is_count(key) else 0,
        )
        found.append(_Picture(rank, url))
    found.sort(key=_rank_of)
    urls: list[str] = []
    for picture in found:
        urls.append(picture.url)
    return tuple(urls)


def _product(raw: dict[str, object], config: _Config) -> ShopProduct | UndecodableBody:
    key = _identifier(raw.get("id"))
    title = reading.text(raw.get("name"))
    description = raw.get("description")
    tracking = raw.get("inventory_tracking")
    listed = raw.get("variants")
    images = raw.get("images")
    if (
        key is None
        or title is None
        or not isinstance(description, str)
        or not json_utils.is_list(listed)
        or not json_utils.is_list(images)
    ):
        return UndecodableBody("catalog product")
    if tracking not in ("none", "product", "variant"):
        return UndecodableBody("inventory tracking")
    pools: list[ShopPool] = []
    if tracking == "product":
        count = raw.get("inventory_level")
        if not reading.is_count(count):
            return UndecodableBody("product inventory")
        pools.append(ShopPool(_products_item(key), max(0, count)))
    variants: list[ShopVariant] = []
    names: list[str] = []
    for item in listed:
        row = json_utils.object_or_empty(item)
        variant_key = _identifier(row.get("id"))
        options = row.get("option_values")
        if variant_key is None or not json_utils.is_list(options):
            return UndecodableBody("variant")
        if row.get("purchasing_disabled") is True:
            continue
        labels: list[str] = []
        axes: list[str] = []
        for option in options:
            choice = json_utils.object_or_empty(option)
            axis = reading.text(choice.get("option_display_name"))
            label = reading.text(choice.get("label"))
            if axis is None or label is None:
                return UndecodableBody("option")
            axes.append(axis)
            labels.append(label)
        if variants and names != axes:
            return UndecodableBody("inconsistent product options")
        names = axes
        platform_item_id = ShopItemId(variant_key)
        match tracking:
            case "product":
                platform_item_id = _products_item(key)
            case "variant":
                level = row.get("inventory_level")
                if not reading.is_count(level):
                    return UndecodableBody("variant inventory")
                pools.append(ShopPool(platform_item_id, max(0, level)))
            case "none":
                pools.append(ShopPool(platform_item_id, None))
        price_value = row.get("calculated_price")
        if price_value is None:
            price_value = row.get("price")
        price = reading.price_of(
            raw.get("price") if price_value is None else price_value, config.currency
        )
        if isinstance(price, UndecodableBody):
            return price
        weight = row.get("weight")
        variants.append(
            ShopVariant(
                ShopVariantId(variant_key),
                platform_item_id,
                VariantDetails(
                    option_values=tuple(labels),
                    merchant_sku=reading.sku(row.get("sku")),
                    price=price,
                    weight_g=reading.weight_grams(
                        raw.get("weight") if weight is None else weight, config.grams
                    ),
                    origin_country=None,
                    merchant_hs_code=None,
                ),
            )
        )
    wrong = ill_matched(variants, pools)
    if wrong is not None:
        return wrong
    return ShopProduct(
        platform_product_id=ShopProductId(key),
        active=raw.get("is_visible") is True
        and raw.get("type") == "physical"
        and raw.get("availability") == "available",
        language=config.language,
        title=title,
        description_html=description,
        product_type=None,
        option_names=tuple(names),
        image_urls=_pictures(images),
        variants=tuple(variants),
        pools=tuple(pools),
    )


async def read_product(
    http: httpx2.AsyncClient,
    app: ShopApp,
    shop_domain: ShopDomain,
    access_token: str,
    platform_product_id: ShopProductId,
) -> ProductResult:
    if not re.fullmatch("[1-9][0-9]*", platform_product_id):
        return UndecodableBody("product id")
    store = _Store(app, shop_domain, access_token)
    config = await _config(http, store)
    if not isinstance(config, _Config):
        return config
    body = await _get(
        http,
        store,
        f"v3/catalog/products/{platform_product_id}?include=variants,images",
    )
    if not isinstance(body, dict):
        return body
    product = _product(json_utils.object_or_empty(body.get("data")), config)
    if (
        isinstance(product, ShopProduct)
        and product.platform_product_id != platform_product_id
    ):
        return UndecodableBody("wrong product")
    return product


async def read_page(
    http: httpx2.AsyncClient,
    app: ShopApp,
    shop_domain: ShopDomain,
    access_token: str,
    page: str | None,
) -> PageResult:
    number = "1" if page is None else page
    if not re.fullmatch("[1-9][0-9]{0,9}", number):
        return UndecodableBody("page number")
    store = _Store(app, shop_domain, access_token)
    config = await _config(http, store)
    if not isinstance(config, _Config):
        return config
    body = await _get(
        http,
        store,
        f"v3/catalog/products?include=variants,images&sort=id&direction=asc&limit=50&page={number}",
    )
    if isinstance(body, ProductGone):
        raise AssertionError(body)
    if not isinstance(body, dict):
        return body
    items = body.get("data")
    pagination = json_utils.object_or_empty(
        json_utils.object_or_empty(body.get("meta")).get("pagination")
    )
    total = pagination.get("total_pages")
    if (
        not reading.is_count(total)
        or total < 0
        or pagination.get("current_page") != int(number)
        or not json_utils.is_list(items)
    ):
        return UndecodableBody("catalog page")
    products: list[ListedProduct] = []
    for item in items:
        raw = json_utils.object_or_empty(item)
        key = _identifier(raw.get("id"))
        if key is None:
            return UndecodableBody("product id")
        product = _product(raw, config)
        products.append(
            ListedProduct(
                ShopProductId(key),
                product if isinstance(product, ShopProduct) else None,
            )
        )
    return CatalogPage(
        products=tuple(products),
        next_page=str(int(number) + 1) if int(number) < total else None,
        prices_include_tax=config.profile.prices_include_tax,
    )


# --- order copies (Orders V2 REST, docs/design-in-shop.md §4, §6) --------------------


@dataclass(frozen=True)
class _PersonName:
    first: str
    last: str


def _split_name(full_name: str) -> _PersonName:
    parts = full_name.strip().split(None, 1)
    if len(parts) == 2:
        return _PersonName(parts[0], parts[1])
    if len(parts) == 1:
        return _PersonName(parts[0], "-")
    return _PersonName("Buyer", "-")


def _country_name(code: CountryCode) -> str:
    match str(code):
        case "ID":
            return "Indonesia"
        case "MY":
            return "Malaysia"
        case "PH":
            return "Philippines"
        case "SG":
            return "Singapore"
        case "TH":
            return "Thailand"
        case "VN":
            return "Vietnam"
        case _:
            return str(code)


class _AddressOut(
    msgspec.Struct, frozen=True, forbid_unknown_fields=True, kw_only=True
):
    first_name: str
    last_name: str
    company: str
    street_1: str
    street_2: str
    city: str
    state: str
    zip: str
    country: str
    country_iso2: CountryCode
    email: str


class _CustomLineOut(
    msgspec.Struct, frozen=True, forbid_unknown_fields=True, kw_only=True
):
    """Custom line item: records the merchant's amount without touching store stock."""

    name: str
    quantity: int
    price_ex_tax: str
    price_inc_tax: str


class _CreateOrderOut(
    msgspec.Struct, frozen=True, forbid_unknown_fields=True, kw_only=True
):
    status: int = msgspec.field(name="status_id")
    reference: str = msgspec.field(name="external_id")
    external_source: str
    staff_notes: str
    billing_address: _AddressOut
    shipping_addresses: tuple[_AddressOut, ...]
    products: tuple[_CustomLineOut, ...]


class _CancelOrderOut(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    status: int = msgspec.field(name="status_id")


def _error_detail(response: httpx2.Response) -> str:
    try:
        parsed = json_utils.loads(response.content)
    except ValueError:
        return f"status {response.status_code}"
    if json_utils.is_list(parsed) and parsed:
        first = json_utils.object_or_empty(parsed[0])
        message = first.get("message")
        if isinstance(message, str) and message != "":
            return message
    body = json_utils.object_or_empty(parsed)
    for key in ("title", "message"):
        value = body.get(key)
        if isinstance(value, str) and value != "":
            return value
    return f"status {response.status_code}"


async def _send_orders(
    http: httpx2.AsyncClient,
    store: _Store,
    method: str,
    path: str,
    body: bytes | None = None,
) -> httpx2.Response | AccessRefused | RateLimited | CallFailure:
    if (
        re.fullmatch("[a-z0-9]+", store.domain) is None
        or re.fullmatch("[!-~]+", store.token) is None
    ):
        return AccessRefused("invalid store hash or token")
    headers = {"X-Auth-Token": store.token, "Accept": "application/json"}
    if body is not None:
        headers["Content-Type"] = "application/json"
    request = http.build_request(
        method,
        f"https://api.bigcommerce.com/stores/{store.domain}/{path}",
        headers=headers,
        content=body,
    )
    answer = await answer_to(http, store.app.timeout, request)
    if not isinstance(answer, httpx2.Response):
        return answer
    if answer.status_code in (401, 403):
        return AccessRefused("unauthorized")
    if answer.status_code == 429:
        delay = answer.headers.get("X-Rate-Limit-Time-Reset-Ms", "")
        if re.fullmatch("[0-9]{1,9}", delay):
            return RateLimited(reading.wait_of(int(delay) / 1000))
        return RateLimited(reading.retry_after(answer.headers.get("Retry-After")))
    return answer


async def create_copy(
    http: httpx2.AsyncClient,
    app: ShopApp,
    shop_domain: ShopDomain,
    write_key: str,
    request: CopyRequest,
) -> CreateCopyResult:
    """Create a records-only order copy via BigCommerce Orders V2 (`POST /v2/orders`).
    Custom line items carry the merchant's exact amounts without altering store stock,
    and `POST /v2/orders` sends no customer emails."""
    to = request.ships_to
    buyer = _split_name(to.name)
    country = _country_name(to.country)
    postcode = to.postcode if to.postcode else "-"
    billing = _AddressOut(
        first_name="BorderTabby",
        last_name="-",
        company="BorderTabby",
        street_1=to.line1,
        street_2=to.line2 or "",
        city=to.city,
        state=to.region or "",
        zip=postcode,
        country=country,
        country_iso2=to.country,
        email=ORDER_EMAIL,
    )
    shipping = _AddressOut(
        first_name=buyer.first,
        last_name=buyer.last,
        company="",
        street_1=to.line1,
        street_2=to.line2 or "",
        city=to.city,
        state=to.region or "",
        zip=postcode,
        country=country,
        country_iso2=to.country,
        email=ORDER_EMAIL,
    )
    lines: list[_CustomLineOut] = []
    for line in request.lines:
        unit = format_major(line.unit_price)
        lines.append(
            _CustomLineOut(
                name=line.name,
                quantity=line.quantity,
                price_ex_tax=unit,
                price_inc_tax=unit,
            )
        )
    payload = _CreateOrderOut(
        status=_AWAITING_FULFILLMENT,
        reference=request.reference,
        external_source="BorderTabby",
        staff_notes=f"BorderTabby order {request.order_number}",
        billing_address=billing,
        shipping_addresses=(shipping,),
        products=tuple(lines),
    )
    response = await _send_orders(
        http,
        _Store(app, shop_domain, write_key),
        "POST",
        "v2/orders",
        msgspec.json.encode(payload),
    )
    if not isinstance(response, httpx2.Response):
        return response
    if response.status_code in (400, 422):
        return CopyRefused(_error_detail(response))
    if response.status_code not in (200, 201):
        return UndecodableBody(f"status {response.status_code}")
    body = object_of(response.content)
    if isinstance(body, UndecodableBody):
        return body
    order_id = _identifier(body.get("id"))
    if order_id is None:
        return UndecodableBody("order id")
    return ShopOrder(ShopOrderId(order_id), took_stock=False)


async def cancel_copy(
    http: httpx2.AsyncClient,
    app: ShopApp,
    shop_domain: ShopDomain,
    write_key: str,
    shop_order_id: ShopOrderId,
    *,
    put_back: bool,
) -> CancelCopyResult:
    """Cancel an order copy (`PUT /v2/orders/{id}` with `status_id=5`). `put_back` is
    unused because BigCommerce copies are `RECORDS_ONLY` (custom line items take no
    stock)."""
    _ = put_back
    if re.fullmatch("[1-9][0-9]*", shop_order_id) is None:
        return UndecodableBody("order id")
    response = await _send_orders(
        http,
        _Store(app, shop_domain, write_key),
        "PUT",
        f"v2/orders/{shop_order_id}",
        msgspec.json.encode(_CancelOrderOut(_CANCELLED_STATUS)),
    )
    if not isinstance(response, httpx2.Response):
        return response
    if response.status_code in (200, 204, 404):
        return CopyCancelled()
    if response.status_code in (400, 422):
        return CopyRefused(_error_detail(response))
    return UndecodableBody(f"status {response.status_code}")


async def find_copies(
    http: httpx2.AsyncClient,
    app: ShopApp,
    shop_domain: ShopDomain,
    write_key: str,
    reference: str,
) -> FindCopiesResult:
    """Find non-cancelled copies with `external_id == reference`, oldest first. Filters
    by our own billing email (`ORDER_EMAIL`) so only our copies are scanned."""
    store = _Store(app, shop_domain, write_key)
    encoded_email = quote(ORDER_EMAIL, safe="")
    matches: list[ShopOrder] = []
    for page in range(1, _MAX_FIND_PAGES + 1):
        response = await _send_orders(
            http,
            store,
            "GET",
            f"v2/orders?email={encoded_email}&sort=id:asc&limit={_ORDERS_PER_PAGE}&page={page}",
        )
        if not isinstance(response, httpx2.Response):
            return response
        if response.status_code == 204:
            return ShopOrders(tuple(matches))
        if response.status_code != 200:
            return UndecodableBody(f"status {response.status_code}")
        try:
            rows = json_utils.loads(response.content)
        except ValueError as error:
            return UndecodableBody(f"json: {error}")
        if not json_utils.is_list(rows):
            return UndecodableBody("orders list")
        for item in rows:
            row = json_utils.object_or_empty(item)
            order_id = _identifier(row.get("id"))
            status_id = row.get("status_id")
            if order_id is None or not reading.is_count(status_id):
                return UndecodableBody("order row")
            if row.get("external_id") == reference and status_id != _CANCELLED_STATUS:
                matches.append(ShopOrder(ShopOrderId(order_id), took_stock=False))
        if len(rows) < _ORDERS_PER_PAGE:
            return ShopOrders(tuple(matches))
    return UndecodableBody("too many order pages")

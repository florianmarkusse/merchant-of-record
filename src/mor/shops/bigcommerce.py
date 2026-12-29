"""BigCommerce store-level read-only API (design-storefront §12)."""

import re
from dataclasses import dataclass, field
from fractions import Fraction

import httpx2
from conventions_core import json_utils

from mor.catalog.records import VariantDetails
from mor.ids import LanguageCode, ShopDomain, ShopItemId, ShopProductId, ShopVariantId
from mor.money.currency import Currency
from mor.shops import reading
from mor.shops.calling import ill_matched, object_of
from mor.shops.port import (
    AccessRefused,
    CatalogPage,
    ListedProduct,
    PageResult,
    ProductGone,
    ProductResult,
    ProfileResult,
    RateLimited,
    ShopPool,
    ShopProduct,
    ShopProfile,
    ShopVariant,
)
from mor.shops.records import ShopApp
from mor.vendor_calls import answer_to
from mor.vendor_failures import CallFailure, Unavailable, UndecodableBody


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
    urls: list[str] = []
    for image in images:
        url = reading.picture(json_utils.object_or_empty(image).get("url_standard"))
        if url is not None and re.fullmatch(
            r"https://cdn[0-9]*\.bigcommerce\.com/.*", url
        ):
            urls.append(url)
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
        image_urls=tuple(urls),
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

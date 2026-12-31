"""Magento 2 / Adobe Commerce (docs/design-storefront.md §2, §5, §9, §12;
docs/design-in-shop.md §2, §4, §6): its REST V1 API over OAuth 1.0a (HMAC-SHA256) for
reading store configuration, products (simple and configurable), attributes and
inventory (MSI with legacy `stock_item` fallback), plus order copies through our
extension (`extensions/magento/`). Docs read on 29-Dec-2026 and 30-Dec-2026.

A simple product may be listed alone and be an option of several configurables at once
(`catalog_product_super_link` is unique on the pair, read on 30-Dec-2026). Listed alone,
its variant has its `entity_id`; as an option, its parent's and its own (`20-21`). Each
draws on the pool named by its own, as it is one physical good.

How a call ends, beside `mor.vendor_calls`:
- 401: `AccessRefused` (integration revoked, deactivated or bad credentials);
- 429: `RateLimited`, using `Retry-After` (default 60 s);
- 404 on a single product lookup: `ProductGone`; on MSI endpoints: falls back to
  legacy `extension_attributes.stock_item`;
- anything else: `UndecodableBody`.

Magento Open Source has no built-in webhooks and no embedded admin iframe. Sync runs by
periodic full comparisons (`SyncMode.POLLING`), and integration credentials do not
expire (`TokenMode.STATIC_CREDENTIAL`). Standard `/V1/store/storeConfigs` does not
expose `tax/calculation/price_includes_tax`, so we report `prices_include_tax = True`
and let the merchant confirm once how to read its prices (§4)."""

import base64
import hashlib
import hmac
import random
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from fractions import Fraction
from typing import NewType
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
from mor.money.currency import Currency
from mor.shops import extension_copies, reading
from mor.shops.calling import ill_matched
from mor.shops.port import (
    AccessRefused,
    CancelCopyResult,
    CatalogPage,
    CopyRequest,
    CreateCopyResult,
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
    parse_media_origin,
)
from mor.shops.records import ShopApp
from mor.vendor_calls import answer_to
from mor.vendor_failures import (
    CallFailure,
    OutcomeUnknown,
    Unavailable,
    UndecodableBody,
)


PAGE_SIZE = 50
DEFAULT_RETRY_AFTER = timedelta(seconds=60)
_COUNTRY = re.compile(r"[A-Z]{2}")
_LANGUAGE = re.compile(r"[a-z]{2}")
# Visibility 1 = Not Visible Individually (child simple of a configurable).
_NOT_VISIBLE_INDIVIDUALLY = 1
_STATUS_ENABLED = 1
_MagentoWebsite = NewType("_MagentoWebsite", int)
_MagentoStock = NewType("_MagentoStock", int)
_MagentoAttribute = NewType("_MagentoAttribute", str)


@dataclass(frozen=True)
class QueryParam:
    key: str
    value: str


class MagentoCredentials(
    msgspec.Struct, frozen=True, forbid_unknown_fields=True, kw_only=True
):
    """Per-shop OAuth 1.0a integration credentials, sealed in `shop_connection`."""

    consumer_key: str
    consumer_secret: str
    access_token: str
    access_token_secret: str


def encode_credentials(credentials: MagentoCredentials) -> str:
    return msgspec.json.encode(credentials).decode("ascii")


def decode_credentials(raw: str) -> MagentoCredentials | None:
    try:
        creds = msgspec.json.decode(raw, type=MagentoCredentials)
    except msgspec.ValidationError, msgspec.DecodeError:
        return None
    if (
        not creds.consumer_key
        or not creds.consumer_secret
        or not creds.access_token
        or not creds.access_token_secret
    ):
        return None
    return creds


# --- OAuth 1.0a (HMAC-SHA256) --------------------------------------------------------


def _pct(value: str) -> str:
    """RFC 5849 §3.6 percent-encoding."""
    return quote(value, safe="-._~")


def oauth_header(
    method: str,
    base_url: str,
    params: Sequence[QueryParam],
    credentials: MagentoCredentials,
    now: datetime,
    rng: random.Random,
) -> str:
    """Build an RFC 5849 OAuth 1.0a `Authorization` header with `HMAC-SHA256`."""
    oauth_params: list[QueryParam] = [
        QueryParam("oauth_consumer_key", credentials.consumer_key),
        QueryParam("oauth_nonce", rng.randbytes(16).hex()),
        QueryParam("oauth_signature_method", "HMAC-SHA256"),
        QueryParam("oauth_timestamp", str(int(now.timestamp()))),
        QueryParam("oauth_token", credentials.access_token),
        QueryParam("oauth_version", "1.0"),
    ]
    all_encoded: list[QueryParam] = []
    for param in (*params, *oauth_params):
        all_encoded.append(QueryParam(_pct(param.key), _pct(param.value)))
    all_encoded.sort(key=lambda p: (p.key, p.value))
    param_string = "&".join(f"{p.key}={p.value}" for p in all_encoded)
    base_string = f"{method.upper()}&{_pct(base_url)}&{_pct(param_string)}"
    signing_key = (
        f"{_pct(credentials.consumer_secret)}&{_pct(credentials.access_token_secret)}"
    )
    digest = hmac.new(
        signing_key.encode("ascii"), base_string.encode("ascii"), hashlib.sha256
    ).digest()
    signature = base64.b64encode(digest).decode("ascii")
    header_params = sorted(
        (*oauth_params, QueryParam("oauth_signature", signature)),
        key=lambda p: p.key,
    )
    rendered = ", ".join(f'{_pct(p.key)}="{_pct(p.value)}"' for p in header_params)
    return f"OAuth {rendered}"


# --- pure helpers --------------------------------------------------------------------


def product_address(shop_domain: ShopDomain, platform_product_id: ShopProductId) -> str:
    product = quote(str(platform_product_id), safe="")
    return f"https://{shop_domain}/admin/catalog/product/edit/id/{product}/"


# --- HTTP calls ----------------------------------------------------------------------


def _rest_url(shop_domain: ShopDomain, path: str) -> str:
    return f"https://{shop_domain}/rest/V1/{path}"


@dataclass(frozen=True)
class _NotFound:
    """404 from Magento."""


@dataclass(frozen=True)
class _JsonBody:
    value: object


type _JsonAnswer = _JsonBody | _NotFound | AccessRefused | RateLimited | CallFailure
_STOP = (AccessRefused, RateLimited, Unavailable, OutcomeUnknown, UndecodableBody)


def _retry_after(response: httpx2.Response) -> timedelta:
    header = response.headers.get("retry-after")
    if header is not None and header.strip().isdigit():
        seconds = int(header.strip())
        if 1 <= seconds <= 3600:
            return timedelta(seconds=seconds)
    return DEFAULT_RETRY_AFTER


async def _get_json(
    http: httpx2.AsyncClient,
    app: ShopApp,
    shop_domain: ShopDomain,
    credentials: MagentoCredentials,
    path: str,
    params: Sequence[QueryParam],
    now: datetime,
    rng: random.Random,
) -> _JsonAnswer:
    url = _rest_url(shop_domain, path)
    auth = oauth_header("GET", url, params, credentials, now, rng)
    query: dict[str, str] = {}
    for param in params:
        query[param.key] = param.value
    request = http.build_request(
        "GET",
        url,
        params=query,
        headers={"Authorization": auth, "Accept": "application/json"},
    )
    response = await answer_to(http, app.timeout, request)
    if not isinstance(response, httpx2.Response):
        return response
    if response.status_code == 401:
        return AccessRefused("unauthorized")
    if response.status_code == 404:
        return _NotFound()
    if response.status_code == 429:
        return RateLimited(_retry_after(response))
    if response.status_code != 200:
        return UndecodableBody(f"status {response.status_code}")
    try:
        return _JsonBody(json_utils.loads(response.content))
    except ValueError as error:
        return UndecodableBody(f"not json: {error}")


# --- store config & MSI stock --------------------------------------------------------


@dataclass(frozen=True, kw_only=True)
class _StoreConfig:
    website: _MagentoWebsite
    language: LanguageCode
    currency: Currency
    weight_unit_grams: Fraction
    media_base: str
    media_origin: str | None


def _parse_store_config(data: object) -> _StoreConfig | UndecodableBody:
    if not json_utils.is_list(data) or not data:
        return UndecodableBody("storeConfigs is not a non-empty list")
    chosen: Mapping[str, object] | None = None
    for entry in data:
        if not json_utils.is_object(entry):
            continue
        if chosen is None or entry.get("code") == "default":
            chosen = entry
            if entry.get("code") == "default":
                break
    if chosen is None:
        return UndecodableBody("storeConfigs has no store object")
    website_id = chosen.get("website_id")
    if not isinstance(website_id, int) or isinstance(website_id, bool):
        return UndecodableBody(f"website_id {website_id!r}")
    locale = chosen.get("locale")
    if not isinstance(locale, str) or len(locale) < 2:
        return UndecodableBody(f"locale {locale!r}")
    lang = locale[:2].lower()
    if _LANGUAGE.fullmatch(lang) is None:
        return UndecodableBody(f"locale {locale!r}")
    currency_raw = chosen.get("base_currency_code")
    if not isinstance(currency_raw, str):
        return UndecodableBody(f"base_currency_code {currency_raw!r}")
    try:
        currency = Currency(currency_raw)
    except ValueError:
        return UndecodableBody(f"unsupported currency {currency_raw!r}")
    weight_unit = chosen.get("weight_unit")
    if weight_unit == "kgs":
        unit_grams = Fraction(1000)
    elif weight_unit == "lbs":
        # 1 lb = 453.59237 g exact (international avoirdupois pound).
        unit_grams = Fraction(45359237, 100000)
    else:
        return UndecodableBody(f"weight_unit {weight_unit!r}")
    media_raw = chosen.get("secure_base_media_url")
    if not isinstance(media_raw, str) or not media_raw:
        return UndecodableBody(f"secure_base_media_url {media_raw!r}")
    media_base = media_raw if media_raw.endswith("/") else f"{media_raw}/"
    return _StoreConfig(
        website=_MagentoWebsite(website_id),
        language=LanguageCode(lang),
        currency=currency,
        weight_unit_grams=unit_grams,
        media_base=media_base,
        media_origin=parse_media_origin(media_base),
    )


async def _read_store_config(
    http: httpx2.AsyncClient,
    app: ShopApp,
    shop_domain: ShopDomain,
    credentials: MagentoCredentials,
    now: datetime,
    rng: random.Random,
) -> _StoreConfig | AccessRefused | RateLimited | CallFailure:
    raw = await _get_json(
        http, app, shop_domain, credentials, "store/storeConfigs", (), now, rng
    )
    if isinstance(raw, _STOP):
        return raw
    if isinstance(raw, _NotFound):
        return UndecodableBody("storeConfigs returned 404")
    return _parse_store_config(raw.value)


async def _resolve_stock(
    http: httpx2.AsyncClient,
    app: ShopApp,
    shop_domain: ShopDomain,
    credentials: MagentoCredentials,
    website: _MagentoWebsite,
    now: datetime,
    rng: random.Random,
) -> _MagentoStock | None | AccessRefused | RateLimited | CallFailure:
    """Resolve the website's MSI stock number; None when MSI is not enabled."""
    websites = await _get_json(
        http, app, shop_domain, credentials, "store/websites", (), now, rng
    )
    if isinstance(websites, _STOP):
        return websites
    if isinstance(websites, _NotFound) or not json_utils.is_list(websites.value):
        return None
    website_code: str | None = None
    for site in websites.value:
        if (
            json_utils.is_object(site)
            and site.get("id") == int(website)
            and isinstance(site.get("code"), str)
        ):
            website_code = str(site["code"])
            break
    if website_code is None:
        return None
    resolved = await _get_json(
        http,
        app,
        shop_domain,
        credentials,
        f"inventory/stock-resolver/website/{quote(website_code, safe='')}",
        (),
        now,
        rng,
    )
    if isinstance(resolved, _STOP):
        return resolved
    if isinstance(resolved, _NotFound):
        return None
    if json_utils.is_object(resolved.value):
        stock_id = resolved.value.get("stock_id")
        if isinstance(stock_id, int) and not isinstance(stock_id, bool):
            return _MagentoStock(stock_id)
    return None


# --- product & variant decoding ------------------------------------------------------


def _custom_attrs(raw: Mapping[str, object]) -> dict[str, object]:
    attrs: dict[str, object] = {}
    for entry in json_utils.list_or_empty(raw.get("custom_attributes")):
        if not json_utils.is_object(entry):
            continue
        code = entry.get("attribute_code")
        if isinstance(code, str):
            attrs[code] = entry.get("value")
    return attrs


def _origin_of(attrs: Mapping[str, object]) -> CountryCode | None:
    raw = attrs.get("country_of_manufacture")
    if isinstance(raw, str) and _COUNTRY.fullmatch(raw) is not None:
        return CountryCode(raw)
    return None


def _images_of(raw: Mapping[str, object], media_base: str) -> tuple[str, ...]:
    urls: list[str] = []
    for entry in json_utils.list_or_empty(raw.get("media_gallery_entries")):
        if not json_utils.is_object(entry):
            continue
        if entry.get("media_type") != "image" or entry.get("disabled") is True:
            continue
        path = entry.get("file")
        if not isinstance(path, str) or not path:
            continue
        joined = (
            f"{media_base}catalog/product{path}"
            if path.startswith("/")
            else f"{media_base}catalog/product/{path}"
        )
        checked = reading.picture(joined)
        if checked is not None and checked not in urls:
            urls.append(checked)
    return tuple(urls)


def _entity_id(raw: Mapping[str, object]) -> int | None:
    value = raw.get("id")
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return value
    return None


@dataclass(frozen=True)
class _LegacyStock:
    manage_stock: bool
    is_in_stock: bool
    qty: int


def _parse_stock_item(stock_item: Mapping[str, object]) -> _LegacyStock:
    """Decode `stock_item` from `extension_attributes` or `/V1/stockItems/{sku}`."""
    manage = stock_item.get("manage_stock")
    manage_stock = True if not isinstance(manage, bool) else manage
    in_stock_raw = stock_item.get("is_in_stock")
    is_in_stock = True if not isinstance(in_stock_raw, bool) else in_stock_raw
    qty_raw = stock_item.get("qty")
    qty = 0
    if isinstance(qty_raw, (int, float)) and not isinstance(qty_raw, bool):
        qty = max(0, int(qty_raw))
    return _LegacyStock(manage_stock, is_in_stock, qty)


async def _read_stock_item(
    http: httpx2.AsyncClient,
    app: ShopApp,
    shop_domain: ShopDomain,
    credentials: MagentoCredentials,
    raw: Mapping[str, object],
    sku_text: str | None,
    now: datetime,
    rng: random.Random,
) -> _LegacyStock | AccessRefused | RateLimited | CallFailure:
    """Magento's product lists and configurable children omit `stock_item`, so fetch
    `/V1/stockItems/{sku}` when absent to read `manage_stock` and `is_in_stock`."""
    ext = json_utils.object_or_empty(raw.get("extension_attributes"))
    embedded = ext.get("stock_item")
    if json_utils.is_object(embedded):
        return _parse_stock_item(embedded)
    if sku_text:
        fetched = await _get_json(
            http,
            app,
            shop_domain,
            credentials,
            f"stockItems/{quote(sku_text, safe='')}",
            (),
            now,
            rng,
        )
        if isinstance(fetched, _STOP):
            return fetched
        if not isinstance(fetched, _NotFound) and json_utils.is_object(fetched.value):
            return _parse_stock_item(fetched.value)
    return _LegacyStock(manage_stock=True, is_in_stock=True, qty=0)


async def _stock_of(
    http: httpx2.AsyncClient,
    app: ShopApp,
    shop_domain: ShopDomain,
    credentials: MagentoCredentials,
    raw: Mapping[str, object],
    sku_text: str | None,
    stock_number: _MagentoStock | None,
    now: datetime,
    rng: random.Random,
) -> int | None | AccessRefused | RateLimited | CallFailure:
    legacy = await _read_stock_item(
        http, app, shop_domain, credentials, raw, sku_text, now, rng
    )
    if isinstance(legacy, _STOP):
        return legacy
    if not legacy.manage_stock:
        return None
    if not legacy.is_in_stock:
        return 0
    if stock_number is not None and sku_text:
        path = (
            f"inventory/get-product-salable-quantity/"
            f"{quote(sku_text, safe='')}/{int(stock_number)}"
        )
        salable = await _get_json(
            http, app, shop_domain, credentials, path, (), now, rng
        )
        if isinstance(salable, _STOP):
            return salable
        if (
            not isinstance(salable, _NotFound)
            and isinstance(salable.value, (int, float))
            and not isinstance(salable.value, bool)
        ):
            return max(0, int(salable.value))
    return legacy.qty


@dataclass(frozen=True)
class _AttributeInfo:
    code: str
    labels: Mapping[str, str]


async def _read_attribute(
    http: httpx2.AsyncClient,
    app: ShopApp,
    shop_domain: ShopDomain,
    credentials: MagentoCredentials,
    attribute: _MagentoAttribute,
    cache: dict[_MagentoAttribute, _AttributeInfo],
    now: datetime,
    rng: random.Random,
) -> _AttributeInfo | AccessRefused | RateLimited | CallFailure:
    cached = cache.get(attribute)
    if cached is not None:
        return cached
    raw = await _get_json(
        http,
        app,
        shop_domain,
        credentials,
        f"products/attributes/{quote(str(attribute), safe='')}",
        (),
        now,
        rng,
    )
    if isinstance(raw, _STOP):
        return raw
    if isinstance(raw, _NotFound) or not json_utils.is_object(raw.value):
        return UndecodableBody(f"attribute {attribute!r} missing")
    code = raw.value.get("attribute_code")
    if not isinstance(code, str) or not code:
        return UndecodableBody(f"attribute {attribute!r} has no code")
    labels: dict[str, str] = {}
    for option in json_utils.list_or_empty(raw.value.get("options")):
        if not json_utils.is_object(option):
            continue
        value, label = option.get("value"), option.get("label")
        if isinstance(value, str) and isinstance(label, str) and value:
            labels[value] = label
    info = _AttributeInfo(code=code, labels=labels)
    cache[attribute] = info
    return info


@dataclass(frozen=True)
class _ConfigurableOption:
    position: int
    attribute: _MagentoAttribute
    label: str


def _configurable_options(raw: Mapping[str, object]) -> list[_ConfigurableOption]:
    ext = json_utils.object_or_empty(raw.get("extension_attributes"))
    options: list[_ConfigurableOption] = []
    for entry in json_utils.list_or_empty(ext.get("configurable_product_options")):
        if not json_utils.is_object(entry):
            continue
        attr_id = entry.get("attribute_id")
        label = reading.text(entry.get("label"))
        position = entry.get("position")
        if (
            isinstance(attr_id, (str, int))
            and not isinstance(attr_id, bool)
            and label is not None
        ):
            pos = (
                position
                if isinstance(position, int) and not isinstance(position, bool)
                else len(options)
            )
            options.append(
                _ConfigurableOption(pos, _MagentoAttribute(str(attr_id)), label)
            )
    options.sort(key=lambda item: (item.position, str(item.attribute)))
    return options


@dataclass(frozen=True)
class _Counted:
    """A simple product as a variant, with the count that is its own."""

    variant: ShopVariant
    pool: ShopPool


async def _build_simple_variant(
    http: httpx2.AsyncClient,
    app: ShopApp,
    shop_domain: ShopDomain,
    credentials: MagentoCredentials,
    raw: Mapping[str, object],
    config: _StoreConfig,
    stock_number: _MagentoStock | None,
    configurable: int | None,  # the id of the one it is an option of
    option_values: tuple[str, ...],
    fallback_weight_g: int | None,
    fallback_origin: CountryCode | None,
    now: datetime,
    rng: random.Random,
) -> _Counted | AccessRefused | RateLimited | CallFailure:
    entity_id = _entity_id(raw)
    if entity_id is None:
        return UndecodableBody("variant without positive integer id")
    price = reading.price_of(raw.get("price"), config.currency)
    if isinstance(price, UndecodableBody):
        return price
    attrs = _custom_attrs(raw)
    sku_raw = raw.get("sku")
    sku_text = sku_raw if isinstance(sku_raw, str) else None
    stock = await _stock_of(
        http, app, shop_domain, credentials, raw, sku_text, stock_number, now, rng
    )
    if isinstance(stock, _STOP):
        return stock
    weight_g = reading.weight_grams(raw.get("weight"), config.weight_unit_grams)
    origin = _origin_of(attrs)
    platform_item_id = ShopItemId(str(entity_id))
    variant_key = str(entity_id)
    if configurable is not None:
        variant_key = f"{configurable}-{entity_id}"
    variant = ShopVariant(
        platform_variant_id=ShopVariantId(variant_key),
        platform_item_id=platform_item_id,
        details=VariantDetails(
            option_values=option_values,
            merchant_sku=reading.sku(sku_raw),
            price=price,
            weight_g=fallback_weight_g if weight_g is None else weight_g,
            origin_country=fallback_origin if origin is None else origin,
            merchant_hs_code=None,
        ),
    )
    return _Counted(variant, ShopPool(platform_item_id, stock))


async def _build_product(
    http: httpx2.AsyncClient,
    app: ShopApp,
    shop_domain: ShopDomain,
    credentials: MagentoCredentials,
    raw: Mapping[str, object],
    config: _StoreConfig,
    stock_number: _MagentoStock | None,
    attr_cache: dict[_MagentoAttribute, _AttributeInfo],
    now: datetime,
    rng: random.Random,
) -> ShopProduct | AccessRefused | RateLimited | CallFailure:
    entity_id = _entity_id(raw)
    if entity_id is None:
        return UndecodableBody("product without positive integer id")
    title = reading.text(raw.get("name"))
    if title is None:
        return UndecodableBody(f"product {entity_id} without name")
    attrs = _custom_attrs(raw)
    description_raw = attrs.get("description")
    description = description_raw if isinstance(description_raw, str) else ""
    status = raw.get("status")
    visibility = raw.get("visibility")
    active = status == _STATUS_ENABLED and visibility != _NOT_VISIBLE_INDIVIDUALLY
    images = _images_of(raw, config.media_base)
    parent_weight_g = reading.weight_grams(raw.get("weight"), config.weight_unit_grams)
    parent_origin = _origin_of(attrs)
    type_id = raw.get("type_id")
    if type_id == "simple":
        counted = await _build_simple_variant(
            http,
            app,
            shop_domain,
            credentials,
            raw,
            config,
            stock_number,
            None,
            (),
            None,
            None,
            now,
            rng,
        )
        if not isinstance(counted, _Counted):
            return counted
        return ShopProduct(
            platform_product_id=ShopProductId(str(entity_id)),
            active=active,
            language=config.language,
            title=title,
            description_html=description,
            product_type=None,
            option_names=(),
            image_urls=images,
            variants=(counted.variant,),
            pools=(counted.pool,),
        )
    if type_id != "configurable":
        return UndecodableBody(f"unsupported product type_id {type_id!r}")
    parent_sku = raw.get("sku")
    if not isinstance(parent_sku, str) or not parent_sku:
        return UndecodableBody(f"configurable product {entity_id} without sku")
    options = _configurable_options(raw)
    option_names = tuple(opt.label for opt in options)
    attr_infos: list[_AttributeInfo] = []
    for opt in options:
        info = await _read_attribute(
            http,
            app,
            shop_domain,
            credentials,
            opt.attribute,
            attr_cache,
            now,
            rng,
        )
        if not isinstance(info, _AttributeInfo):
            return info
        attr_infos.append(info)
    children_raw = await _get_json(
        http,
        app,
        shop_domain,
        credentials,
        f"configurable-products/{quote(parent_sku, safe='')}/children",
        (),
        now,
        rng,
    )
    if isinstance(children_raw, _STOP):
        return children_raw
    if isinstance(children_raw, _NotFound) or not json_utils.is_list(
        children_raw.value
    ):
        return UndecodableBody(f"children of {parent_sku!r} not a list")
    variants: list[ShopVariant] = []
    pools: list[ShopPool] = []
    for child in children_raw.value:
        if not json_utils.is_object(child):
            return UndecodableBody("configurable child is not an object")
        if child.get("status") != _STATUS_ENABLED:
            continue
        child_attrs = _custom_attrs(child)
        values: list[str] = []
        for info in attr_infos:
            raw_val = child_attrs.get(info.code)
            val_key = str(raw_val) if raw_val is not None else ""
            values.append(info.labels.get(val_key, val_key))
        counted = await _build_simple_variant(
            http,
            app,
            shop_domain,
            credentials,
            child,
            config,
            stock_number,
            entity_id,
            tuple(values),
            parent_weight_g,
            parent_origin,
            now,
            rng,
        )
        if not isinstance(counted, _Counted):
            return counted
        variants.append(counted.variant)
        pools.append(counted.pool)
    wrong = ill_matched(variants, pools)
    if wrong is not None:
        return wrong
    return ShopProduct(
        platform_product_id=ShopProductId(str(entity_id)),
        active=active,
        language=config.language,
        title=title,
        description_html=description,
        product_type=None,
        option_names=option_names,
        image_urls=images,
        variants=tuple(variants),
        pools=tuple(pools),
    )


def _is_standalone_catalog_product(raw: Mapping[str, object]) -> bool:
    """Sync configurable parents and individually visible simple products; skip
    non-physical types and simple children hidden inside a configurable."""
    type_id = raw.get("type_id")
    if type_id == "configurable":
        return True
    if type_id == "simple":
        return raw.get("visibility") != _NOT_VISIBLE_INDIVIDUALLY
    return False


# --- port entry points ---------------------------------------------------------------


async def read_shop(
    http: httpx2.AsyncClient,
    app: ShopApp,
    shop_domain: ShopDomain,
    access_token: str,
    now: datetime,
    rng: random.Random,
) -> ProfileResult:
    creds = decode_credentials(access_token)
    if creds is None:
        return AccessRefused("malformed credentials")
    config = await _read_store_config(http, app, shop_domain, creds, now, rng)
    match config:
        case _StoreConfig():
            return ShopProfile(
                name=str(shop_domain),
                country=CountryCode("SG"),
                prices_include_tax=True,
                media_origin=config.media_origin,
            )
        case AccessRefused():
            return config
        case RateLimited():
            return Unavailable("rate_limited")
        case Unavailable() | OutcomeUnknown() | UndecodableBody():
            return config


async def read_product(
    http: httpx2.AsyncClient,
    app: ShopApp,
    shop_domain: ShopDomain,
    access_token: str,
    platform_product_id: ShopProductId,
    now: datetime,
    rng: random.Random,
) -> ProductResult:
    creds = decode_credentials(access_token)
    if creds is None:
        return AccessRefused("malformed credentials")
    config = await _read_store_config(http, app, shop_domain, creds, now, rng)
    if not isinstance(config, _StoreConfig):
        return config
    params = (
        QueryParam("searchCriteria[filter_groups][0][filters][0][field]", "entity_id"),
        QueryParam(
            "searchCriteria[filter_groups][0][filters][0][value]",
            str(platform_product_id),
        ),
        QueryParam(
            "searchCriteria[filter_groups][0][filters][0][condition_type]", "eq"
        ),
        QueryParam("searchCriteria[pageSize]", "1"),
    )
    raw = await _get_json(http, app, shop_domain, creds, "products", params, now, rng)
    if isinstance(raw, _STOP):
        return raw
    if isinstance(raw, _NotFound):
        return ProductGone()
    if not json_utils.is_object(raw.value):
        return UndecodableBody("products response is not an object")
    items = json_utils.list_or_empty(raw.value.get("items"))
    if not items:
        return ProductGone()
    item = items[0]
    if not json_utils.is_object(item):
        return UndecodableBody("product item is not an object")
    if not _is_standalone_catalog_product(item):
        return ProductGone()
    stock_number = await _resolve_stock(
        http, app, shop_domain, creds, config.website, now, rng
    )
    if isinstance(stock_number, _STOP):
        return stock_number
    return await _build_product(
        http, app, shop_domain, creds, item, config, stock_number, {}, now, rng
    )


async def read_page(
    http: httpx2.AsyncClient,
    app: ShopApp,
    shop_domain: ShopDomain,
    access_token: str,
    page: str | None,
    now: datetime,
    rng: random.Random,
) -> PageResult:
    creds = decode_credentials(access_token)
    if creds is None:
        return AccessRefused("malformed credentials")
    page_num = 1
    if page is not None:
        if not page.isdigit() or int(page) < 1:
            return UndecodableBody(f"page {page!r}")
        page_num = int(page)
    config = await _read_store_config(http, app, shop_domain, creds, now, rng)
    if not isinstance(config, _StoreConfig):
        return config
    params = (
        QueryParam("searchCriteria[currentPage]", str(page_num)),
        QueryParam("searchCriteria[pageSize]", str(PAGE_SIZE)),
        QueryParam("searchCriteria[sortOrders][0][field]", "entity_id"),
        QueryParam("searchCriteria[sortOrders][0][direction]", "ASC"),
    )
    raw = await _get_json(http, app, shop_domain, creds, "products", params, now, rng)
    if isinstance(raw, _STOP):
        return raw
    if isinstance(raw, _NotFound) or not json_utils.is_object(raw.value):
        return UndecodableBody("products page is not an object")
    total = raw.value.get("total_count")
    if not isinstance(total, int) or isinstance(total, bool) or total < 0:
        return UndecodableBody(f"total_count {total!r}")
    items = raw.value.get("items")
    if not json_utils.is_list(items):
        return UndecodableBody("items is not a list")
    stock_number = await _resolve_stock(
        http, app, shop_domain, creds, config.website, now, rng
    )
    if isinstance(stock_number, _STOP):
        return stock_number
    attr_cache: dict[_MagentoAttribute, _AttributeInfo] = {}
    listed: list[ListedProduct] = []
    for item in items:
        if not json_utils.is_object(item):
            return UndecodableBody("product item is not an object")
        if not _is_standalone_catalog_product(item):
            continue
        entity_id = _entity_id(item)
        if entity_id is None:
            return UndecodableBody("product without positive integer id")
        built = await _build_product(
            http,
            app,
            shop_domain,
            creds,
            item,
            config,
            stock_number,
            attr_cache,
            now,
            rng,
        )
        if isinstance(built, (AccessRefused, RateLimited)):
            return built
        product = built if isinstance(built, ShopProduct) else None
        listed.append(ListedProduct(ShopProductId(str(entity_id)), product))
    next_page = str(page_num + 1) if page_num * PAGE_SIZE < total else None
    return CatalogPage(
        products=tuple(listed),
        next_page=next_page,
        prices_include_tax=True,
        media_origin=config.media_origin,
    )


async def create_copy(
    http: httpx2.AsyncClient,
    app: ShopApp,
    shop_domain: ShopDomain,
    write_key: str,
    request: CopyRequest,
) -> CreateCopyResult:
    """Our extension's endpoint (`extensions/magento/`), with its own write key."""
    return await extension_copies.create_copy(
        http,
        app.timeout,
        f"https://{shop_domain}/bordertabby/v1",
        write_key,
        request,
    )


async def cancel_copy(
    http: httpx2.AsyncClient,
    app: ShopApp,
    shop_domain: ShopDomain,
    write_key: str,
    shop_order_id: ShopOrderId,
    *,
    put_back: bool,
) -> CancelCopyResult:
    return await extension_copies.cancel_copy(
        http,
        app.timeout,
        f"https://{shop_domain}/bordertabby/v1",
        write_key,
        shop_order_id,
        put_back=put_back,
    )

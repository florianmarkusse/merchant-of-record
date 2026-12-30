"""WooCommerce's REST API v3, read-only (docs/design-storefront.md §12). Its docs and
the source of 11.4.2 were read on 29-Dec-2026, and answers of a real one on 30-Dec-2026.

How a call ends, beside `mor.vendor_calls`:
- 401 or 403 with a code of WooCommerce's own: `AccessRefused`. Without one it is a
  firewall's or a proxy's, which says nothing of our key: `UndecodableBody`;
- 404 with `woocommerce_rest_product_invalid_id`: `ProductGone`;
- 429: `RateLimited`;
- anything else: `UndecodableBody`.

Products and variations are posts of one WordPress, so no two of them share an id: the
one that keeps a count names its pool."""

import base64
import html
import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from fractions import Fraction
from urllib.parse import quote

import httpx2
import msgspec
from conventions_core import json_utils

from mor.catalog.records import VariantDetails
from mor.ids import (
    HsCode,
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


# Each variable one costs a call of its own, and all of a page are made in one step.
PRODUCTS_PER_PAGE = 20
VARIATIONS_PER_PAGE = 100  # the most it gives
# "Any" variations multiply: three attributes of ten options each are this many.
MOST_VARIANTS = 1000
_OUR_REFUSAL = "woocommerce_rest_"
_GONE = "woocommerce_rest_product_invalid_id"
# WooCommerce works out only the fields that are asked for.
_VARIATION_FIELDS = (
    "id,status,virtual,sku,price,weight,manage_stock,stock_quantity,stock_status,"
    "attributes,menu_order,customs_country_of_origin,customs_commodity_code"
)
_PRODUCT_FIELDS = (
    f"type,name,description,catalog_visibility,post_password,images,{_VARIATION_FIELDS}"
)


class WooCommerceCredentials(
    msgspec.Struct, frozen=True, forbid_unknown_fields=True, kw_only=True
):
    """A shop's Read key, sealed in `shop_connection`."""

    consumer_key: str
    consumer_secret: str


def encode_credentials(credentials: WooCommerceCredentials) -> str:
    return msgspec.json.encode(credentials).decode()


def decode_credentials(raw: str) -> WooCommerceCredentials | None:
    try:
        credentials = msgspec.json.decode(raw, type=WooCommerceCredentials)
    except msgspec.DecodeError:
        return None
    if (
        credentials.consumer_key == ""
        or ":" in credentials.consumer_key  # which ends a name in HTTP Basic
        or credentials.consumer_secret == ""
    ):
        return None
    return credentials


def product_address(shop_domain: ShopDomain, platform_product_id: ShopProductId) -> str:
    product = quote(str(platform_product_id), safe="")
    return f"https://{shop_domain}/wp-admin/post.php?post={product}&action=edit"


# --- a call --------------------------------------------------------------------------


@dataclass(frozen=True)
class _Shop:
    app: ShopApp
    domain: ShopDomain
    credentials: WooCommerceCredentials = field(repr=False)


@dataclass(frozen=True)
class _Body:
    value: object
    pages: int | None  # of a list


def _basic(credentials: WooCommerceCredentials) -> str:
    named = f"{credentials.consumer_key}:{credentials.consumer_secret}"
    return f"Basic {base64.b64encode(named.encode()).decode()}"


def _code_of(body: bytes) -> str:
    """WooCommerce's name for what went wrong; empty where another server answered."""
    try:
        code = json_utils.object_or_empty(json_utils.loads(body)).get("code")
    except ValueError:
        return ""
    return code if isinstance(code, str) else ""


async def _get(
    http: httpx2.AsyncClient, shop: _Shop, path: str, params: Mapping[str, str]
) -> _Body | AccessRefused | RateLimited | CallFailure | ProductGone:
    request = http.build_request(
        "GET",
        f"https://{shop.domain}/wp-json/wc/v3/{path}",
        params=dict(params),
        headers={
            "Authorization": _basic(shop.credentials),
            "Accept": "application/json",
        },
    )
    answer = await answer_to(http, shop.app.timeout, request)
    if not isinstance(answer, httpx2.Response):
        return answer
    if answer.status_code in (401, 403):
        code = _code_of(answer.content)
        if code.startswith(_OUR_REFUSAL):
            return AccessRefused(code)
    if answer.status_code == 404 and _code_of(answer.content) == _GONE:
        return ProductGone()
    if answer.status_code == 429:
        return RateLimited(reading.retry_after(answer.headers.get("Retry-After")))
    if answer.status_code != 200:
        return UndecodableBody(f"status {answer.status_code}")
    pages = answer.headers.get("X-WP-TotalPages", "")
    try:
        return _Body(
            json_utils.loads(answer.content),
            int(pages) if re.fullmatch("[0-9]{1,9}", pages) else None,
        )
    except ValueError as error:
        return UndecodableBody(f"not json: {error}")


type _Stop = AccessRefused | RateLimited | CallFailure


# --- the shop ------------------------------------------------------------------------


@dataclass(frozen=True, kw_only=True)
class _Config:
    profile: ShopProfile
    currency: Currency
    language: LanguageCode
    grams: Fraction  # in one of its unit of weight


def _grams_of(unit: object) -> Fraction | None:
    match unit:
        case "kg":
            return Fraction(1000)
        case "g":
            return Fraction(1)
        case "lbs":
            return Fraction(45359237, 100000)
        case "oz":
            return Fraction(45359237, 1600000)
        case _:
            return None


def _language_of(locale: object) -> LanguageCode | None:
    """`en_US`, `vi` or `de_DE_formal`; none for a language of three letters."""
    if not isinstance(locale, str):
        return None
    code = locale.partition("_")[0]
    return LanguageCode(code) if re.fullmatch("[a-z]{2}", code) else None


def _config_of(
    shop: _Shop, status: object, weight_unit: object
) -> _Config | UndecodableBody:
    found = json_utils.object_or_empty(status)
    settings = json_utils.object_or_empty(found.get("settings"))
    environment = json_utils.object_or_empty(found.get("environment"))
    country = reading.country(settings.get("store_base_country"))
    if country is None:
        return UndecodableBody(f"country {settings.get('store_base_country')!r}")
    language = _language_of(environment.get("language"))
    if language is None:
        return UndecodableBody(f"language {environment.get('language')!r}")
    unit = json_utils.object_or_empty(weight_unit).get("value")
    grams = _grams_of(unit)
    if grams is None:
        return UndecodableBody(f"weight unit {unit!r}")
    included = settings.get("prices_include_tax")
    if not isinstance(included, bool):
        return UndecodableBody(f"prices_include_tax {included!r}")
    try:
        currency = Currency(reading.text(settings.get("currency")) or "")
    except ValueError:
        return UndecodableBody(f"unsupported currency {settings.get('currency')!r}")
    return _Config(
        profile=ShopProfile(
            name=str(shop.domain),
            country=country,
            prices_include_tax=included,
            media_origin=parse_media_origin(f"https://{shop.domain}"),
        ),
        currency=currency,
        language=language,
        grams=grams,
    )


async def _config(http: httpx2.AsyncClient, shop: _Shop) -> _Config | _Stop:
    status = await _get(
        http,
        shop,
        "system_status",
        # Without this it calls other sites, to say whether it can.
        {"_fields": "environment.language,settings"},
    )
    if isinstance(status, ProductGone):
        return UndecodableBody("no system status")
    if not isinstance(status, _Body):
        return status
    unit = await _get(http, shop, "settings/products/woocommerce_weight_unit", {})
    if isinstance(unit, ProductGone):
        return UndecodableBody("no weight unit")
    if not isinstance(unit, _Body):
        return unit
    return _config_of(shop, status.value, unit.value)


# --- a product -----------------------------------------------------------------------


@dataclass(frozen=True)
class _Axis:
    """An attribute that tells a product's variations apart."""

    key: str
    name: str
    options: tuple[str, ...]  # each once


@dataclass(frozen=True)
class _Choice:
    key: str  # its axis'
    option: str


def _identifier(value: object) -> str | None:
    if reading.is_count(value) and value > 0:
        return str(value)
    return None


def _words(value: object) -> str | None:
    """A name as people read it: WordPress keeps the `&` of a term as `&amp;`."""
    return reading.text(html.unescape(value)) if isinstance(value, str) else None


def _attribute_key(raw: Mapping[str, object], name: str) -> str:
    """The same from a product and its variation. An attribute of the product's own has
    no number, and its `slug` reads otherwise in each of the two."""
    number = _identifier(raw.get("id"))
    return f"name {name}" if number is None else f"number {number}"


def _axes_of(raw: Mapping[str, object]) -> list[_Axis] | UndecodableBody:
    axes: list[_Axis] = []
    for item in json_utils.list_or_empty(raw.get("attributes")):
        attribute = json_utils.object_or_empty(item)
        if attribute.get("variation") is not True:
            continue
        name = _words(attribute.get("name"))
        if name is None:
            return UndecodableBody("an attribute without a name")
        options: list[str] = []
        for each in json_utils.list_or_empty(attribute.get("options")):
            option = _words(each)
            if option is not None and option not in options:
                options.append(option)
        axes.append(_Axis(_attribute_key(attribute, name), name, tuple(options)))
    return axes


def _choices_of(raw: Mapping[str, object]) -> list[_Choice] | UndecodableBody:
    """What a variation says of its attributes: nothing of one that may be any."""
    choices: list[_Choice] = []
    for item in json_utils.list_or_empty(raw.get("attributes")):
        attribute = json_utils.object_or_empty(item)
        name, option = _words(attribute.get("name")), _words(attribute.get("option"))
        if name is None or option is None:
            return UndecodableBody("a variation's attribute")
        choices.append(_Choice(_attribute_key(attribute, name), option))
    return choices


@dataclass(frozen=True)
class _Meant:
    """One of the choices that a variation stands for."""

    values: tuple[str, ...]  # one per axis
    any_of: tuple[str, ...]  # `Size=M` for each axis that it leaves open


def _open_to(axis: _Axis, choices: Sequence[_Choice]) -> tuple[str, ...]:
    """The options of it that a variation stands for. None where it names one that the
    product has no more: the shop does not offer that either."""
    for choice in choices:
        if choice.key == axis.key:
            return (choice.option,) if choice.option in axis.options else ()
    return axis.options


def _meant_by(
    axes: Sequence[_Axis], choices: Sequence[_Choice], most: int
) -> tuple[_Meant, ...] | None:
    """Every choice that a variation stands for, in the product's order; None where they
    are more than `most`."""
    named: set[str] = set()
    for choice in choices:
        named.add(choice.key)
    count = 1
    for axis in axes:
        count *= len(_open_to(axis, choices))
    if count > most:
        return None
    meant: list[_Meant] = [_Meant((), ())]
    for axis in axes:
        longer: list[_Meant] = []
        for each in meant:
            for option in _open_to(axis, choices):
                any_of = each.any_of
                if axis.key not in named:
                    marked = f"{quote(axis.name, safe='')}={quote(option, safe='')}"
                    any_of = (*any_of, marked)
                longer.append(_Meant((*each.values, option), any_of))
        meant = longer
    return tuple(meant)


def _count_of(raw: Mapping[str, object]) -> int | None | UndecodableBody:
    """What there is of a product or variation that keeps its own count, or none. Its
    status goes before the count: a shop may stop selling with some left, and what it
    sells beyond its stock is a pre-order, which we do not ship abroad."""
    if raw.get("stock_status") != "instock":
        return 0
    if raw.get("manage_stock") is False:
        return None
    quantity = raw.get("stock_quantity")
    if quantity is None:
        return 0
    if isinstance(quantity, float):  # with a plugin that sells by the metre, say
        quantity = math.floor(quantity)
    if not reading.is_count(quantity):
        return UndecodableBody(f"stock {quantity!r}")
    return quantity


def _hs_code(value: object) -> HsCode | None:
    """It has 6 to 14 digits there, and at most 10 with us: fewer name a wider group of
    the same goods."""
    return reading.hs_code(value[:10]) if isinstance(value, str) else None


def _details_of(
    raw: Mapping[str, object], config: _Config
) -> VariantDetails | None | UndecodableBody:
    """None for what the shop does not sell itself, without a price, or what is no
    goods. A variation answers with its product's weight, SKU and customs data where it
    has none of its own."""
    if raw.get("price") == "" or raw.get("virtual") is not False:
        return None
    price = reading.price_of(raw.get("price"), config.currency)
    if isinstance(price, UndecodableBody):
        return price
    return VariantDetails(
        option_values=(),
        merchant_sku=reading.sku(raw.get("sku")),
        price=price,
        weight_g=reading.weight_grams(raw.get("weight") or None, config.grams),
        origin_country=reading.country(raw.get("customs_country_of_origin")),
        merchant_hs_code=_hs_code(raw.get("customs_commodity_code")),
    )


@dataclass(frozen=True)
class _Sold:
    option_names: tuple[str, ...]
    variants: tuple[ShopVariant, ...]
    pools: tuple[ShopPool, ...]


def _sold_simply(
    key: str, raw: Mapping[str, object], config: _Config
) -> _Sold | UndecodableBody:
    details = _details_of(raw, config)
    if isinstance(details, UndecodableBody):
        return details
    if details is None:
        return _Sold((), (), ())
    count = _count_of(raw)
    if isinstance(count, UndecodableBody):
        return count
    item = ShopItemId(key)
    return _Sold(
        (),
        (ShopVariant(ShopVariantId(key), item, details),),
        (ShopPool(item, count),),
    )


type _Place = tuple[int, int]


def _place_of(variation: Mapping[str, object]) -> _Place:
    """The order the merchant put them in, as the shop's own page has it."""
    order, number = variation.get("menu_order"), variation.get("id")
    return (
        order if reading.is_count(order) else 0,
        number if reading.is_count(number) else 0,
    )


def _sold_in_variations(
    key: str,
    raw: Mapping[str, object],
    variations: Sequence[Mapping[str, object]],
    config: _Config,
) -> _Sold | UndecodableBody:
    axes = _axes_of(raw)
    if isinstance(axes, UndecodableBody):
        return axes
    variants: list[ShopVariant] = []
    pools: list[ShopPool] = []
    shares = False
    for variation in sorted(variations, key=_place_of):
        variation_key = _identifier(variation.get("id"))
        if variation_key is None:
            return UndecodableBody("a variation without an id")
        if variation.get("status") != "publish":
            continue
        details = _details_of(variation, config)
        if isinstance(details, UndecodableBody):
            return details
        choices = _choices_of(variation)
        if isinstance(choices, UndecodableBody):
            return choices
        if details is None:
            continue
        meant = _meant_by(axes, choices, MOST_VARIANTS - len(variants))
        if meant is None:
            return UndecodableBody(f"over {MOST_VARIANTS} choices")
        if not meant:
            continue
        item = ShopItemId(variation_key)
        if variation.get("manage_stock") == "parent":
            if raw.get("manage_stock") is not True:
                return UndecodableBody("a shared stock its product does not count")
            item = ShopItemId(key)
            shares = True
        else:
            count = _count_of(variation)
            if isinstance(count, UndecodableBody):
                return count
            pools.append(ShopPool(item, count))
        for each in meant:
            named = "&".join((variation_key, *each.any_of))
            variants.append(
                ShopVariant(
                    ShopVariantId(named),
                    item,
                    replace(details, option_values=each.values),
                )
            )
    if shares:
        count = _count_of(raw)
        if isinstance(count, UndecodableBody):
            return count
        pools.append(ShopPool(ShopItemId(key), count))
    names: list[str] = []
    for axis in axes:
        names.append(axis.name)
    return _Sold(tuple(names), tuple(variants), tuple(pools))


def _pictures_of(shop: _Shop, raw: Mapping[str, object]) -> tuple[str, ...]:
    """On the shop's own host alone, which is all that our pages' policy lets in."""
    urls: list[str] = []
    for item in json_utils.list_or_empty(raw.get("images")):
        url = reading.picture(json_utils.object_or_empty(item).get("src"))
        if (
            url is not None
            and url.startswith(f"https://{shop.domain}/")
            and url not in urls
        ):
            urls.append(url)
    return tuple(urls)


def _is_active(raw: Mapping[str, object]) -> bool:
    """Whether anyone who comes to the shop finds it."""
    return (
        raw.get("status") == "publish"
        and raw.get("catalog_visibility") != "hidden"
        and raw.get("post_password") == ""
        and raw.get("virtual") is False
    )


def _is_offered(raw: Mapping[str, object]) -> bool:
    """Not a set of other products, nor one that another site sells."""
    return raw.get("type") in ("simple", "variable")


async def _variations_of(
    http: httpx2.AsyncClient, shop: _Shop, key: str
) -> list[Mapping[str, object]] | _Stop | ProductGone:
    found: list[Mapping[str, object]] = []
    number = 1
    while True:
        body = await _get(
            http,
            shop,
            f"products/{key}/variations",
            {
                "orderby": "id",
                "order": "asc",
                "per_page": str(VARIATIONS_PER_PAGE),
                "page": str(number),
                "_fields": _VARIATION_FIELDS,
            },
        )
        if not isinstance(body, _Body):
            return body
        if not json_utils.is_list(body.value) or body.pages is None:
            return UndecodableBody("variations")
        for item in body.value:
            found.append(json_utils.object_or_empty(item))
        if len(found) > MOST_VARIANTS:
            return UndecodableBody(f"over {MOST_VARIANTS} variations")
        if number >= body.pages:
            return found
        number += 1


async def _product(
    http: httpx2.AsyncClient, shop: _Shop, raw: Mapping[str, object], config: _Config
) -> ShopProduct | _Stop | ProductGone:
    key = _identifier(raw.get("id"))
    title = _words(raw.get("name"))
    description = raw.get("description")
    if key is None or title is None or not isinstance(description, str):
        return UndecodableBody("a product's id, name or description")
    if raw.get("type") == "variable":
        variations = await _variations_of(http, shop, key)
        if not isinstance(variations, list):
            return variations
        sold = _sold_in_variations(key, raw, variations, config)
    else:
        sold = _sold_simply(key, raw, config)
    if isinstance(sold, UndecodableBody):
        return sold
    wrong = ill_matched(sold.variants, sold.pools)
    if wrong is not None:
        return wrong
    return ShopProduct(
        platform_product_id=ShopProductId(key),
        active=_is_active(raw),
        language=config.language,
        title=title,
        description_html=description,
        product_type=None,
        option_names=sold.option_names,
        image_urls=_pictures_of(shop, raw),
        variants=sold.variants,
        pools=sold.pools,
    )


# --- port entry points ---------------------------------------------------------------


async def read_shop(
    http: httpx2.AsyncClient, app: ShopApp, shop_domain: ShopDomain, access_token: str
) -> ProfileResult:
    credentials = decode_credentials(access_token)
    if credentials is None:
        return AccessRefused("malformed credentials")
    config = await _config(http, _Shop(app, shop_domain, credentials))
    match config:
        case _Config():
            return config.profile
        case RateLimited():
            return Unavailable("rate_limited")
        case AccessRefused() | Unavailable() | OutcomeUnknown() | UndecodableBody():
            return config


async def read_product(
    http: httpx2.AsyncClient,
    app: ShopApp,
    shop_domain: ShopDomain,
    access_token: str,
    platform_product_id: ShopProductId,
) -> ProductResult:
    credentials = decode_credentials(access_token)
    if credentials is None:
        return AccessRefused("malformed credentials")
    if not re.fullmatch("[1-9][0-9]*", platform_product_id):
        return UndecodableBody("product id")
    shop = _Shop(app, shop_domain, credentials)
    config = await _config(http, shop)
    if not isinstance(config, _Config):
        return config
    body = await _get(
        http, shop, f"products/{platform_product_id}", {"_fields": _PRODUCT_FIELDS}
    )
    if not isinstance(body, _Body):
        return body
    raw = json_utils.object_or_empty(body.value)
    if _identifier(raw.get("id")) != platform_product_id:
        return UndecodableBody("another product")
    if not _is_offered(raw):
        return ProductGone()
    return await _product(http, shop, raw, config)


async def read_page(
    http: httpx2.AsyncClient,
    app: ShopApp,
    shop_domain: ShopDomain,
    access_token: str,
    page: str | None,
) -> PageResult:
    credentials = decode_credentials(access_token)
    if credentials is None:
        return AccessRefused("malformed credentials")
    number = "1" if page is None else page
    if not re.fullmatch("[1-9][0-9]{0,8}", number):
        return UndecodableBody("page number")
    shop = _Shop(app, shop_domain, credentials)
    config = await _config(http, shop)
    if not isinstance(config, _Config):
        return config
    body = await _get(
        http,
        shop,
        "products",
        {
            "orderby": "id",
            "order": "asc",
            "per_page": str(PRODUCTS_PER_PAGE),
            "page": number,
            "_fields": _PRODUCT_FIELDS,
        },
    )
    if isinstance(body, ProductGone):
        return UndecodableBody("no products")
    if not isinstance(body, _Body):
        return body
    if not json_utils.is_list(body.value) or body.pages is None:
        return UndecodableBody("a page of products")
    products: list[ListedProduct] = []
    for item in body.value:
        raw = json_utils.object_or_empty(item)
        key = _identifier(raw.get("id"))
        if key is None:
            return UndecodableBody("a product without an id")
        if not _is_offered(raw):
            continue
        product = await _product(http, shop, raw, config)
        match product:
            case ShopProduct():
                products.append(ListedProduct(ShopProductId(key), product))
            case ProductGone() | UndecodableBody():
                products.append(ListedProduct(ShopProductId(key), None))
            case AccessRefused() | RateLimited() | Unavailable() | OutcomeUnknown():
                return product
    return CatalogPage(
        products=tuple(products),
        next_page=str(int(number) + 1) if int(number) < body.pages else None,
        prices_include_tax=config.profile.prices_include_tax,
        media_origin=config.profile.media_origin,
    )


async def create_copy(
    http: httpx2.AsyncClient,
    app: ShopApp,
    shop_domain: ShopDomain,
    write_key: str,
    request: CopyRequest,
) -> CreateCopyResult:
    """Our plugin's endpoint (`extensions/woocommerce/`), with its own write key."""
    return await extension_copies.create_copy(
        http,
        app.timeout,
        f"https://{shop_domain}/wp-json/bordertabby/v1",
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
        f"https://{shop_domain}/wp-json/bordertabby/v1",
        write_key,
        shop_order_id,
        put_back=put_back,
    )

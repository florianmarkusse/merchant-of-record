"""The staff Products pages (docs/design-storefront.md §4): every product with what
its variants still need before they are sold, those without our code first, and one
product with what its code is decided from, the suggestions, and a form that sets it
for each of its SKUs. It also shows what the product costs abroad
(`mor.web.staff_prices`) and the boxes it may go in.

    GET  /staff/products                          the list, per merchant
    GET  /staff/products/{product_id}             one product
    POST /staff/products/{product_id}/classify    {"hs_code", "shown"}
    POST /staff/products/{product_id}/category    {"category", "seen"}
    POST /staff/products/{product_id}/ask         {"variant", "country"}
    POST /staff/products/compare                  {"connection"}

The list opens with what only the merchant can mend, the SKUs it gave twice, and when
each of its shops was last compared with what we hold (`mor.shops.comparing`).

The category follows from the code; a person may choose another, or go back to that.
`shown` is what the person decided on: the code is refused if that changed since.
Mounted outside prod only until staff sign-in exists, as the other staff pages; until
then the actor is this page, not a person.
"""

import random
from dataclasses import dataclass
from datetime import datetime
from typing import Annotated
from urllib.parse import urlencode

import msgspec
from conventions_core.dates import nato_minute
from html_builder import (
    Child,
    Html,
    a,
    button,
    div,
    form,
    h1,
    h2,
    h3,
    input_,
    label,
    li,
    option,
    p,
    section,
    select,
    strong,
    table,
    tbody,
    td,
    th,
    thead,
    tr,
    ul,
)
from msgspec import Meta
from postgresql_kit.connection import Connect, transaction
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response

from mor.audit import Actor, ActorKind
from mor.catalog.boxes import Box, boxes_in_force
from mor.catalog.categories import (
    CategoryChoice,
    choices_in_force,
    choose_category,
)
from mor.catalog.classifying import (
    ChangedSince,
    Classified,
    ProductClassification,
    classify_product,
    evidence_of,
    product_codes_in_force,
    shown_as,
)
from mor.catalog.defaults import Maker, catalog_defaults, makers_of
from mor.catalog.needs import (
    Carrier,
    Need,
    SellerFacts,
    category_of,
    category_of_code,
    customs_facts,
    needs_of,
    skus_given_twice,
)
from mor.catalog.records import Product, SuggestionSource, main_text
from mor.catalog.store import merchant_of_product, products_of
from mor.catalog.suggestions import Suggestion, suggestions_in_force
from mor.config import Environment
from mor.db.connect import Connection, connect
from mor.ids import (
    ActorId,
    CountryCode,
    GoodsCategory,
    HsCode,
    MakerId,
    MerchantSku,
    ProductId,
    ShopConnectionId,
    VariantId,
)
from mor.markets.records import Category, MarketSet
from mor.markets.store import market_in_force
from mor.merchants.classifications import (
    SkuClassification,
    classifications_in_force,
    parse_our_code,
)
from mor.merchants.records import DAILY_STOREFRONT_ASKS, Merchant, VendorAskSource
from mor.merchants.ship_from import ship_from_in_force
from mor.merchants.store import merchants, read_merchant
from mor.public_ids import merchant_public_id, parse_product_id, product_public_id
from mor.quote.build import InputsMissing
from mor.quote.estimates import DayLimit, LimitReached, ask_within_limit, estimate
from mor.quote.inputs import Asked
from mor.quote.refusals import Refusal
from mor.shops.comparing import (
    AlreadyRunning,
    ComparedShop,
    NotConnected,
    RunStarted,
    ask_for_run,
    compared_shops,
    connection_known,
)
from mor.shops.records import CatalogRunState, ConnectionState
from mor.web.api_returns import sold_into
from mor.web.forms import read_form, same_origin
from mor.web.staff_layout import money_text, staff_page
from mor.web.staff_prices import Abroad, abroad, render_abroad, request_for_one


PAGE = "/staff/products"
PERSON = Actor(ActorKind.STAFF, ActorId("staff-products-page"))


class ClassifyForm(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    hs_code: str
    shown: Annotated[str, Meta(pattern="^[0-9a-f]{64}$")]


class CategoryForm(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    seen: Annotated[str, Meta(pattern="^[0-9]{1,9}$")]  # the newest choice shown
    # Left out when empty (`read_form`): what the code gives.
    category: Annotated[str, Meta(max_length=100)] = ""


class AskForm(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    variant: VariantId
    country: Annotated[str, Meta(pattern="^[A-Z]{2}$")]


class CompareForm(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    connection: ShopConnectionId


@dataclass(frozen=True, kw_only=True)
class SellerCatalog:
    """A merchant's products and what we know of them."""

    seller: Merchant
    facts: SellerFacts
    products: list[Product]
    given_twice: dict[MerchantSku, tuple[Carrier, ...]]
    shops: list[ComparedShop]
    makers: dict[MakerId, Maker]
    codes: dict[ProductId, ProductClassification]
    sku_codes: dict[MerchantSku, SkuClassification]
    suggestions: dict[ProductId, list[Suggestion]]
    choices: dict[ProductId, CategoryChoice]


def _chosen(catalog: SellerCatalog, product: Product) -> GoodsCategory | None:
    choice = catalog.choices.get(product.id)
    return None if choice is None else choice.category


async def _catalog(
    conn: Connection, seller: Merchant, categories: tuple[Category, ...]
) -> SellerCatalog:
    products = await products_of(conn, seller.id)
    sku_codes = await classifications_in_force(conn, seller.id)
    codes: dict[MerchantSku, HsCode] = {}
    for sku, classification in sku_codes.items():
        codes[sku] = classification.hs_code
    ship_from = await ship_from_in_force(conn, seller.id)
    given_twice = skus_given_twice(products)
    return SellerCatalog(
        seller=seller,
        facts=SellerFacts(
            kyb_state=seller.kyb_state,
            ship_from=None if ship_from is None else ship_from.country,
            boxes=await boxes_in_force(conn, seller.id),
            defaults=await catalog_defaults(conn, seller.id),
            codes=codes,
            categories=categories,
            shared=given_twice.keys(),
        ),
        products=products,
        given_twice=given_twice,
        shops=await compared_shops(conn, seller.id),
        makers=await makers_of(conn, seller.id),
        codes=await product_codes_in_force(conn, seller.id),
        sku_codes=sku_codes,
        suggestions=await suggestions_in_force(conn, seller.id),
        choices=await choices_in_force(conn, seller.id),
    )


def _categories(market: MarketSet | None) -> tuple[Category, ...]:
    """None before market data is loaded."""
    return () if market is None else market.categories


def _need_text(need: Need) -> str:
    match need:
        case Need.MERCHANT_APPROVAL:
            return "the merchant approved"
        case Need.SHIP_FROM:
            return "a ship-from address"
        case Need.CATEGORY:
            return "a category, as its HS code gives none"
        case Need.OFFERED_CATEGORY:
            return "a category we offer"
        case Need.WEIGHT:
            return "a weight"
        case Need.BOX:
            return "a box that takes one"
        case Need.ORIGIN:
            return "a country of origin"
        case Need.SKU:
            return "a SKU"
        case Need.UNIQUE_SKU:
            return "a SKU no other variant has"
        case Need.CLASSIFICATION:
            return "our HS code"
        case Need.MAKER:
            return "the maker"
        case Need.ACTIVE:
            return "to be active in the shop"
        case Need.STOCK:
            return "stock"


def _stock_text(stock: int | None) -> str:
    return "not counted" if stock is None else str(stock)


def _needs_text(needs: tuple[Need, ...]) -> str:
    if not needs:
        return "Nothing: ready to sell"
    parts: list[str] = []
    for need in needs:
        parts.append(_need_text(need))
    return ", ".join(parts)


def _source_text(source: SuggestionSource) -> str:
    match source:
        case SuggestionSource.MERCHANT_CODE:
            return "the merchant's own code"


def _grid(headings: tuple[str, ...], rows: list[Child]) -> Html:
    heads: list[Child] = []
    for heading in headings:
        heads.append(th({}, heading))
    return div(
        {"class": "scroll"},
        table({"class": "grid"}, thead({}, tr({}, heads)), tbody({}, rows)),
    )


def _address(product_id: ProductId) -> str:
    return f"{PAGE}/{product_public_id(product_id)}"


# --- the list ------------------------------------------------------------------------


async def page(
    request: Request, database_url: str, open_connection: Connect
) -> Response:
    async with await connect(database_url, open_connection=open_connection) as conn:
        catalogs: list[SellerCatalog] = []
        categories = _categories(await market_in_force(conn))
        for seller in await merchants(conn):
            catalogs.append(await _catalog(conn, seller, categories))
    note = request.query_params.get("note")
    return HTMLResponse(render_list(catalogs, note).markup)


async def compare_shop(
    request: Request,
    database_url: str,
    open_connection: Connect,
    now: datetime,
    rng: random.Random,
) -> Response:
    if not same_origin(request):
        return Response("cross-site POST refused", status_code=403)
    sent = await read_form(request, CompareForm)
    if sent is None:
        return Response("bad form", status_code=400)
    async with (
        await connect(database_url, open_connection=open_connection) as conn,
        transaction(conn),
    ):
        if not await connection_known(conn, sent.connection):
            return Response("no such shop", status_code=404)
        asked = await ask_for_run(conn, sent.connection, PERSON, now, rng)
    match asked:
        case RunStarted():
            note = "comparing: look again in a moment"
        case AlreadyRunning():
            note = "a comparison is under way already"
        case NotConnected():
            note = "not compared: the merchant has to open our app in its shop first"
    return RedirectResponse(f"{PAGE}?{urlencode({'note': note})}", status_code=303)


def _suggested(suggestions: list[Suggestion]) -> str:
    parts: list[str] = []
    for suggestion in suggestions:
        parts.append(f"{suggestion.hs_code} ({_source_text(suggestion.source)})")
    return ", ".join(parts)


def _product_row(catalog: SellerCatalog, product: Product) -> Html:
    needs: set[Need] = set()
    ready = 0
    for variant in product.variants:
        lacking = needs_of(
            catalog.facts, product.details, variant.details, _chosen(catalog, product)
        )
        if not lacking:
            ready += 1
        needs.update(lacking)
    ordered: list[Need] = []
    for need in Need:
        if need in needs:
            ordered.append(need)
    code = catalog.codes.get(product.id)
    return tr(
        {},
        td({}, a({"href": _address(product.id)}, main_text(product.details).title)),
        td({}, product.details.product_type or ""),
        td({}, "" if code is None else code.hs_code),
        td({}, _suggested(catalog.suggestions.get(product.id, []))),
        td({"class": "num"}, f"{ready} of {len(product.variants)}"),
        td({}, _needs_text(tuple(ordered)) if product.variants else "a variant"),
    )


def _given_twice(given_twice: dict[MerchantSku, tuple[Carrier, ...]]) -> Child:
    if not given_twice:
        return None
    items: list[Child] = []
    for sku, carriers in given_twice.items():
        said: list[Child] = [strong({}, sku), ": "]
        for number, carrier in enumerate(carriers):
            if number > 0:
                said.append(", ")
            options = " / ".join(carrier.variant.details.option_values)
            said.append(
                a(
                    {"href": _address(carrier.product.id)},
                    main_text(carrier.product.details).title,
                )
            )
            said.append(f" ({options or 'the only one'})")
        items.append(li({}, said))
    return div(
        {},
        h3({}, "SKUs given twice"),
        p({}, "Not sold until the merchant gives each its own, in its shop."),
        ul({}, items),
    )


def _run_text(shop: ComparedShop) -> str:
    if shop.run_state is None or shop.started_at is None:
        return "Not compared yet"
    match shop.run_state:
        case CatalogRunState.RUNNING:
            return f"Running since {nato_minute(shop.started_at)}"
        case CatalogRunState.STOPPED | CatalogRunState.REPLACED:
            return f"Not finished, from {nato_minute(shop.started_at)}"
        case CatalogRunState.FINISHED:
            return (
                f"{nato_minute(shop.started_at)}: {shop.listed} products,"
                f" {shop.differing} not as we held them, {shop.missing} not listed"
            )


def _connection_text(state: ConnectionState) -> str:
    match state:
        case ConnectionState.CONNECTED:
            return "connected"
        case ConnectionState.NEEDS_RECONNECT:
            return "waits for the merchant to open our app"
        case ConnectionState.UNINSTALLED:
            return "removed our app"


def _shops(shops: list[ComparedShop]) -> Child:
    if not shops:
        return None
    rows: list[Child] = []
    for shop in shops:
        ask: Child = None
        if shop.state == ConnectionState.CONNECTED:
            ask = form(
                {"method": "post", "action": f"{PAGE}/compare"},
                input_(
                    {
                        "type": "hidden",
                        "name": "connection",
                        "value": str(shop.connection_id),
                    }
                ),
                button({"type": "submit"}, f"Compare {shop.shop_domain}"),
            )
        rows.append(
            tr(
                {},
                td({}, shop.shop_domain),
                td({}, _connection_text(shop.state)),
                td({}, _run_text(shop)),
                td({}, ask),
            )
        )
    return _grid(("Shop", "State", "Last compared", "Compare now"), rows)


def render_list(catalogs: list[SellerCatalog], note: str | None) -> Html:
    sections: list[Child] = []
    for catalog in catalogs:
        if not catalog.products and not catalog.shops:
            continue
        to_classify: list[Child] = []
        classified: list[Child] = []
        for product in catalog.products:
            row = _product_row(catalog, product)
            if product.id in catalog.codes:
                classified.append(row)
            else:
                to_classify.append(row)
        seller = catalog.seller
        sections.append(
            section(
                {},
                h2({}, f"{seller.display_name} ({merchant_public_id(seller.id)})"),
                _shops(catalog.shops),
                _given_twice(catalog.given_twice),
                _grid(
                    (
                        "Product",
                        "Type",
                        "Our HS code",
                        "Suggested",
                        "Variants ready",
                        "Still needed",
                    ),
                    [*to_classify, *classified],
                ),
            )
        )
    return staff_page(
        "Products",
        PAGE,
        (),
        h1({}, "Products"),
        p({"role": "status"}, strong({}, note)) if note else None,
        p(
            {"class": "muted"},
            "What each product still needs before we can sell and ship it, those"
            " without our HS code first. A code set on a product holds for each of"
            " its SKUs.",
        ),
        sections if sections else p({"class": "muted"}, "No products yet."),
    )


# --- one product ---------------------------------------------------------------------


async def product_page(
    request: Request,
    database_url: str,
    environment: Environment,
    open_connection: Connect,
    now: datetime,
) -> Response:
    product_id = parse_product_id(request.path_params["product_id"])
    if product_id is None:
        return Response("no such product", status_code=404)
    async with await connect(database_url, open_connection=open_connection) as conn:
        merchant_id = await merchant_of_product(conn, product_id)
        if merchant_id is None:
            return Response("no such product", status_code=404)
        seller = await read_merchant(conn, merchant_id)
        assert seller is not None, "a product's merchant exists: a foreign key says so"
        market = await market_in_force(conn)
        catalog = await _catalog(conn, seller, _categories(market))
        product = _of_id(catalog, product_id)
        if product is None:
            return Response("no such product", status_code=404)
        prices: Abroad | None = None
        if market is not None:
            chosen = _chosen(catalog, product)
            prices = await abroad(
                conn, market, catalog.facts, product, chosen, environment, now
            )
    note = request.query_params.get("note")
    return HTMLResponse(render_product(catalog, product, prices, note).markup)


def _of_id(catalog: SellerCatalog, product_id: ProductId) -> Product | None:
    """None if its shop removed it since the caller asked whose it is."""
    for product in catalog.products:
        if product.id == product_id:
            return product
    return None


def _back(product_id: ProductId, note: str) -> Response:
    return RedirectResponse(
        f"{_address(product_id)}?{urlencode({'note': note})}", status_code=303
    )


async def set_code(
    request: Request,
    database_url: str,
    open_connection: Connect,
    now: datetime,
    rng: random.Random,
) -> Response:
    if not same_origin(request):
        return Response("cross-site POST refused", status_code=403)
    product_id = parse_product_id(request.path_params["product_id"])
    if product_id is None:
        return Response("no such product", status_code=404)
    sent = await read_form(request, ClassifyForm)
    if sent is None:
        return Response("bad form", status_code=400)
    hs_code = parse_our_code(sent.hs_code)
    if hs_code is None:
        return _back(product_id, "not classified: an HS code is 6 to 10 digits")
    async with (
        await connect(database_url, open_connection=open_connection) as conn,
        transaction(conn),
    ):
        merchant_id = await merchant_of_product(conn, product_id)
        if merchant_id is None:
            return Response("no such product", status_code=404)
        outcome = await classify_product(
            conn, merchant_id, product_id, hs_code, sent.shown, PERSON, now, rng
        )
    match outcome:
        case ChangedSince():
            return _back(
                product_id,
                "not classified: something here changed since you opened the page,"
                " look again",
            )
        case Classified(skus=skus, left_out=left_out):
            count = "1 SKU" if len(skus) == 1 else f"{len(skus)} SKUs"
            note = f"now {hs_code}, for {count}"
            if left_out:
                note += (
                    f"; not for {', '.join(left_out)}, which another product has too"
                )
            return _back(product_id, note)


async def set_category(
    request: Request, database_url: str, open_connection: Connect, now: datetime
) -> Response:
    if not same_origin(request):
        return Response("cross-site POST refused", status_code=403)
    product_id = parse_product_id(request.path_params["product_id"])
    if product_id is None:
        return Response("no such product", status_code=404)
    sent = await read_form(request, CategoryForm)
    if sent is None:
        return Response("bad form", status_code=400)
    async with (
        await connect(database_url, open_connection=open_connection) as conn,
        transaction(conn),
    ):
        if await merchant_of_product(conn, product_id) is None:
            return Response("no such product", status_code=404)
        chosen: GoodsCategory | None = None
        for listed in _categories(await market_in_force(conn)):
            if str(listed.category) == sent.category:
                chosen = listed.category
        if sent.category and chosen is None:
            return Response("no such category", status_code=400)
        refused = await choose_category(
            conn, product_id, chosen, int(sent.seen), PERSON, now
        )
    if refused is not None:
        return _back(
            product_id,
            "not set: the category was changed since you opened the page, look again",
        )
    if chosen is None:
        return _back(product_id, "the category is now what the HS code gives")
    return _back(product_id, f"the category is now {chosen}")


async def ask_prices(
    request: Request,
    database_url: str,
    environment: Environment,
    open_connection: Connect,
    now: datetime,
    rng: random.Random,
) -> Response:
    """Ask for what one of the variant's estimates lacks; the worker makes the calls."""
    if not same_origin(request):
        return Response("cross-site POST refused", status_code=403)
    product_id = parse_product_id(request.path_params["product_id"])
    if product_id is None:
        return Response("no such product", status_code=404)
    sent = await read_form(request, AskForm)
    if sent is None:
        return Response("bad form", status_code=400)
    async with (
        await connect(database_url, open_connection=open_connection) as conn,
        transaction(conn) as tx,
    ):
        merchant_id = await merchant_of_product(conn, product_id)
        if merchant_id is None:
            return Response("no such product", status_code=404)
        seller = await read_merchant(conn, merchant_id)
        assert seller is not None, "a product's merchant exists: a foreign key says so"
        market = await market_in_force(conn)
        country = CountryCode(sent.country)
        if market is None or country not in sold_into(market, now.date()):
            return Response("we do not sell there", status_code=400)
        catalog = await _catalog(conn, seller, _categories(market))
        product = _of_id(catalog, product_id)
        if product is None:
            return Response("no such product", status_code=404)
        for variant in product.variants:
            if variant.id == sent.variant:
                break
        else:
            return Response("no such variant", status_code=400)
        wanted = request_for_one(
            catalog.facts, product, variant, _chosen(catalog, product), country, now
        )
        if wanted is None:
            return _back(product_id, "not asked: the product lacks what a price needs")
        missing = await estimate(conn, market, wanted, environment)
        if not isinstance(missing, InputsMissing):
            return _back(product_id, f"nothing to ask for {country}")
        asked = await ask_within_limit(
            conn,
            merchant_id,
            DayLimit(VendorAskSource.STOREFRONT, DAILY_STOREFRONT_ASKS),
            missing,
            PERSON,
            now,
            rng,
        )
        match asked:
            case Asked():
                note = f"asked for {country}: look again in a moment"
            case LimitReached():
                tx.force_rollback = True
                note = "not asked: today's limit of new lookups is reached"
            case Refusal(message=message):
                tx.force_rollback = True
                note = f"not asked: {message}"
    return _back(product_id, note)


def _fact(name: str, value: Child) -> Html:
    return tr({}, th({}, name), td({}, value))


def _fact_rows(catalog: SellerCatalog, product: Product) -> list[Child]:
    evidence = evidence_of(product)
    details = product.details
    images: list[Child] = []
    for number, url in enumerate(details.image_urls, start=1):
        images.append(
            a({"href": url, "rel": "noreferrer", "target": "_blank"}, f"Image {number}")
        )
        images.append(" ")
    codes = ", ".join(evidence.merchant_hs_codes)
    return [
        _fact("Merchant", catalog.seller.display_name),
        _fact("Description", evidence.description),
        _fact("Type", evidence.product_type or "not given"),
        _fact("Material", evidence.material or "not given"),
        _fact("Merchant's own code", codes or "none"),
        _fact("Images", images if images else "none"),
        _fact("In the shop", details.state.value),
    ]


def _suggestions(suggestions: list[Suggestion]) -> Html:
    if not suggestions:
        return p({"class": "muted"}, "No suggestions.")
    items: list[Child] = []
    for suggestion in suggestions:
        sure = ""
        if suggestion.sureness_percent is not None:
            sure = f", {suggestion.sureness_percent}% sure"
        items.append(
            li(
                {},
                strong({}, suggestion.hs_code),
                f" from {_source_text(suggestion.source)}"
                f" (version {suggestion.source_version}{sure}),"
                f" {nato_minute(suggestion.created_at)}",
            )
        )
    return ul({}, items)


def _decided(product: Product, code: ProductClassification | None) -> Html:
    if code is None:
        return p({}, "Not classified yet.")
    said = f"{code.hs_code} since {nato_minute(code.created_at)}, by {code.actor_id}."
    if code.evidence != evidence_of(product):
        said += " The product changed since: see whether the code still holds."
    return p({}, said)


def _form(
    product: Product, suggestions: list[Suggestion], code: ProductClassification | None
) -> Html:
    # Filled in only where nothing is decided and the sources agree.
    codes: set[str] = set()
    for suggestion in suggestions:
        if suggestion.hs_code is not None:
            codes.add(str(suggestion.hs_code))
    proposed = ""
    if code is None and len(codes) == 1:
        proposed = codes.pop()
    return form(
        {"method": "post", "action": f"{_address(product.id)}/classify"},
        input_(
            {
                "type": "hidden",
                "name": "shown",
                "value": shown_as(product, suggestions, code),
            }
        ),
        label(
            {},
            "HS code ",
            input_(
                {
                    "type": "text",
                    "name": "hs_code",
                    "value": proposed,
                    "required": True,
                    "inputmode": "numeric",
                    "pattern": "[0-9. ]{6,14}",
                }
            ),
        ),
        " ",
        button({"type": "submit"}, "Classify each SKU"),
    )


def _category_form(catalog: SellerCatalog, product: Product) -> Html:
    """What the code gives, or the category a person chose over it."""
    choice = catalog.choices.get(product.id)
    chosen = _chosen(catalog, product)
    code = catalog.codes.get(product.id)
    given = "nothing before the code is set"
    if code is not None:
        found = category_of_code(catalog.facts.categories, code.hs_code)
        given = "nothing for this code" if found is None else str(found)
    options: list[Child] = [
        option(
            {"value": "", "selected": chosen is None}, f"As the HS code gives: {given}"
        )
    ]
    listed: set[GoodsCategory] = set()
    for category in catalog.facts.categories:
        listed.add(category.category)
        options.append(
            option(
                {
                    "value": str(category.category),
                    "selected": category.category == chosen,
                },
                category.label,
            )
        )
    said: Child = None
    if choice is not None and chosen is not None:
        said = p(
            {},
            f"Chosen: {chosen}, since {nato_minute(choice.created_at)}, by"
            f" {choice.actor_id}.",
            None if chosen in listed else " Our market data no longer has it.",
        )
    return div(
        {},
        said,
        form(
            {"method": "post", "action": f"{_address(product.id)}/category"},
            input_(
                {
                    "type": "hidden",
                    "name": "seen",
                    "value": "0" if choice is None else str(choice.number),
                }
            ),
            label({}, "Category ", select({"name": "category"}, options)),
            " ",
            button({"type": "submit"}, "Set the category"),
        ),
    )


def _boxes(boxes: tuple[Box, ...]) -> Html:
    if not boxes:
        return p({"class": "muted"}, "The merchant gave no boxes.")
    rows: list[Child] = []
    for box in boxes:
        rows.append(
            tr(
                {},
                td({}, box.name),
                td({}, f"{box.length_mm} × {box.width_mm} × {box.height_mm}"),
                td({"class": "num"}, box.weight_g),
                td({"class": "num"}, box.max_goods_g),
            )
        )
    return _grid(("Box", "Outside (mm)", "Empty (g)", "Most goods (g)"), rows)


def _variant_rows(catalog: SellerCatalog, product: Product) -> list[Child]:
    rows: list[Child] = []
    for variant in product.variants:
        details = variant.details
        facts = customs_facts(catalog.facts.defaults, product.details, details)
        maker = ""
        if facts.maker_id is not None:
            made_by = catalog.makers[facts.maker_id].details
            maker = f"{made_by.name}, {made_by.city}"
        code: SkuClassification | None = None
        if details.merchant_sku is not None:
            code = catalog.sku_codes.get(details.merchant_sku)
        chosen = _chosen(catalog, product)
        needs = needs_of(catalog.facts, product.details, details, chosen)
        rows.append(
            tr(
                {},
                td({}, " / ".join(details.option_values) or "the only one"),
                td({}, details.merchant_sku or ""),
                td({"class": "num"}, money_text(details.price)),
                td({"class": "num"}, _stock_text(details.stock)),
                td({"class": "num"}, "" if facts.weight_g is None else facts.weight_g),
                td({}, facts.origin_country or ""),
                td({}, maker),
                td({}, "" if code is None else code.hs_code),
                td({}, str(category_of(catalog.facts, details, chosen) or "")),
                td({}, _needs_text(needs)),
            )
        )
    return rows


def render_product(
    catalog: SellerCatalog, product: Product, prices: Abroad | None, note: str | None
) -> Html:
    title = main_text(product.details).title
    suggestions = catalog.suggestions.get(product.id, [])
    code = catalog.codes.get(product.id)
    names = " / ".join(product.details.option_names)
    return staff_page(
        title,
        PAGE,
        (),
        h1({}, title),
        p({"role": "status"}, strong({}, note)) if note else None,
        div(
            {"class": "scroll"},
            table({"class": "grid"}, tbody({}, _fact_rows(catalog, product))),
        ),
        section(
            {},
            h2({}, "Our HS code"),
            _decided(product, code),
            _suggestions(suggestions),
            _form(product, suggestions, code),
        ),
        section(
            {},
            h2({}, "Category"),
            _category_form(catalog, product),
        ),
        section(
            {},
            h2({}, "Variants"),
            _grid(
                (
                    names or "Variant",
                    "SKU",
                    "Price",
                    "Stock",
                    "Weight (g)",
                    "Origin",
                    "Maker",
                    "HS code",
                    "Category",
                    "Still needed",
                ),
                _variant_rows(catalog, product),
            ),
        ),
        render_abroad(_address(product.id), prices),
        section({}, h2({}, "The merchant's boxes"), _boxes(catalog.facts.boxes)),
    )

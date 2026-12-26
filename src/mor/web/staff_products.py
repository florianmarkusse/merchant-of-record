"""The staff Products pages (docs/design-storefront.md §4): every product with what
its variants still need before they are sold, those without our code first, and one
product with what its code is decided from, the suggestions, and a form that sets it
for each of its SKUs.

    GET  /staff/products                          the list, per merchant
    GET  /staff/products/{product_id}             one product
    POST /staff/products/{product_id}/classify    {"hs_code", "shown"}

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
    input_,
    label,
    li,
    p,
    section,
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
    Need,
    SellerFacts,
    customs_facts,
    needs_of,
    shared_skus,
)
from mor.catalog.records import Product, SuggestionSource, main_text
from mor.catalog.store import merchant_of_product, products_of
from mor.catalog.suggestions import Suggestion, suggestions_in_force
from mor.db.connect import Connection, connect
from mor.ids import ActorId, MakerId, MerchantSku, ProductId
from mor.merchants.classifications import (
    SkuClassification,
    classifications_in_force,
    parse_our_code,
)
from mor.merchants.records import Merchant
from mor.merchants.ship_from import ship_from_in_force
from mor.merchants.store import merchants, read_merchant
from mor.public_ids import merchant_public_id, parse_product_id, product_public_id
from mor.web.forms import read_form, same_origin
from mor.web.staff_layout import money_text, staff_page


PAGE = "/staff/products"
PERSON = Actor(ActorKind.STAFF, ActorId("staff-products-page"))


class ClassifyForm(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    hs_code: str
    shown: Annotated[str, Meta(pattern="^[0-9a-f]{64}$")]


@dataclass(frozen=True, kw_only=True)
class SellerCatalog:
    """A merchant's products and what we know of them."""

    seller: Merchant
    facts: SellerFacts
    products: list[Product]
    makers: dict[MakerId, Maker]
    codes: dict[ProductId, ProductClassification]
    sku_codes: dict[MerchantSku, SkuClassification]
    suggestions: dict[ProductId, list[Suggestion]]


async def _catalog(conn: Connection, seller: Merchant) -> SellerCatalog:
    products = await products_of(conn, seller.id)
    sku_codes = await classifications_in_force(conn, seller.id)
    return SellerCatalog(
        seller=seller,
        facts=SellerFacts(
            kyb_state=seller.kyb_state,
            has_ship_from=await ship_from_in_force(conn, seller.id) is not None,
            defaults=await catalog_defaults(conn, seller.id),
            classified=sku_codes.keys(),
            shared=shared_skus(products),
        ),
        products=products,
        makers=await makers_of(conn, seller.id),
        codes=await product_codes_in_force(conn, seller.id),
        sku_codes=sku_codes,
        suggestions=await suggestions_in_force(conn, seller.id),
    )


def _need_text(need: Need) -> str:
    match need:
        case Need.MERCHANT_APPROVAL:
            return "the merchant approved"
        case Need.SHIP_FROM:
            return "a ship-from address"
        case Need.CATEGORY:
            return "a category"
        case Need.OFFERED_CATEGORY:
            return "a category we offer"
        case Need.WEIGHT:
            return "a weight"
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


async def page(database_url: str, open_connection: Connect) -> Response:
    async with await connect(database_url, open_connection=open_connection) as conn:
        catalogs: list[SellerCatalog] = []
        for seller in await merchants(conn):
            catalogs.append(await _catalog(conn, seller))
    return HTMLResponse(render_list(catalogs).markup)


def _suggested(suggestions: list[Suggestion]) -> str:
    parts: list[str] = []
    for suggestion in suggestions:
        parts.append(f"{suggestion.hs_code} ({_source_text(suggestion.source)})")
    return ", ".join(parts)


def _product_row(catalog: SellerCatalog, product: Product) -> Html:
    needs: set[Need] = set()
    ready = 0
    for variant in product.variants:
        lacking = needs_of(catalog.facts, product.details, variant.details)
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


def render_list(catalogs: list[SellerCatalog]) -> Html:
    sections: list[Child] = []
    for catalog in catalogs:
        if not catalog.products:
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
    request: Request, database_url: str, open_connection: Connect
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
        catalog = await _catalog(conn, seller)
    for product in catalog.products:
        if product.id == product_id:
            note = request.query_params.get("note")
            return HTMLResponse(render_product(catalog, product, note).markup)
    raise AssertionError(f"product {product_id} is not in its merchant's catalog")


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
        _fact(
            "Category",
            "not given" if details.category is None else str(details.category),
        ),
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
        rows.append(
            tr(
                {},
                td({}, " / ".join(details.option_values) or "the only one"),
                td({}, details.merchant_sku or ""),
                td({"class": "num"}, money_text(details.price)),
                td({"class": "num"}, str(details.stock)),
                td({"class": "num"}, "" if facts.weight_g is None else facts.weight_g),
                td({}, facts.origin_country or ""),
                td({}, maker),
                td({}, "" if code is None else code.hs_code),
                td({}, _needs_text(needs_of(catalog.facts, product.details, details))),
            )
        )
    return rows


def render_product(catalog: SellerCatalog, product: Product, note: str | None) -> Html:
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
                    "Still needed",
                ),
                _variant_rows(catalog, product),
            ),
        ),
    )

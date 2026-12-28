"""What a merchant sees in its shop's admin (docs/design-storefront.md §4, §9): its
products and what each still needs, one product with its prices abroad, the shop's
defaults, and its boxes. Its storefront's pages are in
`mor.web.shop_storefront_html`, and how many it sells in `mor.web.shop_quantities_html`.
On top of each, until it is answered, how to read the prices of a shop whose prices
include tax. The handlers are in `mor.web.shop_pages`."""

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum

from html_builder import (
    Child,
    Html,
    a,
    button,
    div,
    fieldset,
    form,
    h2,
    input_,
    label,
    legend,
    li,
    option,
    p,
    section,
    select,
    span,
    strong,
    table,
    tbody,
    td,
    th,
    thead,
    tr,
    ul,
)
from starlette.responses import Response

from mor.catalog.abroad import Abroad
from mor.catalog.boxes import Box
from mor.catalog.defaults import Maker, MakerDetails
from mor.catalog.needs import Need, customs_facts, merchant_price, needs_of
from mor.catalog.records import Product, main_text
from mor.catalog.seller_catalog import SellerCatalog, chosen_category
from mor.catalog.shop_prices import AsListed, ShopPrices, TaxTakenOut
from mor.ids import CountryCode, MakerId, ProductId, ShopProductId
from mor.markets.records import MarketSet
from mor.public_ids import product_public_id
from mor.shops import registry
from mor.shops.records import CatalogRunState
from mor.web.abroad_html import country_names, render_abroad
from mor.web.shop_layout import base_of, shop_page
from mor.web.shop_session import Visitor
from mor.web.staff_layout import money_text, percent_text


GRAMS = "[1-9][0-9]{0,5}"
EMPTY_BOX_GRAMS = "0|[1-9][0-9]{0,5}"
MILLIMETRES = "[1-9][0-9]{0,3}"
PERCENT = r"[0-9]{1,2}([.,][0-9]{1,4})?"
NAME_MAX = 200
MOST_BOXES = 20


class Said(StrEnum):
    """What a form did, as the address of the page after it says."""

    SAVED = "saved"
    REMOVED = "removed"
    ANSWERED = "answered"
    SETTING_CHANGED = "setting_changed"
    MAKER_GONE = "maker_gone"
    ASKED = "asked"
    NOTHING_TO_ASK = "nothing_to_ask"
    CANNOT_PRICE = "cannot_price"
    LIMIT_REACHED = "limit_reached"
    CANNOT_ASK = "cannot_ask"
    NAME_SETTLED = "name_settled"
    WENT_LIVE = "went_live"
    CANNOT_GO_LIVE = "cannot_go_live"
    PAUSED = "paused"
    NOT_LIVE = "not_live"
    NUMBER_SET = "number_set"
    NUMBER_TAKEN_BACK = "number_taken_back"
    SOLD_SINCE = "sold_since"
    VARIANT_GONE = "variant_gone"
    CONFIRMED = "confirmed"
    OUT_OF_STOCK = "out_of_stock"
    CONFIRMED_BEFORE = "confirmed_before"
    REFUNDED_BEFORE = "refunded_before"
    CANCELLED_BEFORE = "cancelled_before"
    TIMED_OUT = "timed_out"
    ORDER_CANCELLED = "order_cancelled"
    CANCEL_ASKED = "cancel_asked"
    TOO_LATE_TO_CANCEL = "too_late_to_cancel"
    LABEL_ON_ITS_WAY = "label_on_its_way"
    SOLD_AGAIN = "sold_again"


def said_text(said: Said) -> str:
    match said:
        case Said.SAVED:
            return "Saved."
        case Said.REMOVED:
            return "Removed."
        case Said.ANSWERED:
            return "Saved: your prices are read this way from now on."
        case Said.SETTING_CHANGED:
            return (
                "Not saved: your shop changed whether its prices include tax since you"
                " opened the page. Look again."
            )
        case Said.MAKER_GONE:
            return "Not saved: that maker is not there any more. Choose again."
        case Said.ASKED:
            return "We are fetching the prices: look again in a moment."
        case Said.NOTHING_TO_ASK:
            return "There is nothing left to fetch for that country."
        case Said.CANNOT_PRICE:
            return "Not fetched: the product still lacks what a price needs."
        case Said.LIMIT_REACHED:
            return "Not fetched: today's limit is reached. Try again tomorrow."
        case Said.CANNOT_ASK:
            return "Not fetched: we cannot price that country at the moment."
        case Said.NAME_SETTLED:
            return "Not saved: we approved your shop's name, so only we can change it."
        case Said.WENT_LIVE:
            return "Your storefront is live: buyers abroad can order there."
        case Said.CANNOT_GO_LIVE:
            return "Your storefront is not live: see below what it waits for."
        case Said.PAUSED:
            return "Your storefront is paused: nobody can start an order there."
        case Said.NOT_LIVE:
            return "Not paused: your storefront is not live."
        case Said.NUMBER_SET:
            return "Saved: we sell so many more from now."
        case Said.NUMBER_TAKEN_BACK:
            return "Your number is taken back."
        case Said.SOLD_SINCE:
            return (
                "Not saved: since you opened the page a buyer ordered some or gave some"
                " back, or the number was changed. Look again, and count again."
            )
        case Said.VARIANT_GONE:
            return "Not saved: your shop does not have that variant any more."
        case Said.CONFIRMED:
            return (
                "Confirmed: its label is here in a moment. Take what it sold off the"
                " stock in your shop now."
            )
        case Said.OUT_OF_STOCK:
            return (
                "We are refunding the buyer. Correct the stock in your shop: until it"
                " changes, we do not sell what was in the order."
            )
        case Said.CONFIRMED_BEFORE:
            return "Nothing changed: the order was confirmed before."
        case Said.REFUNDED_BEFORE:
            return "Nothing changed: you said before that it is out of stock."
        case Said.CANCELLED_BEFORE:
            return "Do not send it: the order was cancelled, and its buyer is refunded."
        case Said.TIMED_OUT:
            return "Do not send it: your 2 days were over, and its buyer is refunded."
        case Said.ORDER_CANCELLED:
            return "Do not send it: the order is cancelled, and its buyer is refunded."
        case Said.CANCEL_ASKED:
            return "Do not send it: we are cancelling its label, then refund its buyer."
        case Said.TOO_LATE_TO_CANCEL:
            return "Not cancelled: the carrier already has the parcel."
        case Said.LABEL_ON_ITS_WAY:
            return "Not cancelled yet: its label is being made. Try again in a moment."
        case Said.SOLD_AGAIN:
            return "We sell it again."


@dataclass(frozen=True, kw_only=True)
class View:
    """What every page is made from."""

    visitor: Visitor
    market: MarketSet | None
    catalog: SellerCatalog
    in_shop: Mapping[ProductId, ShopProductId]  # those of the shop it is seen in
    said: Said | None


def base_in(view: View) -> str:
    return base_of(view.visitor.app.id)


def framed(view: View, heading: str, current: str, *content: Child) -> Response:
    prices = view.catalog.facts.shops[view.visitor.connection_id]
    asks: Child = None
    if prices.include_tax is True and prices.answer is None:
        asks = div(
            {"class": "notice warn"},
            h2({}, "How should we read your prices?"),
            p(
                {},
                "Your shop's prices include tax. Until you answer, your products show"
                " no price abroad and cannot be sold there.",
            ),
            _prices_form(view, prices),
        )
    said = None if view.said is None else said_text(view.said)
    return shop_page(view.visitor.app.id, heading, current, said, asks, content)


def grid(headings: tuple[str, ...], rows: list[Child]) -> Html:
    heads: list[Child] = []
    for heading in headings:
        heads.append(th({}, heading))
    return div(
        {"class": "scroll"},
        table({"class": "grid"}, thead({}, tr({}, heads)), tbody({}, rows)),
    )


def field(name: str, control: Html, hint: str | None = None) -> Html:
    return label(
        {"class": "field"},
        span({}, name),
        control,
        span({"class": "muted"}, hint) if hint else None,
    )


def text_input(name: str, *, value: str = "", required: bool) -> Html:
    return input_(
        {
            "type": "text",
            "name": name,
            "value": value,
            "required": required,
            "maxlength": NAME_MAX,
        }
    )


def _number(name: str, pattern: str, value: int | None, *, required: bool) -> Html:
    return input_(
        {
            "type": "text",
            "inputmode": "numeric",
            "name": name,
            "pattern": pattern,
            "title": "A whole number",
            "value": "" if value is None else str(value),
            "required": required,
        }
    )


def _country_select(
    view: View, name: str, chosen: CountryCode | None, unset: str, *, required: bool
) -> Html:
    options: list[Child] = [option({"value": "", "selected": chosen is None}, unset)]
    for code, words in country_names(view.market).items():
        options.append(option({"value": str(code), "selected": code == chosen}, words))
    return select({"name": name, "required": required}, options)


def _maker_text(maker: MakerDetails) -> str:
    return f"{maker.name}, {maker.city}"


def _maker_select(
    makers: Mapping[MakerId, Maker], chosen: MakerId | None, unset: str
) -> Html:
    options: list[Child] = [option({"value": "", "selected": chosen is None}, unset)]
    for maker_id, maker in makers.items():
        options.append(
            option(
                {"value": str(maker_id), "selected": maker_id == chosen},
                _maker_text(maker.details),
            )
        )
    return select({"name": "maker"}, options)


# --- how prices are read -------------------------------------------------------------


def _prices_form(view: View, prices: ShopPrices) -> Html:
    as_listed = isinstance(prices.answer, AsListed)
    rate = ""
    if isinstance(prices.answer, TaxTakenOut):
        rate = percent_text(prices.answer.rate).removesuffix("%")
    return form(
        {"method": "post", "action": f"{base_in(view)}/prices"},
        input_(
            {
                "type": "hidden",
                "name": "setting_number",
                "value": str(prices.setting_number),
            }
        ),
        fieldset(
            {},
            legend({}, "For a sale abroad, we pay you"),
            label(
                {"class": "choice"},
                input_(
                    {
                        "type": "radio",
                        "name": "reading",
                        "value": "as_listed",
                        "required": True,
                        "checked": as_listed,
                    }
                ),
                "the price in your shop, in full",
            ),
            label(
                {"class": "choice"},
                input_(
                    {
                        "type": "radio",
                        "name": "reading",
                        "value": "tax_taken_out",
                        "required": True,
                        "checked": rate != "",
                    }
                ),
                "the price in your shop without the tax in it",
            ),
        ),
        field(
            "The tax your prices include, in percent",
            input_(
                {
                    "type": "text",
                    "inputmode": "decimal",
                    "name": "rate",
                    "pattern": PERCENT,
                    "title": "A percentage, such as 10 or 7.5",
                    "value": rate,
                }
            ),
            "Only for a price without the tax. One rate holds for the whole shop.",
        ),
        p(
            {"class": "muted"},
            "Buyers abroad pay their own country's tax on top. Whether you owe tax at"
            " home on what you sell to us is for you to find out.",
        ),
        button({"type": "submit"}, "Save how to read my prices"),
    )


def _prices_section(view: View) -> Child:
    prices = view.catalog.facts.shops[view.visitor.connection_id]
    match prices.include_tax:
        case None:
            said = "We have not read yet whether your shop's prices include tax."
        case False:
            said = "Your shop's prices are without tax, so we take them as they are."
        case True:
            if prices.answer is None:
                return None  # asked on top of the page
            return section(
                {}, h2({}, "How we read your prices"), _prices_form(view, prices)
            )
    return section({}, h2({}, "How we read your prices"), p({}, said))


# --- the products --------------------------------------------------------------------


def _need_text(need: Need) -> str:
    match need:
        case Need.MERCHANT_APPROVAL:
            return "our approval of your business"
        case Need.SHIP_FROM:
            return "the address your parcels leave from, which we ask you for"
        case Need.CATEGORY:
            return "a category"
        case Need.OFFERED_CATEGORY:
            return "nothing you can do: we do not sell this kind of goods yet"
        case Need.WEIGHT:
            return "its weight"
        case Need.BOX:
            return "a box that takes it"
        case Need.ORIGIN:
            return "the country it is made in"
        case Need.SKU:
            return "a SKU, in your shop"
        case Need.UNIQUE_SKU:
            return "a SKU no other has, in your shop"
        case Need.CLASSIFICATION:
            return "our customs code"
        case Need.MAKER:
            return "who makes it"
        case Need.PRICE_READING:
            return "how to read its price"
        case Need.INSTALLED:
            return "our app in its shop"
        case Need.ACTIVE:
            return "to be active in your shop"
        case Need.STOCK:
            return "stock in your shop or a number you set for us"


def _is_ours(need: Need) -> bool:
    """Whether it is for us to do."""
    match need:
        case (
            Need.MERCHANT_APPROVAL
            | Need.SHIP_FROM
            | Need.CATEGORY
            | Need.OFFERED_CATEGORY
            | Need.CLASSIFICATION
        ):
            return True
        case (
            Need.WEIGHT
            | Need.BOX
            | Need.ORIGIN
            | Need.SKU
            | Need.UNIQUE_SKU
            | Need.MAKER
            | Need.PRICE_READING
            | Need.INSTALLED
            | Need.ACTIVE
            | Need.STOCK
        ):
            return False


def _needs_text(needs: set[Need], *, ours: bool) -> str:
    parts: list[str] = []
    for need in Need:
        if need in needs and _is_ours(need) == ours:
            parts.append(_need_text(need))
    return ", ".join(parts)


def _shop_link(view: View, product: Product, words: str) -> Child:
    """To the product in the admin around us; nothing for one of another shop."""
    platform_product_id = view.in_shop.get(product.id)
    if platform_product_id is None:
        return None
    address = registry.product_address(
        view.visitor.app, view.visitor.opened.shop_domain, platform_product_id
    )
    return a({"href": address, "target": "_top"}, words)


def _given_twice(view: View) -> Child:
    if not view.catalog.given_twice:
        return None
    items: list[Child] = []
    for sku, carriers in view.catalog.given_twice.items():
        said: list[Child] = [strong({}, sku), ": "]
        for number, carrier in enumerate(carriers):
            if number > 0:
                said.append(", ")
            name = main_text(carrier.product.details).title
            said.append(_shop_link(view, carrier.product, name) or name)
            options = " / ".join(carrier.variant.details.option_values)
            said.append(f" ({options})" if options else None)
        items.append(li({}, said))
    return section(
        {"class": "notice warn"},
        h2({}, "SKUs given twice"),
        p(
            {},
            "We cannot tell these apart, so they are not sold abroad. Give each its own"
            " SKU in your shop.",
        ),
        ul({}, items),
    )


def _product_row(view: View, product: Product) -> Html:
    catalog = view.catalog
    needs: set[Need] = set()
    ready = 0
    for variant in product.variants:
        lacking = needs_of(
            catalog.facts, product, variant, chosen_category(catalog, product)
        )
        if not lacking:
            ready += 1
        needs.update(lacking)
    yours = _needs_text(needs, ours=False)
    title = main_text(product.details).title
    address = f"{base_in(view)}/products/{product_public_id(product.id)}"
    return tr(
        {},
        td({}, a({"href": address}, title)),
        td({"class": "num"}, f"{ready} of {len(product.variants)}"),
        td(
            {"class": "words"}, yours if product.variants else "a variant, in your shop"
        ),
        td({"class": "words"}, _needs_text(needs, ours=True)),
    )


def _is_being_read(view: View) -> bool:
    """Whether the shop was never compared to the end, and is not stopped."""
    for shop in view.catalog.shops:
        if shop.connection_id == view.visitor.connection_id:
            match shop.run_state:
                case None | CatalogRunState.RUNNING:
                    return True
                case (
                    CatalogRunState.FINISHED
                    | CatalogRunState.STOPPED
                    | CatalogRunState.REPLACED
                ):
                    return False
    return False


def products_page(view: View) -> Response:
    rows: list[Child] = []
    for product in view.catalog.products:
        rows.append(_product_row(view, product))
    listed: Child = p({"class": "muted"}, "Your shop has no products yet.")
    if rows:
        listed = grid(
            ("Product", "Variants ready", "It needs from you", "It needs from us"), rows
        )
    return framed(
        view,
        "Products",
        "products",
        p({"class": "notice info"}, "We are reading your shop: look again in a moment.")
        if _is_being_read(view)
        else None,
        _given_twice(view),
        p(
            {},
            "What each product still needs before we can sell and ship it abroad, and"
            " what it would cost there. Your own shop and checkout stay as they are.",
        ),
        listed,
    )


# --- one product ---------------------------------------------------------------------


def _variant_rows(view: View, product: Product) -> list[Child]:
    catalog = view.catalog
    names = country_names(view.market)
    rows: list[Child] = []
    for variant in product.variants:
        details = variant.details
        facts = customs_facts(catalog.facts.defaults, product.details, details)
        chosen = chosen_category(catalog, product)
        needs = set(needs_of(catalog.facts, product, variant, chosen))
        price = merchant_price(catalog.facts, product, details)
        origin = ""
        if facts.origin_country is not None:
            origin = names.get(facts.origin_country, str(facts.origin_country))
        rows.append(
            tr(
                {},
                td({}, " / ".join(details.option_values) or "the only one"),
                td({"class": "code"}, details.merchant_sku or ""),
                td({"class": "num"}, "" if price is None else money_text(price)),
                td(
                    {"class": "num"},
                    "not counted" if details.stock is None else str(details.stock),
                ),
                td({"class": "num"}, "" if facts.weight_g is None else facts.weight_g),
                td({}, origin),
                td({"class": "words"}, _needs_text(needs, ours=False)),
                td({"class": "words"}, _needs_text(needs, ours=True)),
            )
        )
    return rows


def _default_text(value: str | None) -> str:
    return "As the shop's default" + (f": {value}" if value else ", which is not set")


def _own_form(view: View, product: Product) -> Html:
    details = product.details
    defaults = view.catalog.facts.defaults
    names = country_names(view.market)
    origin: str | None = None
    if defaults.origin_country is not None:
        origin = names.get(defaults.origin_country, str(defaults.origin_country))
    maker: str | None = None
    if defaults.maker_id is not None:
        maker = _maker_text(view.catalog.makers[defaults.maker_id].details)
    weight: str | None = None
    if details.product_type is not None:
        grams = defaults.type_weights.get(details.product_type)
        weight = None if grams is None else f"{grams} g"
    return form(
        {
            "method": "post",
            "action": f"{base_in(view)}/products/{product_public_id(product.id)}/own",
        },
        field(
            "Made in",
            _country_select(
                view,
                "origin",
                details.origin_country,
                _default_text(origin),
                required=False,
            ),
        ),
        field(
            "Weight of one, in grams",
            _number("weight_g", GRAMS, details.weight_g, required=False),
            f"Left empty: {_default_text(weight).lower()}.",
        ),
        field(
            "Maker",
            _maker_select(view.catalog.makers, details.maker_id, _default_text(maker)),
        ),
        p(
            {"class": "muted"},
            "A weight or country that your shop gives for a variant goes first.",
        ),
        button({"type": "submit"}, "Save"),
    )


def product_page(view: View, product: Product, prices: Abroad | None) -> Response:
    names = " / ".join(product.details.option_names)
    address = f"{base_in(view)}/products/{product_public_id(product.id)}"
    return framed(
        view,
        main_text(product.details).title,
        "products",
        p({}, _shop_link(view, product, "See it in your shop"))
        if product.id in view.in_shop
        else None,
        section(
            {},
            h2({}, "Variants"),
            grid(
                (
                    names or "Variant",
                    "SKU",
                    "We pay you",
                    "Stock",
                    "Weight (g)",
                    "Made in",
                    "It needs from you",
                    "It needs from us",
                ),
                _variant_rows(view, product),
            ),
        ),
        render_abroad(address, prices, country_names(view.market)),
        section({}, h2({}, "What your shop does not say"), _own_form(view, product)),
    )


# --- the shop's defaults -------------------------------------------------------------


def _type_weights(view: View) -> Child:
    weights = view.catalog.facts.defaults.type_weights
    types = set(weights)
    for product in view.catalog.products:
        if product.details.product_type is not None:
            types.add(product.details.product_type)
    if not types:
        return p({"class": "muted"}, "Your products have no types in your shop.")
    rows: list[Child] = []
    for product_type in sorted(types):
        rows.append(
            form(
                {
                    "method": "post",
                    "class": "row",
                    "action": f"{base_in(view)}/type-weights",
                },
                input_(
                    {"type": "hidden", "name": "product_type", "value": product_type}
                ),
                field(
                    f"{product_type}, in grams",
                    _number(
                        "weight_g", GRAMS, weights.get(product_type), required=False
                    ),
                ),
                button(
                    {
                        "type": "submit",
                        "aria-label": f"Save the weight of {product_type}",
                    },
                    "Save",
                ),
            )
        )
    return div({"class": "rows"}, rows)


def _maker_form(view: View) -> Html:
    return form(
        {"method": "post", "action": f"{base_in(view)}/makers"},
        field("Legal name", text_input("name", required=True)),
        field("Address", text_input("line1", required=True)),
        field("Address, second line (if any)", text_input("line2", required=False)),
        field("City or district", text_input("city", required=True)),
        field("Province or state (if any)", text_input("region", required=False)),
        field("Postcode (if any)", text_input("postcode", required=False)),
        field(
            "Country",
            _country_select(view, "country", None, "Choose one", required=True),
        ),
        label(
            {"class": "choice"},
            input_(
                {
                    "type": "checkbox",
                    "name": "as_default",
                    "value": "yes",
                    "checked": view.catalog.facts.defaults.maker_id is None,
                }
            ),
            "Makes every product that names no other",
        ),
        button({"type": "submit"}, "Add the maker"),
    )


def _maker_list(makers: Mapping[MakerId, Maker]) -> Child:
    if not makers:
        return p({"class": "muted"}, "You gave no maker yet.")
    items: list[Child] = []
    for maker in makers.values():
        each = maker.details
        parts: list[str] = [each.name, each.line1]
        for part in (each.line2, each.postcode, each.city, each.region):
            if part is not None:
                parts.append(part)
        items.append(li({}, ", ".join([*parts, str(each.country)])))
    return ul({}, items)


def defaults_page(view: View) -> Response:
    defaults = view.catalog.facts.defaults
    return framed(
        view,
        "Shop defaults",
        "defaults",
        p(
            {},
            "What holds for each product that does not say otherwise, in your shop or"
            " on its own page here.",
        ),
        section(
            {},
            h2({}, "Origin and maker"),
            form(
                {"method": "post", "action": f"{base_in(view)}/defaults"},
                field(
                    "Made in",
                    _country_select(
                        view,
                        "origin",
                        defaults.origin_country,
                        "Not set",
                        required=False,
                    ),
                ),
                field(
                    "Maker",
                    _maker_select(view.catalog.makers, defaults.maker_id, "Not set"),
                    "Who made the goods, as buyers and customs may ask for it.",
                ),
                button({"type": "submit"}, "Save"),
            ),
        ),
        section(
            {},
            h2({}, "Makers"),
            _maker_list(view.catalog.makers),
            p(
                {"class": "muted"},
                "One is never changed: if something is wrong, add it again and choose"
                " the new one.",
            ),
            _maker_form(view),
        ),
        section(
            {},
            h2({}, "Weight of one, by product type"),
            p({"class": "muted"}, "An empty weight is removed."),
            _type_weights(view),
        ),
        _prices_section(view),
    )


# --- the boxes -----------------------------------------------------------------------


def _box_rows(view: View, boxes: tuple[Box, ...]) -> list[Child]:
    rows: list[Child] = []
    for box in boxes:
        rows.append(
            tr(
                {},
                td({}, box.name),
                td({}, f"{box.length_mm} × {box.width_mm} × {box.height_mm}"),
                td({"class": "num"}, box.weight_g),
                td({"class": "num"}, box.max_goods_g),
                td(
                    {},
                    form(
                        {"method": "post", "action": f"{base_in(view)}/boxes/remove"},
                        input_({"type": "hidden", "name": "name", "value": box.name}),
                        button(
                            {
                                "type": "submit",
                                "class": "quiet",
                                "aria-label": f"Remove {box.name}",
                            },
                            "Remove",
                        ),
                    ),
                ),
            )
        )
    return rows


def boxes_page(view: View) -> Response:
    boxes = view.catalog.facts.boxes
    listed: Child = p({"class": "muted"}, "You gave no boxes yet.")
    if boxes:
        listed = grid(
            ("Box", "Outside (mm)", "Empty (g)", "Most goods (g)", "Remove it"),
            _box_rows(view, boxes),
        )
    return framed(
        view,
        "Boxes",
        "boxes",
        p(
            {},
            "What you pack orders in. We take the smallest box that holds an order's"
            " weight, and work out shipping from it. If a carrier bills more because"
            " a size or weight here is wrong, you pay the difference.",
        ),
        listed,
        section(
            {},
            h2({}, "Add a box, or change one"),
            form(
                {"method": "post", "action": f"{base_in(view)}/boxes"},
                field(
                    "Name",
                    text_input("name", required=True),
                    "The name of a box above changes that one.",
                ),
                fieldset(
                    {},
                    legend({}, "Its size outside, packed and closed"),
                    field(
                        "Length (mm)",
                        _number("length_mm", MILLIMETRES, None, required=True),
                    ),
                    field(
                        "Width (mm)",
                        _number("width_mm", MILLIMETRES, None, required=True),
                    ),
                    field(
                        "Height (mm)",
                        _number("height_mm", MILLIMETRES, None, required=True),
                    ),
                ),
                field(
                    "Weight of the empty box (g)",
                    _number("weight_g", EMPTY_BOX_GRAMS, None, required=True),
                ),
                field(
                    "Most weight of goods it takes (g)",
                    _number("max_goods_g", GRAMS, None, required=True),
                ),
                button({"type": "submit"}, "Save the box"),
            ),
        ),
    )

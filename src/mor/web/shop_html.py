"""What a merchant sees in its shop's admin (docs/design-storefront.md §4, §9), or
signed in to us (docs/design-sign-in.md §5): its products and what each still needs, one
product with its prices abroad, the shop's defaults, and its boxes. Its storefront's
pages are in `mor.web.shop_storefront_html`, how many it sells in
`mor.web.shop_quantities_html`, where its orders are kept in
`mor.web.shop_keeping_html`, its own addresses in `mor.web.shop_address_html`, and its
people in `mor.web.shop_people`.
On top of each, until it is answered, how to read the prices of a shop whose prices
include tax. The handlers are in `mor.web.shop_pages`.

A form that is refused comes back on its page with what was typed (`Refused`): each
form's fields are filled in by `text_in` and `is_chosen`."""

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
    hidden,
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
    td,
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
from mor.markets.changes import percent_text
from mor.markets.records import MarketSet
from mor.order_copies.settings import keepings_of
from mor.public_ids import product_public_id
from mor.shops import registry
from mor.shops.records import CatalogRunState
from mor.web.abroad_html import country_names, render_abroad
from mor.web.shop_layout import HOME, MenuLink, shop_page
from mor.web.shop_session import Visitor
from mor.web.staff_layout import grid, money_text, stock_text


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
    COPY_ASKED = "copy_asked"
    COPY_NOT_OPEN = "copy_not_open"
    KEEPING_SAVED = "keeping_saved"
    SELLING_STOPPED = "selling_stopped"
    ADDRESS_ASKED = "address_asked"
    ADDRESS_LOOKED = "address_looked"
    ADDRESS_REMOVED = "address_removed"
    ADDRESS_GONE = "address_gone"
    PERSON_ADDED = "person_added"
    PERSON_ADDED_BEFORE = "person_added_before"
    PERSON_REMOVED = "person_removed"
    PERSON_GONE = "person_gone"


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
                "Confirmed: its label is here in a moment. The order says below what to"
                " do about the stock in your shop."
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
        case Said.COPY_ASKED:
            return "We are asking your shop: look again in a moment."
        case Said.COPY_NOT_OPEN:
            return "Nothing changed: that is settled already."
        case Said.KEEPING_SAVED:
            return "Saved: it holds for each order from now."
        case Said.SELLING_STOPPED:
            return "Stopped: nobody can start an order with us in your shop."
        case Said.ADDRESS_ASKED:
            return "Saved. Add the record below at your domain: we look for it."
        case Said.ADDRESS_LOOKED:
            return "We are looking: open this page again in a moment."
        case Said.ADDRESS_REMOVED:
            return "Removed: buyers are sent to our address again."
        case Said.ADDRESS_GONE:
            return "Nothing changed: that address was removed before."
        case Said.PERSON_ADDED:
            return "Added. We sent no email: tell your colleague where to sign in."
        case Said.PERSON_ADDED_BEFORE:
            return "Nothing changed: that address can sign in already."
        case Said.PERSON_REMOVED:
            return "Removed: that person sees nothing of yours from now."
        case Said.PERSON_GONE:
            return "Nothing changed: that person was removed before."


@dataclass(frozen=True, kw_only=True)
class Refused:
    """A form that did nothing, for the page that shows it again."""

    form: str  # where it was sent to, below the pages' base: "boxes"
    why: str
    typed: Mapping[str, str]


@dataclass(frozen=True, kw_only=True)
class View:
    """What every page is made from."""

    visitor: Visitor
    market: MarketSet | None
    catalog: SellerCatalog
    in_shop: Mapping[ProductId, ShopProductId]  # those of the shop it is seen in
    has_storefront: bool
    said: Said | None
    refused: Refused | None


def base_in(view: View) -> str:
    return view.visitor.base


# --- what a form's fields hold -------------------------------------------------------


type Typed = Mapping[str, str] | None  # None: the form is not the refused one


def typed_in(view: View, form_path: str) -> Typed:
    refused = view.refused
    if refused is None or refused.form != form_path:
        return None
    return refused.typed


def typed_in_one(view: View, form_path: str, name: str, held: str | None) -> Typed:
    """For one of several forms sent to the same address, which its hidden field tells
    from the others. `held` None: it is the one without that field."""
    typed = typed_in(view, form_path)
    return None if typed is None or typed.get(name) != held else typed


def text_in(typed: Typed, name: str, stored: str = "") -> str:
    return stored if typed is None else typed.get(name, "")


def is_chosen(typed: Typed, name: str, value: str, *, stored: bool) -> bool:
    return stored if typed is None else typed.get(name) == value


# --- around every page ---------------------------------------------------------------


def _menu(view: View, current: str) -> list[MenuLink]:
    """`current`: the menu's address this page is under."""
    pages = [
        ("products", "Products"),
        ("orders", "Orders"),
        ("defaults", "Shop defaults"),
        ("boxes", "Boxes"),
    ]
    if view.visitor.shop is not None:
        pages.append(("quantities", "How many we sell"))
        if len(keepings_of(view.visitor.shop.app)) > 1:
            pages.append(("keeping", "Orders in your shop"))
        if registry.has_extension(view.visitor.shop.app.platform):
            pages.append(("selling", "Sell in your shop"))
    if view.has_storefront:
        pages.append(("storefront", "Storefront"))
        pages.append(("share", "Share your store"))
    pages.append(("address", "Your own address"))
    if view.visitor.person is not None:
        pages.append(("people", "People"))
    links: list[MenuLink] = []
    for path, words in pages:
        links.append(MenuLink(f"{base_in(view)}/{path}", words, path == current))
    if view.visitor.person is not None:
        links.append(MenuLink(HOME, "Your merchants"))
    return links


def shop_prices(view: View) -> ShopPrices | None:
    """None for a merchant without a shop."""
    shop = view.visitor.shop
    return None if shop is None else view.catalog.facts.shops[shop.connection_id]


def framed(view: View, heading: str, current: str, *content: Child) -> Response:
    prices = shop_prices(view)
    asks: Child = None
    if prices is not None and prices.include_tax is True and prices.answer is None:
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
    refused = None if view.refused is None else view.refused.why
    menu = _menu(view, current)
    return shop_page(menu, heading, said, refused, asks, content)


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


def typed_input(typed: Typed, name: str, *, required: bool) -> Html:
    return text_input(name, value=text_in(typed, name), required=required)


def _number(name: str, pattern: str, value: str, *, required: bool) -> Html:
    return input_(
        {
            "type": "text",
            "inputmode": "numeric",
            "name": name,
            "pattern": pattern,
            "title": "A whole number",
            "value": value,
            "required": required,
        }
    )


def _country_select(
    view: View, name: str, chosen: str, unset: str, *, required: bool
) -> Html:
    """`chosen`: a country's code, or nothing."""
    options: list[Child] = [option({"value": "", "selected": chosen == ""}, unset)]
    for code, words in country_names(view.market).items():
        options.append(
            option({"value": str(code), "selected": str(code) == chosen}, words)
        )
    return select({"name": name, "required": required}, options)


def _stored(value: CountryCode | MakerId | int | None) -> str:
    """As a field holds it."""
    return "" if value is None else str(value)


def _maker_text(maker: MakerDetails) -> str:
    return f"{maker.name}, {maker.city}"


def _maker_select(makers: Mapping[MakerId, Maker], chosen: str, unset: str) -> Html:
    """`chosen`: a maker's id, or nothing."""
    options: list[Child] = [option({"value": "", "selected": chosen == ""}, unset)]
    for maker_id, maker in makers.items():
        options.append(
            option(
                {"value": str(maker_id), "selected": str(maker_id) == chosen},
                _maker_text(maker.details),
            )
        )
    return select({"name": "maker"}, options)


# --- how prices are read -------------------------------------------------------------


def _prices_form(view: View, prices: ShopPrices) -> Html:
    typed = typed_in(view, "prices")
    as_listed = isinstance(prices.answer, AsListed)
    rate = ""
    if isinstance(prices.answer, TaxTakenOut):
        rate = percent_text(prices.answer.rate).removesuffix("%")
    return form(
        {"method": "post", "action": f"{base_in(view)}/prices"},
        hidden("setting_number", str(prices.setting_number)),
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
                        "checked": is_chosen(
                            typed, "reading", "as_listed", stored=as_listed
                        ),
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
                        "checked": is_chosen(
                            typed, "reading", "tax_taken_out", stored=rate != ""
                        ),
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
                    "value": text_in(typed, "rate", rate),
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
    prices = shop_prices(view)
    if prices is None:
        return None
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
            return "a SKU no other goods have, in your shop"
        case Need.UNIQUE_CHOICE:
            return "options no other variant of it has, in your shop"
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
            | Need.UNIQUE_CHOICE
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
    """To the product in its shop's admin, which is around us if we are framed; nothing
    for one of another shop, or where there is no address for it."""
    shop = view.visitor.shop
    platform_product_id = view.in_shop.get(product.id)
    if shop is None or platform_product_id is None:
        return None
    in_admin = view.visitor.person is None
    address = registry.product_address(
        shop.app, shop.shop_domain, platform_product_id, in_admin=in_admin
    )
    if address is None:
        return None
    return a({"href": address, "target": "_top" if in_admin else None}, words)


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
            "More than one product has each of these, and your shop counts their stock"
            " apart, so we cannot tell which goods are meant and do not sell them"
            " abroad. Give each product its own SKUs in your shop.",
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
    visited = view.visitor.shop
    for shop in view.catalog.shops:
        if visited is not None and shop.connection_id == visited.connection_id:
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
                    stock_text(product, variant),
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
    path = f"products/{product_public_id(product.id)}/own"
    typed = typed_in(view, path)
    return form(
        {"method": "post", "action": f"{base_in(view)}/{path}"},
        field(
            "Made in",
            _country_select(
                view,
                "origin",
                text_in(typed, "origin", _stored(details.origin_country)),
                _default_text(origin),
                required=False,
            ),
        ),
        field(
            "Weight of one, in grams",
            _number(
                "weight_g",
                GRAMS,
                text_in(typed, "weight_g", _stored(details.weight_g)),
                required=False,
            ),
            f"Left empty: {_default_text(weight).lower()}.",
        ),
        field(
            "Maker",
            _maker_select(
                view.catalog.makers,
                text_in(typed, "maker", _stored(details.maker_id)),
                _default_text(maker),
            ),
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
    in_shop = _shop_link(view, product, "See it in your shop")
    return framed(
        view,
        main_text(product.details).title,
        "products",
        None if in_shop is None else p({}, in_shop),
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
        typed = typed_in_one(view, "type-weights", "product_type", product_type)
        stored = _stored(weights.get(product_type))
        rows.append(
            form(
                {
                    "method": "post",
                    "class": "row",
                    "action": f"{base_in(view)}/type-weights",
                },
                hidden("product_type", product_type),
                field(
                    f"{product_type}, in grams",
                    _number(
                        "weight_g",
                        GRAMS,
                        text_in(typed, "weight_g", stored),
                        required=False,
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
    typed = typed_in(view, "makers")
    return form(
        {"method": "post", "action": f"{base_in(view)}/makers"},
        field("Legal name", typed_input(typed, "name", required=True)),
        field("Address", typed_input(typed, "line1", required=True)),
        field(
            "Address, second line (if any)", typed_input(typed, "line2", required=False)
        ),
        field("City or district", typed_input(typed, "city", required=True)),
        field(
            "Province or state (if any)", typed_input(typed, "region", required=False)
        ),
        field("Postcode (if any)", typed_input(typed, "postcode", required=False)),
        field(
            "Country",
            _country_select(
                view, "country", text_in(typed, "country"), "Choose one", required=True
            ),
        ),
        label(
            {"class": "choice"},
            input_(
                {
                    "type": "checkbox",
                    "name": "as_default",
                    "value": "yes",
                    "checked": is_chosen(
                        typed,
                        "as_default",
                        "yes",
                        stored=view.catalog.facts.defaults.maker_id is None,
                    ),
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
    typed = typed_in(view, "defaults")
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
                        text_in(typed, "origin", _stored(defaults.origin_country)),
                        "Not set",
                        required=False,
                    ),
                ),
                field(
                    "Maker",
                    _maker_select(
                        view.catalog.makers,
                        text_in(typed, "maker", _stored(defaults.maker_id)),
                        "Not set",
                    ),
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


def one_button(action: str, words: str, spoken: str, *held: Child) -> Html:
    """A form that is one quiet button. `spoken` says what it does to those who
    do not see what it stands beside."""
    return form(
        {"method": "post", "action": action},
        held,
        button({"type": "submit", "class": "quiet", "aria-label": spoken}, words),
    )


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
                    one_button(
                        f"{base_in(view)}/boxes/remove",
                        "Remove",
                        f"Remove {box.name}",
                        hidden("name", box.name),
                    ),
                ),
            )
        )
    return rows


def boxes_page(view: View) -> Response:
    boxes = view.catalog.facts.boxes
    typed = typed_in(view, "boxes")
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
                    typed_input(typed, "name", required=True),
                    "The name of a box above changes that one.",
                ),
                fieldset(
                    {},
                    legend({}, "Its size outside, packed and closed"),
                    field(
                        "Length (mm)",
                        _number(
                            "length_mm",
                            MILLIMETRES,
                            text_in(typed, "length_mm"),
                            required=True,
                        ),
                    ),
                    field(
                        "Width (mm)",
                        _number(
                            "width_mm",
                            MILLIMETRES,
                            text_in(typed, "width_mm"),
                            required=True,
                        ),
                    ),
                    field(
                        "Height (mm)",
                        _number(
                            "height_mm",
                            MILLIMETRES,
                            text_in(typed, "height_mm"),
                            required=True,
                        ),
                    ),
                ),
                field(
                    "Weight of the empty box (g)",
                    _number(
                        "weight_g",
                        EMPTY_BOX_GRAMS,
                        text_in(typed, "weight_g"),
                        required=True,
                    ),
                ),
                field(
                    "Most weight of goods it takes (g)",
                    _number(
                        "max_goods_g",
                        GRAMS,
                        text_in(typed, "max_goods_g"),
                        required=True,
                    ),
                ),
                button({"type": "submit"}, "Save the box"),
            ),
        ),
    )

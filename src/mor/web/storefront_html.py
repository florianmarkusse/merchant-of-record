"""The pages of a storefront (docs/design-storefront.md §6): one template for every
merchant, mobile first, without a script. English only; its words for buyers are here,
and the merchant's are its products' texts and its name."""

from dataclasses import dataclass
from typing import Literal

from html_builder import (
    Child,
    Html,
    a,
    body,
    button,
    div,
    document,
    footer,
    form,
    h1,
    h2,
    head,
    header,
    html,
    img,
    input_,
    label,
    li,
    link,
    main,
    meta,
    nav,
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
    title,
    tr,
    ul,
)

from mor.catalog.needs import Need
from mor.catalog.prices import NoBoxFits
from mor.catalog.records import main_text
from mor.entity import ENTITY
from mor.ids import CountryCode
from mor.markets.records import Country, ReturnWindow
from mor.merchants.records import Merchant
from mor.money.amount import Money
from mor.public_ids import product_public_id
from mor.quote.build import InputsMissing, Part, Quote
from mor.quote.groups import PartGroup, group_of
from mor.quote.inputs import new_asks
from mor.quote.refusals import Refusal
from mor.shops.port import ShopBrand
from mor.storefront.brands import NO_BRAND
from mor.storefront.records import MOST_OF_ONE, Cart, CartItem, Storefront
from mor.storefront.selling import Gone, LineRefusal, NotSellable, TooFew, line_name
from mor.storefront.showing import NoTotal, ShownCart, ShownProduct, ShownVariant
from mor.web.brand_css import brand_css_path
from mor.web.staff_layout import money_text, static_url


LANGUAGE = "en"  # the first part of each path; the only one so far
LOOK_AGAIN_SECONDS = 3
AT_CHECKOUT = "Shipping, duties and taxes are worked out at checkout, before you pay."

type InfoPage = Literal["terms", "returns", "contact"]
# What the cart's address may say was done.
type Said = Literal["at_checkout"]


@dataclass(frozen=True, kw_only=True)
class Shop:
    """The storefront a page is of, and how it stands."""

    storefront: Storefront
    seller: Merchant
    brand: ShopBrand
    base: str  # before each path: empty, or a preview's private link
    preview: bool
    selling: bool  # whether a checkout can start


@dataclass(frozen=True)
class Place:
    """A shop, seen from a country."""

    shop: Shop
    country: Country


def country_path(base: str, country: CountryCode) -> str:
    return f"{base}/{LANGUAGE}/{country.lower()}"


def _path(place: Place, rest: str = "") -> str:
    return f"{country_path(place.shop.base, place.country.iso2)}{rest}"


# --- the frame -----------------------------------------------------------------------


def _document(page_title: str, brand: ShopBrand, again: bool, *content: Child) -> Html:
    """`again`: the page changes by itself soon."""
    own_color: Child = None
    if brand.brand_color is not None:
        href = brand_css_path(brand.brand_color)
        own_color = link({"rel": "stylesheet", "href": href})
    refresh: Child = None
    if again:
        refresh = meta({"http-equiv": "refresh", "content": str(LOOK_AGAIN_SECONDS)})
    return document(
        html(
            {"lang": LANGUAGE},
            head(
                {},
                meta({"charset": "utf-8"}),
                meta(
                    {
                        "name": "viewport",
                        "content": "width=device-width, initial-scale=1",
                    }
                ),
                meta({"name": "robots", "content": "noindex"}),
                # A preview's address is private, and no other site is told it. Not
                # `no-referrer`: a form would then name no origin (buyer_html.py).
                meta({"name": "referrer", "content": "same-origin"}),
                refresh,
                title({}, page_title),
                link(
                    {
                        "rel": "icon",
                        "href": static_url("checkout.svg"),
                        "type": "image/svg+xml",
                    }
                ),
                link({"rel": "stylesheet", "href": static_url("css/storefront.css")}),
                own_color,
            ),
            body({}, content),
        )
    )


def _named(shop: Shop) -> Child:
    """Its logo, which says its name where it is not seen."""
    name = shop.seller.display_name
    if shop.brand.logo_url is None:
        return name
    return img({"src": shop.brand.logo_url, "alt": name, "class": "logo"})


def _banner(shop: Shop) -> Child:
    if shop.storefront.example:
        words = "This is an example shop. Its products are made up, and none is sold."
    elif shop.preview:
        words = (
            "This is a private preview. Buyers cannot open it yet, and nothing is sold."
        )
    elif not shop.selling:
        words = "This shop takes no new orders right now."
    else:
        return None
    return p({"class": "banner"}, words)


def _in_shop(place: Place, heading: str, *content: Child, again: bool = False) -> Html:
    name = place.shop.seller.display_name
    return _document(
        f"{heading} · {name}",
        place.shop.brand,
        again,
        _banner(place.shop),
        header(
            {},
            a({"href": _path(place), "class": "name"}, _named(place.shop)),
            nav(
                {"aria-label": "Shop"},
                a({"href": f"{place.shop.base}/"}, f"To {place.country.name}: change"),
                a({"href": _path(place, "/cart")}, "Cart"),
            ),
        ),
        main({}, content),
        footer(
            {},
            nav(
                {"aria-label": "About"},
                a({"href": _path(place, "/terms")}, "Terms"),
                a({"href": _path(place, "/returns")}, "Returns"),
                a({"href": _path(place, "/contact")}, "Contact"),
            ),
            p({}, f"Sold and invoiced by {ENTITY.legal_name} on behalf of {name}."),
        ),
    )


def message_page(heading: str, words: str) -> Html:
    """Where there is no shop to show."""
    return _document(heading, NO_BRAND, False, main({}, h1({}, heading), p({}, words)))


def countries_page(shop: Shop, countries: tuple[Country, ...], rest: str) -> Html:
    """Where the buyer is; `rest` is the page it then sees."""
    items: list[Child] = []
    for country in countries:
        href = f"{country_path(shop.base, country.iso2)}{rest}"
        items.append(li({}, a({"href": href}, country.name)))
    name = shop.seller.display_name
    return _document(
        name,
        shop.brand,
        False,
        _banner(shop),
        header({}, span({"class": "name"}, _named(shop))),
        main(
            {},
            h1({}, "Where should we deliver?"),
            p({}, "You see prices in your currency, for delivery to your country."),
            ul({"class": "countries"}, items),
        ),
    )


# --- products ------------------------------------------------------------------------


def _price_text(shown: ShownProduct) -> str:
    """Its lowest price, `from` where its variants differ."""
    prices: list[Money] = []
    for each in shown.variants:
        if each.price is not None:
            prices.append(each.price)
    if not prices:
        return "No price yet"
    lowest = prices[0]
    differ = False
    for price in prices:  # of one country, so in one currency
        differ = differ or price.amount_minor != lowest.amount_minor
        if price.amount_minor < lowest.amount_minor:
            lowest = price
    return f"from {money_text(lowest)}" if differ else money_text(lowest)


def _picture(url: str, name: str) -> Html:
    return img({"src": url, "alt": name, "loading": "lazy"})


def _unseen(shown: ShownProduct) -> bool:
    """What keeps it from buyers beside our approval, which the whole shop waits for."""
    for each in shown.variants:
        if all(need == Need.MERCHANT_APPROVAL for need in each.needs):
            return False
    return True


def home_page(place: Place, products: tuple[ShownProduct, ...]) -> Html:
    cards: list[Child] = []
    for shown in products:
        name = main_text(shown.product.details).title
        pictures = shown.product.details.image_urls
        href = _path(place, f"/products/{product_public_id(shown.product.id)}")
        cards.append(
            li(
                {},
                a(
                    {"href": href},
                    _picture(pictures[0], "") if pictures else None,
                    span({"class": "title"}, name),
                ),
                span({}, _price_text(shown)),
                span({"class": "mark"}, "Buyers do not see this yet")
                if _unseen(shown)
                else None,
            )
        )
    content: Child = ul({"class": "products"}, cards)
    if not cards:
        content = p({}, f"Nothing is for sale to {place.country.name} at the moment.")
    return _in_shop(place, "Products", h1({}, "Products"), content)


def _bold(text: str) -> list[Child]:
    """Our own small set of marks (`mor.catalog.descriptions`): `**` around bold, and a
    `\\` before a character that stands for itself."""
    parts: list[Child] = []
    plain = ""
    bold = False
    position = 0
    while position < len(text):
        if text[position] == "\\" and position + 1 < len(text):
            plain += text[position + 1]
            position += 2
        elif text.startswith("**", position):
            parts.append(strong({}, plain) if bold else plain)
            plain = ""
            bold = not bold
            position += 2
        else:
            plain += text[position]
            position += 1
    parts.append(strong({}, plain) if bold else plain)
    return parts


def description_blocks(text: str) -> list[Child]:
    blocks: list[Child] = []
    for block in text.split("\n\n"):
        if not block.strip():
            continue
        if not block.startswith("- "):
            blocks.append(p({}, _bold(block)))
            continue
        items: list[Child] = []
        for line in block.split("\n"):
            items.append(li({}, _bold(line.removeprefix("- "))))
        blocks.append(ul({}, items))
    return blocks


def _variant_text(each: ShownVariant) -> str:
    named = " / ".join(each.variant.details.option_values) or "One size"
    price = "no price yet" if each.price is None else money_text(each.price)
    return f"{named} · {price}"


def _add_form(place: Place, shown: ShownProduct) -> Html:
    options: list[Child] = []
    for each in shown.variants:
        options.append(option({"value": str(each.variant.id)}, _variant_text(each)))
    names = " / ".join(shown.product.details.option_names) or "Which one"
    return form(
        {"method": "post", "action": _path(place, "/cart/lines")},
        label({}, span({}, names), select({"name": "variant"}, options)),
        _quantity(1, "Quantity"),
        button({"type": "submit"}, "Put in cart"),
    )


def _quantity(value: int, words: str) -> Html:
    return label(
        {},
        span({}, words),
        input_(
            {
                "type": "number",
                "name": "quantity",
                "value": str(value),
                "min": "0",
                "max": str(MOST_OF_ONE),
                "required": True,
            }
        ),
    )


def product_page(place: Place, shown: ShownProduct) -> Html:
    details = shown.product.details
    text = main_text(details)
    pictures: list[Child] = []
    for number, url in enumerate(details.image_urls):
        name = text.title if number == 0 else f"{text.title}, picture {number + 1}"
        pictures.append(_picture(url, name))
    return _in_shop(
        place,
        text.title,
        h1({}, text.title),
        div({"class": "pictures"}, pictures) if pictures else None,
        p({"class": "mark"}, "Buyers do not see this yet: our app says what it needs.")
        if _unseen(shown)
        else None,
        p({"class": "price"}, _price_text(shown)),
        p({"class": "muted"}, "Shipping, duties and taxes are shown in your cart."),
        _add_form(place, shown),
        section({}, h2({}, "About it"), description_blocks(text.description))
        if text.description.strip()
        else None,
        p({}, f"Made of: {details.material}") if details.material else None,
    )


# --- the cart ------------------------------------------------------------------------


def _why_refused(refused: LineRefusal) -> str:
    match refused:
        case Gone():
            return "This is not sold any more. Take it out to go on."
        case NotSellable():
            return "This cannot be ordered at the moment. Take it out to go on."
        case TooFew(stock=stock):
            return f"Only {stock} left. Order fewer to go on."


def _line(place: Place, cart: ShownCart, item: CartItem) -> Html:
    offer = cart.offers.get(item.variant_id)
    name = "A product that is gone" if offer is None else line_name(offer)
    refused = cart.refused.get(item.variant_id)
    variant = input_(
        {"type": "hidden", "name": "variant", "value": str(item.variant_id)}
    )
    action = {"method": "post", "action": _path(place, "/cart/lines")}
    return li(
        {},
        strong({}, name),
        None
        if refused is None
        else p({"class": "error", "role": "alert"}, _why_refused(refused)),
        None
        if offer is None
        else form(
            action,
            variant,
            _quantity(item.quantity, f"Quantity of {name}"),
            button({"type": "submit", "class": "secondary"}, "Change"),
        ),
        form(
            action,
            variant,
            input_({"type": "hidden", "name": "quantity", "value": "0"}),
            button(
                {
                    "type": "submit",
                    "class": "secondary",
                    "aria-label": f"Take {name} out",
                },
                "Take out",
            ),
        ),
    )


def _sum(parts: tuple[Part, ...], groups: tuple[PartGroup, ...]) -> int:
    total = 0
    for part in parts:
        if group_of(part.kind) in groups:
            total += part.amount.amount_minor
    return total


def _estimate(place: Place, quote: Quote) -> Html:
    cheapest = quote.options[0]
    lines = (
        ("Items", Money(_sum(quote.goods, ("goods", "fees")), quote.currency)),
        ("Shipping", Money(_sum(cheapest.parts, ("shipping",)), quote.currency)),
        (
            "Duties and taxes",
            Money(_sum(cheapest.parts, ("duties_and_taxes",)), quote.currency),
        ),
    )
    rows: list[Child] = []
    for name, amount in lines:
        rows.append(tr({}, th({}, name), td({"class": "amount"}, money_text(amount))))
    rows.append(
        tr(
            {"class": "total"},
            th({}, "Estimated total"),
            td({"class": "amount"}, money_text(cheapest.total)),
        )
    )
    return section(
        {},
        h2({}, f"Delivered to {place.country.name}"),
        table({}, tbody({}, rows)),
        p(
            {"class": "muted"},
            f"With {cheapest.service_name}, the cheapest way. Your address at checkout"
            " decides the final price, before you pay.",
        ),
    )


def _whole(place: Place, cart: ShownCart, said: Said | None) -> Child:
    match cart.whole:
        case Quote():
            return _estimate(place, cart.whole)
        case Refusal():
            return p(
                {"class": "notice", "role": "alert"},
                f"We cannot deliver this cart to {place.country.name} yet.",
            )
        case NoBoxFits():
            return p(
                {"class": "notice", "role": "alert"},
                "This is too much for one parcel: order fewer items.",
            )
        case NoTotal():
            return None
        case InputsMissing():
            if new_asks(cart.whole) == 0:
                return p(
                    {"class": "waiting", "role": "status"},
                    "Working out shipping, duties and taxes…",
                )
            if said == "at_checkout":
                return p({}, AT_CHECKOUT)
            return form(
                {"method": "post", "action": _path(place, "/cart/total")},
                button({"type": "submit", "class": "secondary"}, "Work out the total"),
            )


def _can_check_out(cart: ShownCart) -> bool:
    match cart.whole:
        case Quote() | InputsMissing():
            return True
        case Refusal() | NoBoxFits() | NoTotal():
            return False


def cart_page(
    place: Place, cart: Cart | None, shown: ShownCart, said: Said | None, notice: str
) -> Html:
    heading = h1({}, "Your cart")
    alert = p({"class": "notice", "role": "alert"}, notice) if notice else None
    back = p({}, a({"href": _path(place)}, "Go on shopping"))
    if cart is None or not cart.items:
        return _in_shop(
            place, "Your cart", heading, alert, p({}, "Your cart is empty."), back
        )
    lines: list[Child] = []
    for item in cart.items:
        lines.append(_line(place, shown, item))
    checkout: Child = None
    if place.shop.selling and _can_check_out(shown):
        checkout = form(
            {"method": "post", "action": _path(place, "/cart/checkout")},
            button({"type": "submit"}, "Go to checkout"),
        )
    waits = isinstance(shown.whole, InputsMissing) and new_asks(shown.whole) == 0
    return _in_shop(
        place,
        "Your cart",
        heading,
        alert,
        ul({"class": "lines"}, lines),
        _whole(place, shown, said),
        checkout,
        back,
        again=waits,
    )


# --- terms, returns, contact ---------------------------------------------------------


def _terms(place: Place) -> list[Child]:
    name = place.shop.seller.display_name
    return [
        p(
            {},
            f"You buy from {ENTITY.legal_name}, {ENTITY.address}. We sell the goods of"
            f" {name}, take your payment, send your invoice and see to refunds.",
        ),
        p(
            {},
            "The price at checkout includes shipping, duties and taxes. Nothing more is"
            " due on delivery.",
        ),
        p(
            {},
            "An amount in your cart is an estimate. The price at checkout, for your"
            " address, is the one that counts.",
        ),
    ]


def _returns(place: Place, window: ReturnWindow | None) -> list[Child]:
    if window is None:
        words = "Your order page says until when you can return an order."
    else:
        words = (
            f"You can return an order to {place.country.name} within {window.days} days"
            " after the day it was delivered."
        )
    return [
        p({}, words),
        p(
            {},
            "Your order page, which you see once you have paid, is where you ask for"
            " it, and where you tell us that something arrived damaged or wrong.",
        ),
    ]


def _contact(place: Place) -> list[Child]:
    seller = place.shop.seller
    about: Child = p({}, f"About the goods or a delivery: {seller.display_name}.")
    if seller.support_email is not None:
        about = p(
            {},
            f"About the goods or a delivery: {seller.display_name}, ",
            a({"href": f"mailto:{seller.support_email}"}, seller.support_email),
            ".",
        )
    return [
        about,
        p(
            {},
            f"About a payment or an invoice: {ENTITY.legal_name},"
            f" {ENTITY.support_email}.",
        ),
    ]


def info_page(place: Place, page: InfoPage, window: ReturnWindow | None) -> Html:
    match page:
        case "terms":
            return _in_shop(place, "Terms", h1({}, "Terms"), _terms(place))
        case "returns":
            return _in_shop(
                place, "Returns", h1({}, "Returns"), _returns(place, window)
            )
        case "contact":
            return _in_shop(place, "Contact", h1({}, "Contact"), _contact(place))

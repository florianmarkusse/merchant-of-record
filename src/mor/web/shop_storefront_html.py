"""What a merchant sees of its storefront in its shop's admin (docs/design-storefront.md
§6, §8): whether it is live and its settings, and how to share it. The handlers are in
`mor.web.shop_storefront`."""

from dataclasses import dataclass

from html_builder import (
    Child,
    Html,
    a,
    button,
    div,
    form,
    h2,
    hidden,
    input_,
    label,
    li,
    ol,
    p,
    section,
    strong,
    td,
    tr,
)
from starlette.responses import Response

from mor.catalog.needs import needs_of
from mor.catalog.records import Product, main_text
from mor.catalog.seller_catalog import chosen_category
from mor.ids import CountryCode
from mor.merchants.records import KybState
from mor.public_ids import product_public_id
from mor.shops import registry
from mor.shops.records import ShopPlatform
from mor.storefront.records import Storefront, StorefrontState
from mor.storefront.settings import LiveBlocker
from mor.web.abroad_html import country_names
from mor.web.shop_html import (
    View,
    base_in,
    field,
    framed,
    is_chosen,
    text_in,
    text_input,
    typed_in,
)
from mor.web.staff_layout import grid


@dataclass(frozen=True, kw_only=True)
class Stand:
    view: View
    storefront: Storefront
    origin: str
    blocker: LiveBlocker | None
    name_settled: bool  # we approved it


# --- the storefront ------------------------------------------------------------------


def _state_text(state: StorefrontState) -> str:
    match state:
        case StorefrontState.PREVIEW:
            return "Not live yet: only your private link below opens it."
        case StorefrontState.LIVE:
            return "Live: buyers abroad can order there."
        case StorefrontState.PAUSED:
            return "Paused: buyers can look around, and nobody can start an order."
        case StorefrontState.CLOSED:
            return "Closed. Open the app again from your shop's admin."


def _blocker_text(blocker: LiveBlocker) -> str:
    match blocker:
        case "closed":
            return "It cannot go live while your shop does not have our app."
        case "example":
            return "It is our example, which never goes live."
        case "no_emails":
            return "It cannot go live yet: we cannot email you about new orders yet."
        case "not_approved":
            return (
                "It can go live once we have approved your business. We contact you"
                " for that: there is nothing to do here."
            )


def _move_form(stand: Stand, move: str, words: str) -> Html:
    return form(
        {"method": "post", "action": f"{base_in(stand.view)}/storefront/state"},
        hidden("move", move),
        button({"type": "submit"}, words),
    )


def _opening(stand: Stand) -> Child:
    """The step it can take now, or why it cannot."""
    match stand.storefront.state:
        case StorefrontState.LIVE:
            return _move_form(stand, "pause", "Pause it")
        case StorefrontState.PREVIEW | StorefrontState.PAUSED | StorefrontState.CLOSED:
            if stand.blocker is not None:
                return p({}, _blocker_text(stand.blocker))
            return _move_form(stand, "go_live", "Go live")


def _is_open(stand: Stand) -> bool:
    """Whether its plain address opens for buyers."""
    match stand.storefront.state:
        case StorefrontState.LIVE | StorefrontState.PAUSED:
            return True
        case StorefrontState.PREVIEW | StorefrontState.CLOSED:
            return False


def _look(stand: Stand) -> Child:
    if _is_open(stand):
        return p(
            {},
            "Its address: ",
            a({"href": stand.origin, "target": "_blank"}, stand.origin),
        )
    private = f"{stand.origin}/preview/{stand.storefront.preview_token}/"
    return [
        p({}, a({"href": private, "target": "_blank"}, "Look at your storefront")),
        p(
            {"class": "muted"},
            "This link is private: whoever has it sees your products there, also those"
            " that are not ready to sell. Its address for buyers will be"
            f" {stand.origin}.",
        ),
    ]


def _name(stand: Stand) -> Child:
    name = stand.view.visitor.seller.display_name
    if stand.name_settled:
        return p(
            {},
            strong({}, name),
            ". We approved your business under this name, so only we can change it.",
        )
    typed = typed_in(stand.view, "storefront/name")
    return form(
        {"method": "post", "action": f"{base_in(stand.view)}/storefront/name"},
        field(
            "The name buyers see",
            text_input("name", value=text_in(typed, "name", name), required=True),
            "You can change it until we approve your business.",
        ),
        button({"type": "submit"}, "Save the name"),
    )


def _email_form(stand: Stand) -> Html:
    typed = typed_in(stand.view, "storefront/email")
    stored = stand.view.visitor.seller.support_email or ""
    return form(
        {"method": "post", "action": f"{base_in(stand.view)}/storefront/email"},
        field(
            "Support email",
            input_(
                {
                    "type": "email",
                    "name": "email",
                    "maxlength": 254,
                    "value": text_in(typed, "email", stored),
                }
            ),
            "Buyers see it, for questions about your goods or a delivery.",
        ),
        button({"type": "submit"}, "Save the email"),
    )


def _marketplace_form(stand: Stand) -> Html:
    typed = typed_in(stand.view, "storefront/marketplace")
    listed = stand.storefront.marketplace_listed
    return form(
        {"method": "post", "action": f"{base_in(stand.view)}/storefront/marketplace"},
        label(
            {"class": "choice"},
            input_(
                {
                    "type": "checkbox",
                    "name": "listed",
                    "value": "yes",
                    "checked": is_chosen(typed, "listed", "yes", stored=listed),
                }
            ),
            "Also show my products there, once it opens",
        ),
        button({"type": "submit"}, "Save the choice"),
    )


def _brand_text(view: View) -> str:
    shop = view.visitor.shop
    if shop is None or not registry.reads_brand(shop.app):
        return "Your storefront shows your name: we have no logo or color of yours."
    return (
        "Your storefront takes both from the brand settings of your shop, and looks"
        " there every night. Without a logo it shows your name."
    )


def storefront_page(stand: Stand) -> Response:
    suspended = stand.view.visitor.seller.kyb_state == KybState.SUSPENDED
    return framed(
        stand.view,
        "Storefront",
        "storefront",
        p(
            {"class": "notice warn"},
            "We have suspended your business, so buyers cannot pay at the moment.",
        )
        if suspended
        else None,
        p(
            {},
            "Your international shop, which we host. Buyers abroad order there from"
            " us, and your own shop stays as it is.",
        ),
        section(
            {},
            h2({}, "Is it open?"),
            p({}, _state_text(stand.storefront.state)),
            _opening(stand),
            _look(stand),
        ),
        section({}, h2({}, "Name"), _name(stand)),
        section(
            {},
            h2({}, "Logo and color"),
            p({}, _brand_text(stand.view)),
        ),
        section({}, h2({}, "Contact"), _email_form(stand)),
        section(
            {},
            h2({}, "Our shared marketplace"),
            p(
                {},
                "We plan one place where buyers find the products of many shops. It is"
                " not there yet.",
            ),
            _marketplace_form(stand),
        ),
    )


# --- sharing it ----------------------------------------------------------------------


def _to_copy(name: str, text: str) -> Html:
    """The app's script selects it whole as it gets the focus."""
    return input_({"type": "text", "readonly": True, "aria-label": name, "value": text})


def _copy_field(name: str, text: str, hint: str | None = None) -> Html:
    return field(name, input_({"type": "text", "readonly": True, "value": text}), hint)


def _can_be_sold(view: View, product: Product) -> bool:
    chosen = chosen_category(view.catalog, product)
    for variant in product.variants:
        if not needs_of(view.catalog.facts, product, variant, chosen):
            return True
    return False


def _product_links(stand: Stand) -> Child:
    rows: list[Child] = []
    for product in stand.view.catalog.products:
        if _can_be_sold(stand.view, product):
            title = main_text(product.details).title
            address = f"{stand.origin}/products/{product_public_id(product.id)}"
            rows.append(
                tr(
                    {},
                    td({}, title),
                    td({"class": "words"}, _to_copy(f"Link to {title}", address)),
                )
            )
    if not rows:
        return p({"class": "muted"}, "No product is ready to sell yet.")
    return grid(("Product", "Its link"), rows)


def _country_links(stand: Stand, countries: tuple[CountryCode, ...]) -> Child:
    if not countries:
        return p({"class": "muted"}, "There are none at the moment.")
    names = country_names(stand.view.market)
    rows: list[Child] = []
    for country in countries:
        name = names.get(country, str(country))
        address = f"{stand.origin}/?country={country}"
        rows.append(
            tr(
                {},
                td({}, name),
                td({"class": "words"}, _to_copy(f"Link for {name}", address)),
            )
        )
    return grid(("Country", "Its link"), rows)


def _steps(*steps: str) -> Html:
    items: list[Child] = []
    for step in steps:
        items.append(li({}, step))
    return ol({}, items)


def _in_the_shop(stand: Stand) -> Child:
    """Where to put the link there. Shopify's steps are its help center's (read
    27-Dec-2026); the others' menus differ with their theme and version."""
    shop = stand.view.visitor.shop
    if shop is None:
        return None
    match shop.app.platform:
        case ShopPlatform.FAKE | ShopPlatform.SHOPIFY:
            return _in_shopify(stand)
        case ShopPlatform.BIGCOMMERCE | ShopPlatform.MAGENTO | ShopPlatform.WOOCOMMERCE:
            return section(
                {},
                h2({}, "A menu or a notice in your shop"),
                div(
                    {"class": "rows"},
                    _copy_field("Label", "International store"),
                    _copy_field("Link", stand.origin),
                ),
                p(
                    {},
                    "Add an item with this label and link to your shop's header or"
                    " footer menu, or put the link in a notice on top of its pages.",
                ),
            )


def _in_shopify(stand: Stand) -> Child:
    return [
        section(
            {},
            h2({}, "Announcement bar, in Shopify"),
            div(
                {"class": "rows"},
                _copy_field(
                    "Text", "Ordering from abroad? Visit our international store"
                ),
                _copy_field("Link", stand.origin),
            ),
            _steps(
                "In your Shopify admin, go to Online Store, then Themes, and click"
                " Edit theme.",
                "In the header area, open Announcement bar and add an announcement.",
                "Paste the text and the link, and save.",
            ),
            p(
                {"class": "muted"},
                "Not every theme has an announcement bar. A menu works in all of them.",
            ),
        ),
        section(
            {},
            h2({}, "Header or footer menu, in Shopify"),
            div(
                {"class": "rows"},
                _copy_field("Label", "International store"),
                _copy_field("Link", stand.origin),
            ),
            _steps(
                "In your Shopify admin, go to Content, then Menus.",
                "Choose the main menu or the footer menu, and click Add menu item.",
                "Paste the label and the link, and save.",
            ),
        ),
    ]


def share_page(stand: Stand, countries: tuple[CountryCode, ...]) -> Response:
    closed: Child = None
    if not _is_open(stand):
        closed = p(
            {"class": "notice warn"},
            "Your storefront is not live, so these links do not open for buyers yet. ",
            a({"href": f"{base_in(stand.view)}/storefront"}, "See what it waits for"),
        )
    return framed(
        stand.view,
        "Share your international store",
        "share",
        closed,
        p(
            {},
            "Buyers find your storefront by a link that you place yourself. We change"
            " nothing in your shop.",
        ),
        section(
            {},
            h2({}, "Your address"),
            div({"class": "rows"}, _copy_field("Your storefront", stand.origin)),
        ),
        _in_the_shop(stand),
        section(
            {},
            h2({}, "Instagram, TikTok and other profiles"),
            div(
                {"class": "rows"},
                _copy_field(
                    "Text for your bio",
                    f"Ordering from abroad? {stand.origin.partition('://')[2]}",
                ),
            ),
            _steps(
                "Open your profile in the app and choose to edit it.",
                "Add your address where it asks for a link or a website.",
                "Say in a post or a story that you now sell abroad, with the link.",
            ),
            p(
                {"class": "muted"},
                "TikTok lets only some accounts add a link. Put the address in the"
                " text of your bio if yours cannot.",
            ),
        ),
        section(
            {},
            h2({}, "For one country"),
            p(
                {},
                "These open with the country chosen, for an advertisement there. Add"
                " ?country= and its code to a product's link for the same.",
            ),
            _country_links(stand, countries),
        ),
        section({}, h2({}, "For one product"), _product_links(stand)),
    )

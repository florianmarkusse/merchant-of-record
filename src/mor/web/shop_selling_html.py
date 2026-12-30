"""What a merchant sees of selling in its own shop (docs/design-in-shop.md §2). The
handlers are in `mor.web.shop_selling`."""

from html_builder import Child, Html, button, code, div, form, hidden, p, strong
from starlette.responses import Response

from mor.extension.keys import KeyStanding, NewKey
from mor.storefront.settings import SellingBlocker
from mor.web.shop_html import View, base_in, framed


CHANGED_SINCE = (
    "Nothing changed: the key was made or taken away since you opened this page. If you"
    " did not copy the newest one, make another."
)


def _waits_for(blocker: SellingBlocker) -> str:
    match blocker:
        case "no_emails":
            return "We cannot email you about orders yet, so no buyer can order so far."
        case "not_approved":
            return "We still have to approve your shop. Until then no buyer can order."


def _step(view: View, standing: KeyStanding, step: str, words: str) -> Html:
    return form(
        {"method": "post", "action": f"{base_in(view)}/selling/{step}"},
        hidden("number", str(standing.number)),
        button({"type": "submit", "class": None if step == "key" else "quiet"}, words),
    )


def _as_it_stands(view: View, standing: KeyStanding) -> list[Child]:
    if not standing.has_key:
        return [
            p({}, "Your shop has no key yet, so buyers abroad cannot order in it."),
            _step(view, standing, "key", "Make a key"),
        ]
    return [
        p({}, "Your shop has a key, and buyers abroad can go from its cart to us."),
        p(
            {"class": "muted"},
            "If you lost the key, make a new one. The old one stops working at once, so"
            " put the new one in your shop right away.",
        ),
        _step(view, standing, "key", "Make a new key"),
        _step(view, standing, "remove", "Stop selling in my shop"),
    ]


def selling_page(
    view: View,
    standing: KeyStanding,
    blocker: SellingBlocker | None,
    new_key: NewKey | None,
) -> Response:
    """`new_key`: made by this request, and shown this once."""
    shown: Child = None
    if new_key is not None:
        shown = div(
            {"class": "notice info"},
            p({}, strong({}, "Your new key.")),
            p({}, code({}, new_key.shown)),
            p(
                {},
                "Copy it into our extension in your shop now: we do not show it again.",
            ),
        )
    waits: Child = None
    if blocker is not None:
        waits = p({"class": "notice warn"}, _waits_for(blocker))
    return framed(
        view,
        "Sell in your shop",
        "selling",
        p(
            {},
            "Buyers abroad can fill the cart of your own shop and pay with us. Buyers"
            " at home notice nothing, and pay as they do now.",
        ),
        waits,
        shown,
        _as_it_stands(view, standing),
        div(
            {"class": "notice info"},
            p(
                {},
                "Your pages keep your own prices. At our checkout a buyer sees ours,"
                " with our fees in it, and shipping, duties and taxes. Your shop's"
                " coupons and gift cards do not count there.",
            ),
            p(
                {},
                "This is apart from the storefront we host for you: pausing that one"
                " changes nothing here.",
            ),
        ),
    )

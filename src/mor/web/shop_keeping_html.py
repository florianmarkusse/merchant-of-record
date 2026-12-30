"""What a merchant sees of where its shop's orders are kept (docs/design-in-shop.md §4):
its three choices, of which a platform may offer two, and the key that they need. The
handlers are in `mor.web.shop_keeping`."""

from html_builder import (
    Child,
    Html,
    button,
    div,
    fieldset,
    form,
    input_,
    label,
    legend,
    p,
    span,
    strong,
)
from starlette.responses import Response

from mor.order_copies.records import Keeping
from mor.order_copies.settings import KeepingBlocker, KeptNow, keepings_of
from mor.shops.records import ShopApp
from mor.web.shop_html import View, base_in, field, framed, is_chosen, typed_in


LONGEST_KEY = 1000


def blocker_text(blocker: KeepingBlocker) -> str:
    match blocker:
        case KeepingBlocker.NOT_INSTALLED:
            return "Not saved: your shop does not have our app any more."
        case KeepingBlocker.TAKES_NO_ORDERS:
            return "Not saved: we cannot put orders in a shop like yours."
        case KeepingBlocker.TAKES_NO_STOCK:
            return (
                "Not saved: a shop like yours does not take the goods of our orders off"
                " its stock."
            )
        case KeepingBlocker.NO_KEY:
            return "Not saved: give us a key of your shop that may write orders."


def _words(keeping: Keeping) -> str:
    match keeping:
        case Keeping.OURS_ALONE:
            return "Only here"
        case Keeping.ONCE_CONFIRMED:
            return "In your shop too, and you confirm each order here"
        case Keeping.ONCE_TAKEN:
            return (
                "In your shop too, and we book the label once your shop took the goods"
            )


def _hint(keeping: Keeping, *, shop_takes: bool) -> str:
    match keeping:
        case Keeping.OURS_ALONE:
            return "You confirm each order here, and take what it sold off your stock."
        case Keeping.ONCE_CONFIRMED:
            if shop_takes:
                return "Your shop takes the goods off its stock as the order comes in."
            return "You take what it sold off the stock in your shop yourself."
        case Keeping.ONCE_TAKEN:
            return (
                "Nothing waits for you, unless your shop has too few left. Choose it"
                " only if the stock in your shop is right: if you cannot send an order,"
                " you cancel it, bear your price and our fees, and correct its count."
            )


def _choices(view: View, app: ShopApp, now: KeptNow) -> Html:
    typed = typed_in(view, "keeping")
    offered = keepings_of(app)
    choices: list[Child] = []
    for keeping in offered:
        choices.append(
            label(
                {"class": "choice"},
                input_(
                    {
                        "type": "radio",
                        "name": "keeping",
                        "value": keeping.value,
                        "required": True,
                        "checked": is_chosen(
                            typed,
                            "keeping",
                            keeping.value,
                            stored=keeping == now.keeping,
                        ),
                    }
                ),
                span(
                    {},
                    _words(keeping),
                    ". ",
                    span(
                        {"class": "muted"},
                        _hint(keeping, shop_takes=Keeping.ONCE_TAKEN in offered),
                    ),
                ),
            )
        )
    return fieldset({}, legend({}, "Where the orders of our storefront are"), choices)


def keeping_page(view: View, now: KeptNow) -> Response:
    """The key typed into a form that is refused is not shown again."""
    shop = view.visitor.shop
    assert shop is not None, "its handler refused a merchant without one"
    lost_key: Child = None
    if now.keeping != Keeping.OURS_ALONE and not now.has_key:
        lost_key = p(
            {"class": "notice bad"},
            "No order goes to your shop at the moment: we have no key of it since our"
            " app was removed. Give us a new one.",
        )
    hint = "We have one. Leave this empty to keep it." if now.has_key else None
    return framed(
        view,
        "Orders in your shop",
        "keeping",
        p(
            {},
            "We can keep a copy of each order of our storefront in your shop. The order"
            " here is the one that counts: refunds, returns and labels are here alone.",
        ),
        lost_key,
        form(
            {"method": "post", "action": f"{base_in(view)}/keeping"},
            _choices(view, shop.app, now),
            field(
                "A key of your shop that may write orders",
                input_(
                    {
                        "type": "password",
                        "name": "write_key",
                        "maxlength": LONGEST_KEY,
                        "autocomplete": "off",
                    }
                ),
                hint,
            ),
            button({"type": "submit"}, "Save"),
        ),
        div(
            {"class": "notice info"},
            p(
                {},
                strong({}, "What your shop gets."),
                " Each order has the buyer's name and delivery address, and what you"
                " are paid for it. We keep the buyer's email and phone here, as your"
                " shop would write to them too.",
            ),
            p(
                {},
                "What you set apart for us under How many we sell never waits, and your"
                " shop takes none of it off: you did so already.",
            ),
        ),
    )

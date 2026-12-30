"""What a merchant sees of its storefront's orders (docs/design-storefront.md §7): those
that wait for its word, what is held back, and the newest others with their labels. The
handlers are in `mor.web.shop_orders`."""

from conventions_core.dates import nato_minute
from html_builder import (
    Child,
    Html,
    a,
    button,
    div,
    form,
    h2,
    hidden,
    li,
    p,
    section,
    strong,
    td,
    tr,
    ul,
)
from starlette.responses import Response

from mor.catalog.records import main_text
from mor.money.amount import Money
from mor.order_copies.flow import Retry, ways_to_ask
from mor.order_copies.records import Keeping, OrderCopy, OrderCopyState
from mor.order_copies.settings import keepings_of
from mor.orders.records import ConfirmationState
from mor.orders.review import OrderStanding, SoldUnits, StockDuty, StorefrontOrder
from mor.public_ids import order_public_id
from mor.shipments.records import BookingState, CancellationState, TrackingStatus
from mor.web.shop_html import (
    View,
    base_in,
    framed,
    one_button,
)
from mor.web.staff_layout import grid, money_text


MOST_ORDERS = 50


def _paid_out(lines: tuple[SoldUnits, ...]) -> str:
    """What the merchant is paid: exactly its prices, by currency."""
    sums: dict[str, Money] = {}
    for line in lines:
        price = line.price
        amount = price.amount_minor * line.quantity
        before = sums.get(price.currency.value)
        if before is not None:
            amount += before.amount_minor
        sums[price.currency.value] = Money(amount, price.currency)
    texts: list[str] = []
    for total in sums.values():
        texts.append(money_text(total))
    return " + ".join(texts)


def _duty_waiting(duty: StockDuty) -> str | None:
    """Before the merchant's word. None: the page says it for all."""
    match duty:
        case StockDuty.TAKE_OFF | StockDuty.UNKNOWN:
            return None
        case StockDuty.BEING_ASKED:
            return "We are asking your shop to take these off its stock."
        case StockDuty.TAKEN:
            return "Your shop took these off its stock already."
        case StockDuty.CORRECT_COUNT:
            return (
                "Your shop counts too few of these. If you do have them, confirm the"
                " order, and correct the count in your shop."
            )


def _duty_to_send(duty: StockDuty) -> str:
    match duty:
        case StockDuty.TAKE_OFF:
            return "Take these off the stock in your shop."
        case StockDuty.BEING_ASKED:
            return "Your shop takes these off its stock itself: leave its count alone."
        case StockDuty.UNKNOWN:
            return (
                "Take these off the stock in your shop only if it does not have this"
                " order: with it, they are off already."
            )
        case StockDuty.TAKEN:
            return "Your shop took these off its stock itself."
        case StockDuty.CORRECT_COUNT:
            return (
                "Your shop counted too few of these, and took none off: correct the"
                " count in your shop."
            )


def _items(order: StorefrontOrder) -> Html:
    """With what to do about the stock of each, until its parcel is on its way."""
    standing = order.standing
    waits = standing.confirmation == ConfirmationState.AWAITING_MERCHANT
    to_send = (
        standing.confirmation in (None, ConfirmationState.CONFIRMED)
        and standing.booking_state
        not in (BookingState.CANCELLING, BookingState.CANCELLED)
        and standing.tracking_status in (None, TrackingStatus.NONE)
    )
    items: list[Child] = []
    for line in order.lines:
        note: str | None = None
        if line.duty is not None and waits:
            note = _duty_waiting(line.duty)
        elif line.duty is not None and to_send:
            note = _duty_to_send(line.duty)
        items.append(
            li(
                {},
                f"{line.quantity} × {line.name}, SKU {line.merchant_sku}",
                p({"class": "muted"}, note) if note else None,
            )
        )
    return ul({}, items)


def _copy_text(copy: OrderCopy) -> str | None:
    """None: there is nothing to say of it."""
    match copy.state:
        case OrderCopyState.ASKED | OrderCopyState.DEDUPLICATING:
            return "We are putting it in your shop too."
        case OrderCopyState.MADE:
            return f"In your shop it is order {copy.shop_order_id}."
        case OrderCopyState.NOT_TAKEN:
            return "It is not in your shop yet: we put it there once you confirm it."
        case OrderCopyState.FAILED:
            refused = f"It is not in your shop, which refused it: {copy.detail}."
            if copy.takes_stock:
                return (
                    f"{refused} Try again before you take its goods off by hand, or"
                    " they come off twice."
                )
            return refused
        case OrderCopyState.NEEDS_PERSON if copy.made_number is not None:
            return (
                f"It is not sent, and still order {copy.shop_order_id} in your shop"
                f" ({copy.detail}): cancel it there."
            )
        case OrderCopyState.NEEDS_PERSON:
            return (
                f"We do not know whether it is in your shop ({copy.detail}): look for"
                " its number there."
            )
        case OrderCopyState.CANCELLING:
            return "We are cancelling it in your shop."
        case OrderCopyState.CANCELLED:
            return "It is cancelled in your shop."
        case OrderCopyState.NOT_WANTED:
            return None


def _way_words(copy: OrderCopy, way: Retry) -> str:
    match way:
        case "look":
            if copy.made_number is not None:
                return "Try to cancel it again"
            return "Look in my shop again"
        case "make":
            if copy.state == OrderCopyState.FAILED:
                return "Try again"
            return "My shop does not have it: put it there"


def _copies(view: View, order: StorefrontOrder) -> list[Child]:
    number = order_public_id(order.standing.order_id)
    shown: list[Child] = []
    for copy in order.copies:
        text = _copy_text(copy)
        if text is None:
            continue
        shown.append(p({"class": "muted"}, text))
        for way in ways_to_ask(copy):
            words = _way_words(copy, way)
            shown.append(
                one_button(
                    f"{base_in(view)}/orders/{number}/copy",
                    words,
                    f"{words}: order {number}",
                    [hidden("copy", str(copy.id)), hidden("how", way)],
                )
            )
    return shown


def _waiting(view: View, order: StorefrontOrder) -> Html:
    standing = order.standing
    number = order_public_id(standing.order_id)
    assert standing.confirm_by is not None, number  # it waits
    return section(
        {"class": "notice warn"},
        h2({}, f"Order {number}"),
        p(
            {},
            f"Paid {nato_minute(standing.paid_at)}. You are paid ",
            strong({}, _paid_out(order.lines)),
            ".",
        ),
        _items(order),
        _copies(view, order),
        p(
            {},
            "Answer before ",
            strong({}, nato_minute(standing.confirm_by)),
            ". After that we refund the buyer, and you bear our fees.",
        ),
        form(
            {"method": "post", "action": f"{base_in(view)}/orders/{number}/answer"},
            button(
                {"type": "submit", "name": "answer", "value": "confirm"},
                "Confirm stock & get label",
            ),
            button(
                {
                    "type": "submit",
                    "class": "quiet",
                    "name": "answer",
                    "value": "out_of_stock",
                },
                "Out of stock: refund buyer",
            ),
        ),
    )


def _stands(standing: OrderStanding) -> str:
    match standing.confirmation:
        case ConfirmationState.OUT_OF_STOCK:
            return "Out of stock: refunded"
        case ConfirmationState.TIMED_OUT:
            return "Not answered in time: refunded"
        case ConfirmationState.CANCELLED:
            return "Cancelled before you confirmed: refunded"
        case ConfirmationState.AWAITING_MERCHANT:
            return "Waits for you"
        case ConfirmationState.CONFIRMED | None:
            pass
    match standing.booking_state:
        case None | BookingState.BOOKING | BookingState.DEDUPLICATING:
            return "We are booking its label"
        case BookingState.LABEL_FAILED | BookingState.NEEDS_PERSON:
            return "Its label takes longer: we are looking into it"
        case BookingState.CANCELLING:
            return "Being cancelled"
        case BookingState.CANCELLED:
            return "Cancelled: refunded"
        case BookingState.LABELLED:
            pass
    match standing.tracking_status:
        case None | TrackingStatus.NONE:
            return "Ready to send"
        case TrackingStatus.PICKED_UP | TrackingStatus.IN_TRANSIT:
            return "On its way"
        case TrackingStatus.HELD_AT_CUSTOMS:
            return "Held at customs"
        case TrackingStatus.DELIVERED:
            return "Delivered"
        case TrackingStatus.RETURNING:
            return "On its way back"
        case TrackingStatus.RETURNED:
            return "Returned"
        case TrackingStatus.LOST:
            return "Lost by the carrier"
        case TrackingStatus.DESTROYED:
            return "Destroyed by the carrier"


def _may_cancel(standing: OrderStanding) -> bool:
    """`mor.orders.confirming.cancel_order` decides again."""
    return (
        standing.booking_state is not None
        and standing.cancellation is None
        and standing.tracking_status == TrackingStatus.NONE
    )


def _order_row(view: View, order: StorefrontOrder) -> Html:
    standing = order.standing
    number = order_public_id(standing.order_id)
    base = f"{base_in(view)}/orders/{number}"
    label: Child = None
    if standing.booking_state == BookingState.LABELLED:
        label = a(
            {
                "href": f"{base}/label",
                "download": f"label-{number}",
                "aria-label": f"Get the label of order {number}",
            },
            "Get label",
        )
    cancel: Child = None
    if _may_cancel(standing):
        cancel = one_button(
            f"{base}/cancel",
            "Cancel and refund",
            f"Cancel order {number} and refund its buyer",
        )
    refunded = (
        standing.confirmation not in (None, ConfirmationState.CONFIRMED)
        or standing.booking_state == BookingState.CANCELLED
    )
    too_late: Child = None
    if standing.cancellation == CancellationState.TOO_LATE:
        too_late = p({"class": "muted"}, "Too late to cancel: the carrier has it.")
    return tr(
        {},
        td(
            {"class": "words"},
            f"{number}, paid {nato_minute(standing.paid_at)}",
            _items(order),
        ),
        td({"class": "num"}, "Nothing" if refunded else _paid_out(order.lines)),
        td(
            {"class": "words"},
            div(
                {"class": "rows"},
                p({}, _stands(standing)),
                too_late,
                label,
                cancel,
                _copies(view, order),
            ),
        ),
    )


def _held_back(view: View) -> Html | None:
    rows: list[Child] = []
    for product in view.catalog.products:
        for variant in product.variants:
            supply = view.catalog.facts.supplies.get(variant.id)
            if supply is None or not supply.held_back:
                continue
            title = main_text(product.details).title
            options = " / ".join(variant.details.option_values)
            name = f"{title} ({options})" if options else title
            there_are = supply.there_are
            rows.append(
                tr(
                    {},
                    td({}, name),
                    td({"class": "num"}, "no count")
                    if there_are is None
                    else td({"class": "num"}, str(there_are)),
                    td(
                        {},
                        one_button(
                            f"{base_in(view)}/orders/sell-again",
                            "I have it: sell it again",
                            f"I have {name}: sell it again",
                            hidden("variant", str(variant.id)),
                        ),
                    ),
                )
            )
    if not rows:
        return None
    return section(
        {},
        h2({}, "Correct the stock in your shop"),
        p(
            {},
            "You told us that an order with these was out of stock, so we do not sell"
            " them. We do again once your shop's stock of them changes.",
        ),
        grid(("Variant", "Your shop says", "Is it there after all?"), rows),
    )


def _ways_not_to_wait(view: View) -> Html | None:
    shop = view.visitor.shop
    if shop is None:
        return None
    by_shop: list[Child] = []
    if Keeping.ONCE_TAKEN in keepings_of(shop.app):
        by_shop = [
            " Or ",
            a({"href": f"{base_in(view)}/keeping"}, "let your shop take the goods off"),
            " for each order, and we book the label once it did.",
        ]
    return p(
        {},
        "Rather not confirm each one? ",
        a({"href": f"{base_in(view)}/quantities"}, "Set how many we may sell"),
        " and keep those apart: we book the label as soon as a buyer pays.",
        by_shop,
    )


def orders_page(
    view: View,
    waiting: tuple[StorefrontOrder, ...],
    others: tuple[StorefrontOrder, ...],
) -> Response:
    asked: list[Child] = []
    for order in waiting:
        asked.append(_waiting(view, order))
    if not asked:
        asked.append(p({"class": "muted"}, "No order waits for you."))
    rows: list[Child] = []
    for order in others:
        rows.append(_order_row(view, order))
    listed: Child = p({"class": "muted"}, "There are no other orders yet.")
    if rows:
        listed = grid(("Order", "You are paid", "How it stands"), rows)
    return framed(
        view,
        "Orders",
        "orders",
        p(
            {},
            "An order waits here for your word when it sells from your shop's stock."
            " Once you confirm it, take what it sold off the stock in your shop, unless"
            " the order says that your shop does.",
        ),
        _ways_not_to_wait(view),
        asked,
        _held_back(view),
        section(
            {},
            h2({}, "Other orders"),
            p(
                {"class": "muted"},
                f"The newest {MOST_ORDERS}. If you cancel one, you bear your price and"
                " our fees.",
            ),
            listed,
        ),
    )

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
    input_,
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
from mor.orders.records import ConfirmationState
from mor.orders.review import OrderStanding, SoldUnits, StorefrontOrder
from mor.public_ids import order_public_id
from mor.shipments.records import BookingState, CancellationState, TrackingStatus
from mor.web.shop_html import View, base_in, framed, grid
from mor.web.staff_layout import money_text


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


def _items(lines: tuple[SoldUnits, ...]) -> Html:
    items: list[Child] = []
    for line in lines:
        items.append(li({}, f"{line.quantity} × {line.name}, SKU {line.merchant_sku}"))
    return ul({}, items)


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
        _items(order.lines),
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
        cancel = form(
            {"method": "post", "action": f"{base}/cancel"},
            button(
                {
                    "type": "submit",
                    "class": "quiet",
                    "aria-label": f"Cancel order {number} and refund its buyer",
                },
                "Cancel and refund",
            ),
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
            _items(order.lines),
        ),
        td({"class": "num"}, "Nothing" if refunded else _paid_out(order.lines)),
        td(
            {"class": "words"},
            div({"class": "rows"}, p({}, _stands(standing)), too_late, label, cancel),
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
                        form(
                            {
                                "method": "post",
                                "action": f"{base_in(view)}/orders/sell-again",
                            },
                            input_(
                                {
                                    "type": "hidden",
                                    "name": "variant",
                                    "value": str(variant.id),
                                }
                            ),
                            button(
                                {
                                    "type": "submit",
                                    "class": "quiet",
                                    "aria-label": f"I have {name}: sell it again",
                                },
                                "I have it: sell it again",
                            ),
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
        listed = grid(
            ("Order", "You are paid", "How it stands"),
            rows,
        )
    return framed(
        view,
        "Orders",
        "orders",
        p(
            {},
            "An order waits here for your word when it sells from your shop's stock."
            " Once you confirm it, take what it sold off the stock in your shop: we"
            " cannot do that for you.",
        ),
        p(
            {},
            "Rather not confirm each one? ",
            a({"href": f"{base_in(view)}/quantities"}, "Set how many we may sell"),
            " and keep those apart: we book the label as soon as a buyer pays.",
        ),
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

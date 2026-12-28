"""The buyer's order page (`/o/{token}`, docs/design-payments.md §6;
design-merchant-surfaces §5): what was bought, where it goes, where the parcel
is (docs/design-shipments.md §7) or how its cancelling goes (docs/design-refunds.md
§7, confirmed on a page of its own), the total, each refund with its credit note
(docs/design-refunds.md §9), the returns and how to ask for one
(`mor.web.order_return_html`), the invoice as a page and a PDF, what happens next,
and whom to ask. Until the invoice is issued, moments after payment, the page waits
for it like the checkout page waits (`ts/waiting.ts`, or a <meta> refresh without
JavaScript)."""

from dataclasses import dataclass
from datetime import datetime

from conventions_core.dates import nato_minute
from html_builder import (
    Child,
    Html,
    a,
    address,
    body,
    button,
    document,
    footer,
    form,
    h1,
    h2,
    head,
    header,
    html,
    li,
    link,
    main,
    meta,
    noscript,
    p,
    script,
    section,
    span,
    strong,
    title,
    ul,
)

from mor.audit import ActorKind
from mor.checkout.addresses import Address
from mor.checkout.quotes import StoredOption
from mor.checkout.records import SoldLine
from mor.entity import ENTITY
from mor.ids import TrackingNumber
from mor.money.amount import Money
from mor.money.currency import Currency
from mor.orders.records import ConfirmationState
from mor.refunds.records import RefundState
from mor.refunds.review import OrderRefund
from mor.returns.requests import MayReturn, NotReturnable
from mor.shipments.records import (
    Cancellation,
    CancellationState,
    ReachedMilestone,
    ShipmentMilestone,
    TrackingStatus,
)
from mor.web.order_return_html import ReturnsView, returns_section
from mor.web.staff_layout import money_text, static_url


REFRESH_SECONDS = 2


@dataclass(frozen=True, kw_only=True)
class ParcelView:
    status: TrackingStatus
    confirmation: ConfirmationState | None  # none: it waited for nobody
    tracking_number: TrackingNumber | None  # none until labelled
    reached: tuple[ReachedMilestone, ...]
    cancellation: Cancellation | None
    can_cancel: bool
    window_ends_at: datetime | None  # none: not delivered yet


@dataclass(frozen=True, kw_only=True)
class OrderView:
    token: str
    merchant_name: str
    merchant_support_email: str | None
    return_url: str
    lines: tuple[SoldLine, ...]
    option: StoredOption
    currency: Currency
    address: Address
    parcel: ParcelView
    refunds: tuple[OrderRefund, ...]  # oldest first
    returns: ReturnsView
    invoice_number: str | None  # None until issued
    status: str  # what the waiting script compares


def order_status(invoice_number: str | None) -> str:
    return "preparing" if invoice_number is None else "invoiced"


def _days(option: StoredOption) -> str:
    if option.transit is None:
        return ""
    days = option.transit
    if days.low == days.high:
        return f", {days.low} days"
    return f", {days.low}–{days.high} days"


def _address(ship_to: Address) -> Html:
    shown: list[Child] = []
    for text in (
        ship_to.name,
        ship_to.line1,
        ship_to.line2,
        ship_to.city,
        ship_to.region,
        ship_to.postcode,
        ship_to.country,
    ):
        if text:
            shown.append(span({}, text))
    return address({}, shown)


def _where(status: TrackingStatus, merchant_name: str) -> str:
    match status:
        case TrackingStatus.NONE:
            return f"{merchant_name} is preparing your parcel."
        case TrackingStatus.PICKED_UP:
            return "The carrier has your parcel."
        case TrackingStatus.IN_TRANSIT:
            return "Your parcel is on its way."
        case TrackingStatus.HELD_AT_CUSTOMS:
            return "Your parcel is being held at customs."
        case TrackingStatus.DELIVERED:
            return "Your parcel was delivered."
        case TrackingStatus.RETURNING:
            return (
                f"Your parcel is on its way back to {merchant_name}."
                " Contact them about your order."
            )
        case TrackingStatus.RETURNED:
            return (
                f"Your parcel was returned to {merchant_name}."
                " Contact them about your order."
            )
        case TrackingStatus.LOST:
            return (
                "The carrier reports your parcel lost."
                f" Contact {merchant_name} about your order."
            )
        case TrackingStatus.DESTROYED:
            return (
                "The carrier could not deliver your parcel and destroyed it."
                f" Contact {merchant_name} about your order."
            )


def _reached(milestone: ShipmentMilestone) -> str:
    match milestone:
        case ShipmentMilestone.PICKED_UP:
            return "Picked up by the carrier"
        case ShipmentMilestone.HELD_AT_CUSTOMS:
            return "Held at customs"
        case ShipmentMilestone.DELIVERED:
            return "Delivered"
        case ShipmentMilestone.DELIVERY_WITHDRAWN:
            return "Delivery corrected"
        case ShipmentMilestone.RETURNING:
            return "On its way back"
        case ShipmentMilestone.RETURNED:
            return "Returned"
        case ShipmentMilestone.RETURN_WITHDRAWN:
            return "Return corrected"
        case ShipmentMilestone.LOST:
            return "Reported lost"
        case ShipmentMilestone.DESTROYED:
            return "Destroyed by the carrier"


def _not_sent(view: OrderView) -> str:
    match view.parcel.confirmation:
        case ConfirmationState.OUT_OF_STOCK:
            return (
                f"{view.merchant_name} does not have what you ordered any more, so your"
                " order will not be sent."
            )
        case ConfirmationState.TIMED_OUT:
            return (
                f"{view.merchant_name} did not confirm your order in time, so it will"
                " not be sent."
            )
        case (
            ConfirmationState.CANCELLED
            | ConfirmationState.CONFIRMED
            | ConfirmationState.AWAITING_MERCHANT
            | None
        ):
            return "Your order is cancelled and will not be sent."


def _cancelling(view: OrderView) -> list[Child] | None:
    """What replaces where the parcel is: None while it is on its way to the buyer."""
    asked = view.parcel.cancellation
    if asked is None:
        return None
    match asked.state:
        case CancellationState.ASKED | CancellationState.BY_HAND:
            return [
                p({}, strong({}, "Your order is being cancelled.")),
                p(
                    {},
                    "We are asking the carrier to stop your parcel. This page shows"
                    " its answer. If it is in time, we refund you.",
                ),
            ]
        case CancellationState.CANCELLED:
            return [p({}, strong({}, _not_sent(view)))]
        case CancellationState.TOO_LATE:
            return None


def _too_late(view: OrderView) -> Child:
    """To a buyer who asked: a merchant's own try is not the buyer's to know."""
    asked = view.parcel.cancellation
    if (
        asked is None
        or asked.state != CancellationState.TOO_LATE
        or asked.asked_by.kind != ActorKind.BUYER
    ):
        return None
    late = "It was too late to cancel your order: the carrier already had your parcel."
    match view.returns.withdrawal:
        case MayReturn():
            return p({}, f"{late} You can still withdraw from the contract, below.")
        case NotReturnable():
            return p(
                {},
                f"{late} Contact {view.merchant_name} if you no longer want it.",
            )


def _parcel(view: OrderView) -> list[Child]:
    parcel = view.parcel
    stands = _where(parcel.status, view.merchant_name)
    if parcel.confirmation == ConfirmationState.AWAITING_MERCHANT:
        stands = f"{view.merchant_name} is checking that it has what you ordered."
    where: list[Child] = [p({}, strong({}, stands))]
    shown = _cancelling(view) or where
    shown.append(_too_late(view))
    if parcel.tracking_number is not None:
        shown.append(p({}, f"Tracking number: {parcel.tracking_number}"))
    if parcel.reached:
        items: list[Child] = []
        for each in parcel.reached:
            items.append(
                li({}, f"{_reached(each.milestone)}: {nato_minute(each.occurred_at)}")
            )
        shown.append(ul({}, items))
    return shown


def _next(view: OrderView) -> str:
    asked = view.parcel.cancellation
    if asked is not None:
        match asked.state:
            case CancellationState.ASKED | CancellationState.BY_HAND:
                return "The carrier answers whether it can still stop your parcel."
            case CancellationState.CANCELLED:
                if view.refunds:
                    return "Nothing more is sent or charged."
                return "We refund what you paid to the way you paid."
            case CancellationState.TOO_LATE:
                pass
    if view.parcel.confirmation == ConfirmationState.AWAITING_MERCHANT:
        return (
            f"{view.merchant_name} confirms your order within 2 days and sends it. If"
            " it cannot, we refund you in full."
        )
    match view.parcel.status:
        case TrackingStatus.NONE:
            return (
                f"{view.merchant_name} prepares and sends your order. Duties and"
                " taxes are paid: nothing more is due on delivery."
            )
        case (
            TrackingStatus.PICKED_UP
            | TrackingStatus.IN_TRANSIT
            | TrackingStatus.HELD_AT_CUSTOMS
        ):
            return "Duties and taxes are paid: nothing more is due on delivery."
        case (
            TrackingStatus.DELIVERED
            | TrackingStatus.RETURNING
            | TrackingStatus.RETURNED
            | TrackingStatus.LOST
            | TrackingStatus.DESTROYED
        ):
            return "Duties and taxes are paid: nothing more is due."


def _refund_words(refund: OrderRefund) -> str:
    amount = money_text(refund.amount)
    match refund.state:
        case RefundState.REQUESTED | RefundState.PENDING:
            return f"We are refunding {amount} to the way you paid."
        case RefundState.SUCCEEDED:
            return (
                f"We refunded {amount} to the way you paid. Your bank may need"
                " some days to show it."
            )
        case RefundState.FAILED | RefundState.NEEDS_PERSON:
            return (
                f"We owe you a refund of {amount}, and it is taking longer than"
                " usual. We are working on it: there is nothing you need to do."
            )


def _refunds(view: OrderView) -> Html | None:
    if not view.refunds:
        return None
    shown: list[Child] = []
    for refund in view.refunds:
        items: list[Child] = []
        for units in refund.lines:
            items.append(li({}, f"{units.quantity} × {view.lines[units.line].name}"))
        shown.append(p({}, strong({}, _refund_words(refund))))
        shown.append(ul({}, items))
        number = refund.credit_note_number
        if number is None:
            continue
        base = f"/o/{view.token}/credit-notes/{number}"
        shown.append(
            p(
                {},
                a({"href": base}, f"View credit note {number}"),
                " · ",
                a({"href": f"{base}.pdf"}, f"Download {number} as a PDF"),
            )
        )
    heading = "Your refund" if len(view.refunds) == 1 else "Your refunds"
    return section({"class": "refunds"}, h2({}, heading), shown)


def _invoice(view: OrderView) -> Html:
    if view.invoice_number is None:
        return section(
            {"class": "invoice"},
            h2({}, "Your invoice"),
            p(
                {"class": "waiting", "role": "status"},
                "Your invoice is being prepared. This page updates by itself.",
            ),
        )
    base = f"/o/{view.token}/invoice"
    return section(
        {"class": "invoice"},
        h2({}, "Your invoice"),
        p(
            {},
            a({"href": base}, f"View invoice {view.invoice_number}"),
            " · ",
            a({"href": f"{base}.pdf"}, "Download it as a PDF"),
        ),
    )


def _help(view: OrderView) -> Html:
    seller_item: Child = li(
        {}, f"About your order or its delivery: {view.merchant_name}."
    )
    if view.merchant_support_email is not None:
        email = view.merchant_support_email
        seller_item = li(
            {},
            f"About your order or its delivery: {view.merchant_name}, ",
            a({"href": f"mailto:{email}"}, email),
            ".",
        )
    return section(
        {"class": "help"},
        h2({}, "Questions?"),
        ul(
            {},
            seller_item,
            li(
                {},
                f"About your payment or invoice: {ENTITY.legal_name}, ",
                ENTITY.support_email,
                ".",
            ),
        ),
    )


def buyer_head(page_title: str, *extra: Child) -> Html:
    return head(
        {},
        meta({"charset": "utf-8"}),
        meta({"name": "viewport", "content": "width=device-width, initial-scale=1"}),
        meta({"name": "robots", "content": "noindex"}),
        link(
            {
                "rel": "icon",
                "href": static_url("checkout.svg"),
                "type": "image/svg+xml",
            }
        ),
        title({}, page_title),
        link({"rel": "stylesheet", "href": static_url("css/buyer.css")}),
        extra,
    )


def buyer_footer(merchant_name: str) -> Html:
    return footer(
        {}, f"Sold and invoiced by {ENTITY.legal_name} on behalf of {merchant_name}."
    )


def _paid_heading(view: OrderView) -> str:
    asked = view.parcel.cancellation
    if asked is not None and asked.state == CancellationState.CANCELLED:
        return "Your order is cancelled"
    return "Thank you, your order is paid"


@dataclass(frozen=True, kw_only=True)
class CancelView:
    token: str
    merchant_name: str
    refused: str | None  # why it could not be asked just now
    may_withdraw: bool  # too late to cancel, and time to withdraw instead


def render_cancel_page(view: CancelView) -> Html:
    """The buyer confirms, on a page of its own: it cannot be taken back."""
    back = p({}, a({"href": f"/o/{view.token}"}, "Back to your order"))
    shown: list[Child]
    if view.refused is not None:
        shown = [
            section(
                {},
                h2({}, "Your order is not cancelled"),
                p({"class": "notice", "role": "status"}, view.refused),
                a(
                    {"class": "button", "href": f"/o/{view.token}/withdraw"},
                    "Withdraw from contract here",
                )
                if view.may_withdraw
                else None,
            )
        ]
    else:
        shown = [
            section(
                {},
                h2({}, "Cancel your order?"),
                p(
                    {},
                    "The whole order is cancelled, and you get back everything you"
                    " paid that was not refunded yet. This cannot be undone.",
                ),
                p(
                    {},
                    "If the carrier already has your parcel, it is too late, and your"
                    " order goes on as before.",
                ),
                form(
                    {"method": "post", "action": f"/o/{view.token}/cancel"},
                    button({"type": "submit"}, "Cancel this order"),
                ),
            )
        ]
    page = html(
        {"lang": "en"},
        buyer_head(f"Cancel your order · {view.merchant_name}"),
        body(
            {},
            header({}, h1({}, view.merchant_name)),
            main({}, shown, back),
            buyer_footer(view.merchant_name),
        ),
    )
    return document(page)


def render_order_page(view: OrderView) -> Html:
    waiting = view.invoice_number is None
    refresh: Child = None
    waiting_script: Child = None
    if waiting:
        refresh = noscript(
            {}, meta({"http-equiv": "refresh", "content": str(REFRESH_SECONDS)})
        )
        waiting_script = script({"src": static_url("js/waiting.js"), "type": "module"})
    items: list[Child] = []
    for line in view.lines:
        items.append(li({}, f"{line.quantity} × {line.name}"))
    option = view.option
    page = html(
        {"lang": "en"},
        buyer_head(f"Your order · {view.merchant_name}", refresh, waiting_script),
        body(
            {"data-status-url": f"/o/{view.token}/status", "data-status": view.status},
            header({}, h1({}, view.merchant_name)),
            main(
                {},
                section(
                    {"class": "paid"},
                    h2({}, _paid_heading(view)),
                    p(
                        {},
                        "Total paid: ",
                        strong(
                            {}, money_text(Money(option.total_minor, view.currency))
                        ),
                    ),
                ),
                _refunds(view),
                section({"class": "cart"}, h2({}, "Your order"), ul({}, items)),
                section(
                    {"class": "delivery"},
                    h2({}, "Delivery"),
                    _parcel(view),
                    p({}, f"{option.service_name}{_days(option)}, to:"),
                    _address(view.address),
                ),
                returns_section(view.token, view.lines, view.returns),
                _invoice(view),
                section(
                    {"class": "next"},
                    h2({}, "What happens next"),
                    p({}, _next(view)),
                    p(
                        {},
                        a({"href": f"/o/{view.token}/cancel"}, "Cancel this order"),
                        ", as long as the carrier does not have your parcel.",
                    )
                    if view.parcel.can_cancel
                    else None,
                ),
                _help(view),
                p(
                    {},
                    a(
                        {"href": view.return_url, "rel": "noreferrer"},
                        f"Back to {view.merchant_name}",
                    ),
                ),
            ),
            buyer_footer(view.merchant_name),
        ),
    )
    return document(page)

"""The buyer's order page (`/o/{token}`, docs/design-payments.md §6;
design-merchant-surfaces §5): what was bought, where it goes, where the parcel
is (docs/design-shipments.md §7), the total, each refund with its credit note
(docs/design-refunds.md §9), the invoice as a page and a PDF, what happens next,
and whom to ask. Until the invoice is issued, moments after payment, the page waits
for it like the checkout page waits (`ts/waiting.ts`, or a <meta> refresh without
JavaScript)."""

from dataclasses import dataclass

from conventions_core.dates import nato_minute
from html_builder import (
    Child,
    Html,
    a,
    address,
    body,
    document,
    footer,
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

from mor.checkout.addresses import Address
from mor.checkout.quotes import StoredOption
from mor.checkout.records import SoldLine
from mor.entity import ENTITY
from mor.ids import TrackingNumber
from mor.money.amount import Money
from mor.money.currency import Currency
from mor.refunds.records import RefundState
from mor.refunds.review import OrderRefund
from mor.shipments.records import (
    ReachedMilestone,
    ShipmentMilestone,
    TrackingStatus,
)
from mor.web.staff_layout import money_text, static_url


REFRESH_SECONDS = 2


@dataclass(frozen=True)
class ParcelView:
    status: TrackingStatus
    tracking_number: TrackingNumber | None  # none until labelled
    reached: tuple[ReachedMilestone, ...]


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


def _parcel(view: OrderView) -> list[Child]:
    parcel = view.parcel
    shown: list[Child] = [p({}, strong({}, _where(parcel.status, view.merchant_name)))]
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
        head(
            {},
            meta({"charset": "utf-8"}),
            meta(
                {"name": "viewport", "content": "width=device-width, initial-scale=1"}
            ),
            meta({"name": "robots", "content": "noindex"}),
            link(
                {
                    "rel": "icon",
                    "href": static_url("checkout.svg"),
                    "type": "image/svg+xml",
                }
            ),
            refresh,
            title({}, f"Your order · {view.merchant_name}"),
            link({"rel": "stylesheet", "href": static_url("css/buyer.css")}),
            waiting_script,
        ),
        body(
            {"data-status-url": f"/o/{view.token}/status", "data-status": view.status},
            header({}, h1({}, view.merchant_name)),
            main(
                {},
                section(
                    {"class": "paid"},
                    h2({}, "Thank you, your order is paid"),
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
                _invoice(view),
                section(
                    {"class": "next"},
                    h2({}, "What happens next"),
                    p({}, _next(view)),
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
            footer(
                {},
                f"Sold and invoiced by {ENTITY.legal_name} on behalf of"
                f" {view.merchant_name}.",
            ),
        ),
    )
    return document(page)

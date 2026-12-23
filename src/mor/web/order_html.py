"""The buyer's order page (`/o/{token}`, docs/design-payments.md §6;
design-merchant-surfaces §5): what was bought, where it goes, the total, the
invoice as a page and a PDF, what happens next, and whom to ask. Until the
invoice is issued, moments after payment, the page waits for it like the
checkout page waits (`ts/waiting.ts`, or a <meta> refresh without
JavaScript)."""

from dataclasses import dataclass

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
from mor.money.amount import Money
from mor.money.currency import Currency
from mor.web.staff_layout import money_text, static_url


REFRESH_SECONDS = 2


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
                section({"class": "cart"}, h2({}, "Your order"), ul({}, items)),
                section(
                    {"class": "delivery"},
                    h2({}, "Delivery"),
                    p({}, f"{option.service_name}{_days(option)}, to:"),
                    _address(view.address),
                ),
                _invoice(view),
                section(
                    {"class": "next"},
                    h2({}, "What happens next"),
                    p(
                        {},
                        f"{view.merchant_name} prepares and sends your order."
                        " Duties and taxes are paid: nothing more is due on"
                        " delivery.",
                    ),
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

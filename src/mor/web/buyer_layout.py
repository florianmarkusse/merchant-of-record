"""The frame of what a buyer reads: the checkout page, the order's pages and the
invoice, with the stylesheet of each (`static/css/buyer.css`, `invoice.css`). A
storefront's pages take the head alone, with their own."""

from collections.abc import Mapping

from html_builder import (
    Child,
    Html,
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
    script,
    section,
    span,
    title,
    ul,
)
from sync_kit.wire import TargetId

from mor.checkout.quotes import StoredOption
from mor.checkout.records import SoldLine
from mor.entity import ENTITY
from mor.web.live import SCRIPT_PATH
from mor.web.staff_layout import days_text, static_url


REFRESH_SECONDS = 2
WAITING_STATUS_ID = TargetId("waiting-status")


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
        extra,
    )


def stylesheet(path: str) -> Html:
    """`path`: under static/."""
    return link({"rel": "stylesheet", "href": static_url(path)})


def buyer_page(
    page_title: str,
    merchant_name: str,
    *content: Child,
    head_extra: Child = None,
    body_attrs: Mapping[str, str] | None = None,
) -> Html:
    """A whole page under the merchant's name, ours only in the line at its foot."""
    page = html(
        {"lang": "en"},
        buyer_head(page_title, stylesheet("css/buyer.css"), head_extra),
        body(
            body_attrs or {},
            header({}, h1({}, merchant_name)),
            main({}, content),
            footer(
                {},
                f"Sold and invoiced by {ENTITY.legal_name} on behalf of"
                f" {merchant_name}.",
            ),
        ),
    )
    return document(page)


def waiting_head() -> tuple[Child, ...]:
    """For a page whose state changes by itself: `sync-kit` reloads it once
    it has, and without the script it refreshes itself."""
    return (
        noscript({}, meta({"http-equiv": "refresh", "content": str(REFRESH_SECONDS)})),
        script({"src": SCRIPT_PATH, "type": "module"}),
    )


def cart_section(lines: tuple[SoldLine, ...]) -> Html:
    items: list[Child] = []
    for line in lines:
        items.append(li({}, f"{line.quantity} × {line.name}"))
    return section({"class": "cart"}, h2({}, "Your order"), ul({}, items))


def transit_text(option: StoredOption) -> str:
    """Empty where the carrier gives no time."""
    if option.transit is None:
        return ""
    return days_text(option.transit.low, option.transit.high)


def address_block(lines: list[str | None]) -> Html:
    """A line each, without those left empty."""
    shown: list[Child] = []
    for text in lines:
        if text:
            shown.append(span({}, text))
    return address({}, shown)

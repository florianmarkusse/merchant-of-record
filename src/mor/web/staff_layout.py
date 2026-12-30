"""The frame of every staff page: the head, the menu and the stylesheet
(`static/css/staff.css`). Scripts are TypeScript in `ts/`, compiled into
`static/js/`; each page names the ones it improves itself with, and works
without them."""

from datetime import date
from pathlib import Path
from urllib.parse import urlencode

from conventions_core.dates import iso_day, nato_date
from html_builder import (
    Child,
    Html,
    a,
    body,
    button,
    div,
    document,
    form,
    head,
    header,
    html,
    input_,
    link,
    main,
    meta,
    nav,
    script,
    span,
    table,
    tbody,
    td,
    th,
    thead,
    title,
    tr,
)
from starlette.responses import RedirectResponse, Response

from mor.catalog.records import Product, Variant
from mor.money.amount import Money, format_major
from mor.money.currency import Currency


STATIC_DIR = Path(__file__).resolve().parents[3] / "static"

# The staff menu: its address and label, in order.
MENU = (
    ("/staff/markets", "Quote"),
    ("/staff/markets/answers", "Vendor answers"),
    ("/staff/markets/data", "Market data"),
    ("/staff/markets/sessions", "Sessions"),
    ("/staff/merchants", "Merchants"),
    ("/staff/classifications", "Classifications"),
    ("/staff/products", "Products"),
    ("/staff/shipments", "Shipments"),
    ("/staff/returns", "Returns"),
    ("/staff/refunds", "Refunds"),
    ("/staff/disputes", "Disputes"),
    ("/staff/settlement", "Settlement"),
    ("/staff/bank", "Bank"),
    ("/staff/payouts", "Payouts"),
    ("/staff/carrier-invoices", "Carrier invoices"),
)


def static_url(path: str) -> str:
    """A file under static/, tagged with when it last changed so a browser
    fetches the new version after an edit or a build. `path` is relative to
    static/, e.g. "css/staff.css"."""
    try:
        changed = int((STATIC_DIR / path).stat().st_mtime)
    except OSError:
        changed = 0
    return f"/static/{path}?v={changed}"


def staff_page(
    heading: str, current: str, *content: Child, scripts: tuple[str, ...] = ()
) -> Html:
    """A complete page. `current` is the menu address of this page;
    `scripts` are paths under static/js/."""
    links: list[Child] = []
    for href, label in MENU:
        if href == current:
            links.append(a({"href": href, "aria-current": "page"}, label))
        else:
            links.append(a({"href": href}, label))
    tags: list[Child] = []
    for name in scripts:
        tags.append(script({"src": static_url(f"js/{name}"), "type": "module"}))
    page = html(
        {"lang": "en"},
        head(
            {},
            meta({"charset": "utf-8"}),
            meta(
                {"name": "viewport", "content": "width=device-width, initial-scale=1"}
            ),
            title({}, f"{heading} · Staff"),
            link({"rel": "stylesheet", "href": static_url("css/staff.css")}),
            link(
                {
                    "rel": "icon",
                    "href": static_url("staff.svg"),
                    "type": "image/svg+xml",
                }
            ),
            tags,
        ),
        body(
            {},
            header(
                {"class": "top"},
                span({"class": "brand"}, "MoR staff"),
                nav({}, links),
                form(
                    {"method": "post", "action": "/staff/sign-out"},
                    button({"type": "submit", "class": "quiet"}, "Sign out"),
                ),
            ),
            main({}, content),
        ),
    )
    return document(page)


def days_text(low: int, high: int) -> str:
    """How long a delivery takes: "1 day", "3–5 days"."""
    if low != high:
        return f"{low}–{high} days"
    return "1 day" if low == 1 else f"{low} days"


def sharing_text(product: Product, variant: Variant) -> str:
    """Which others of the product draw on the variant's stock pool; empty: none."""
    others: list[str] = []
    for other in product.variants:
        if other.id != variant.id and other.stock_pool_id == variant.stock_pool_id:
            others.append(" / ".join(other.details.option_values) or "another variant")
    if not others:
        return ""
    if len(others) == len(product.variants) - 1:
        return "shared by all variants"
    return f"shared with {', '.join(others)}"


def stock_text(product: Product, variant: Variant) -> str:
    """How many there are in the pool the variant draws on, and with which others."""
    for pool in product.pools:
        if pool.id == variant.stock_pool_id and pool.quantity is not None:
            sharing = sharing_text(product, variant)
            return f"{pool.quantity}, {sharing}" if sharing else str(pool.quantity)
    return "not counted"


def money_text(money: Money) -> str:
    """An amount for people: digits grouped by thousands, then the currency
    ("7,430.02 THB")."""
    plain = format_major(money)
    sign = ""
    if plain.startswith("-"):
        sign, plain = "-", plain[1:]
    whole, dot, fraction = plain.partition(".")
    groups: list[str] = []
    while len(whole) > 3:
        groups.insert(0, whole[-3:])
        whole = whole[:-3]
    groups.insert(0, whole)
    return f"{sign}{','.join(groups)}{dot}{fraction} {money.currency.value}"


def amount_text(amount_minor: int, currency: Currency) -> str:
    return money_text(Money(amount_minor, currency))


def plain_words(value: str) -> str:
    """A value of a closed set as words: without its underscores."""
    return value.replace("_", " ")


def grid(headings: tuple[str | Html, ...], rows: list[Child]) -> Html:
    """A table that scrolls sideways where it is wider than the page. A heading
    given as a cell of its own (`th`, to right-align it) is used as it is."""
    heads: list[Child] = []
    for heading in headings:
        match heading:
            case str():
                heads.append(th({}, heading))
            case Html():
                heads.append(heading)
    return div(
        {"class": "scroll"},
        table({"class": "grid"}, thead({}, tr({}, heads)), tbody({}, rows)),
    )


def fact(name: str, value: Child) -> Html:
    """A row of a table that names each value."""
    return tr({}, th({}, name), td({}, value))


def back_to(address: str, note: str) -> Response:
    """The page a form was sent from, saying what came of it."""
    return RedirectResponse(f"{address}?{urlencode({'note': note})}", status_code=303)


def day_input(day: date, name: str = "on") -> Html:
    """A date picker with the day beside it as people read it (18-Nov-2026).
    The picker itself is drawn in the browser's locale, which a page cannot
    change, and sends ISO 8601. The day shown is rendered here, so pages
    that update live (`data-live`) swap it in with the rest."""
    return span(
        {"class": "day"},
        input_({"type": "date", "name": name, "value": iso_day(day)}),
        span(
            {"id": f"{name}-day", "class": "day-text", "data-live": ""}, nato_date(day)
        ),
    )

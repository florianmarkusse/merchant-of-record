"""The frame of every staff page: the head, the menu and the stylesheet
(`static/css/staff.css`). Scripts are TypeScript in `ts/`, compiled into
`static/js/`; each page names the ones it improves itself with, and works
without them."""

from datetime import date
from fractions import Fraction
from pathlib import Path

from conventions_core.dates import iso_day, nato_date
from html_builder import (
    Child,
    Html,
    a,
    body,
    document,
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
    title,
)

from mor.money.amount import Money, format_major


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
    heading: str, current: str, scripts: tuple[str, ...], *content: Child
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


def percent_text(rate: Fraction) -> str:
    """As text with decimals where it ends, else as a fraction of one."""
    percent = rate * 100
    for decimals in range(5):
        scaled = percent * 10**decimals
        if scaled.denominator == 1:
            whole, rest = divmod(scaled.numerator, 10**decimals)
            return f"{whole}.{rest:0{decimals}d}%" if decimals else f"{whole}%"
    return str(rate)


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

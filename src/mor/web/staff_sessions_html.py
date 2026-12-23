"""The staff Sessions pages (docs/design-quote.md §5, 4d-2): the checkout
sessions and every quote made for them, with each part's exact value,
rounding and source, and its payment attempts (docs/design-payments.md §4).
The buyer's address shows as its country only: the rest is personal data,
and nothing here needs it."""

from datetime import datetime

from conventions_core.dates import nato_minute
from html_builder import (
    Child,
    Html,
    a,
    div,
    h1,
    h2,
    h3,
    h4,
    li,
    p,
    section,
    table,
    tbody,
    td,
    th,
    thead,
    tr,
    ul,
)

from mor.checkout.quotes import MadeQuote, RefusedQuote, StoredQuote
from mor.checkout.records import CheckoutSession
from mor.checkout.sessions import SessionSummary
from mor.ids import CountryCode
from mor.money.amount import Money
from mor.orders.store import Order
from mor.payments.attempts import Attempt
from mor.public_ids import order_public_id, quote_public_id, session_public_id
from mor.quote.build import Part
from mor.quote.groups import group_of
from mor.web.api_estimates import collected_by
from mor.web.staff_layout import money_text, staff_page


SESSIONS_PAGE = "/staff/markets/sessions"


def render_sessions_page(rows: list[SessionSummary], now: datetime) -> Html:
    body: list[Child] = []
    for row in rows:
        session_id = session_public_id(row.id)
        body.append(
            tr(
                {},
                td({}, a({"href": f"{SESSIONS_PAGE}/{session_id}"}, session_id)),
                td({}, row.merchant_name),
                td({}, row.state),
                td({}, row.country or ""),
                td({}, str(row.open_waits) if row.open_waits else ""),
                td({}, nato_minute(row.created_at)),
            )
        )
    listing: Child = p({"class": "muted"}, "No sessions yet.")
    if body:
        listing = div(
            {"class": "scroll"},
            table(
                {"class": "data"},
                thead(
                    {},
                    tr(
                        {},
                        th({}, "Session"),
                        th({}, "Merchant"),
                        th({}, "State"),
                        th({}, "Country"),
                        th({}, "Waiting on"),
                        th({}, "Created"),
                    ),
                ),
                tbody({}, body),
            ),
        )
    return staff_page(
        "Sessions",
        SESSIONS_PAGE,
        ("table_filter.js",),
        h1({}, "Checkout sessions"),
        p(
            {"class": "muted"},
            f"The newest first, as of {nato_minute(now)}. A session is"
            " waiting on lookups while its quote's inputs are being fetched.",
        ),
        listing,
    )


def _parts_rows(parts: tuple[Part, ...]) -> list[Child]:
    rows: list[Child] = []
    for part in parts:
        line = "" if part.line is None else str(part.line + 1)
        rows.append(
            tr(
                {},
                td({}, group_of(part.kind)),
                td({}, part.kind.value),
                td({}, line),
                td({"class": "num"}, money_text(part.amount)),
                td({}, part.mode.value),
                td({}, collected_by(part.collector) or ""),
                td({}, part.label),
                td({}, part.source),
            )
        )
    return rows


def _made(quote: MadeQuote) -> Html:
    currency = quote.currency
    options: list[Child] = []
    for option in quote.options:
        options.append(
            h4(
                {},
                f"{option.service_name} ({option.key}), total ",
                money_text(Money(option.total_minor, currency)),
            )
        )
        options.append(
            div(
                {"class": "scroll"},
                table(
                    {"class": "data"},
                    thead(
                        {},
                        tr(
                            {},
                            th({}, "Group"),
                            th({}, "Kind"),
                            th({}, "Line"),
                            th({}, "Amount"),
                            th({}, "Rounding"),
                            th({}, "Collected by"),
                            th({}, "How"),
                            th({}, "Source"),
                        ),
                    ),
                    tbody({}, _parts_rows(quote.goods + option.parts)),
                ),
            )
        )
    notes: list[Child] = []
    for left_out in quote.not_offered:
        notes.append(li({}, f"{left_out.key}: not offered ({left_out.reason})"))
    for placeholder in quote.placeholders:
        notes.append(li({}, f"placeholder: {placeholder}"))
    return div(
        {},
        p(
            {},
            f"Made {nato_minute(quote.made_at)}, held until"
            f" {nato_minute(quote.valid_until)}; load {quote.load_id}; inputs:"
            f" {len(quote.inputs.duty_lookups)} duty lookups,"
            f" {len(quote.inputs.price_lookups)} carrier prices.",
        ),
        options,
        ul({}, notes) if notes else None,
    )


def _refused(quote: RefusedQuote) -> Html:
    return p({}, f"Refused {nato_minute(quote.made_at)}: {quote.code}, {quote.message}")


def _attempts(attempts: list[Attempt], account_names: dict[str, str]) -> Html:
    """Newest first; why one ended, and which PSP account and payment."""
    if not attempts:
        return p({"class": "muted"}, "None yet.")
    rows: list[Child] = []
    for attempt in reversed(attempts):
        rows.append(
            tr(
                {},
                td({}, nato_minute(attempt.created_at)),
                td({}, attempt.method.value),
                td({"class": "num"}, money_text(attempt.amount)),
                td({}, attempt.state.value),
                td({}, attempt.ended_reason or ""),
                td({}, account_names.get(attempt.psp_account_id.hex, "?")),
                td({}, attempt.provider_payment_id or ""),
            )
        )
    return div(
        {"class": "scroll"},
        table(
            {"class": "data"},
            thead(
                {},
                tr(
                    {},
                    th({}, "Made"),
                    th({}, "Method"),
                    th({}, "Amount"),
                    th({}, "State"),
                    th({}, "Why"),
                    th({}, "PSP account"),
                    th({}, "PSP payment"),
                ),
            ),
            tbody({}, rows),
        ),
    )


def _order(order: Order | None, invoice_number: str | None) -> Html | None:
    if order is None:
        return None
    return p(
        {},
        "Order ",
        a(
            {"href": f"/o/{order.buyer_token}", "rel": "noreferrer"},
            order_public_id(order.id),
        ),
        f", paid {nato_minute(order.paid_at)}; invoice"
        f" {invoice_number or 'not issued yet'}.",
    )


def render_session_page(
    session: CheckoutSession,
    merchant_name: str,
    countries: dict[str, CountryCode],
    quotes: list[StoredQuote],
    attempts: list[Attempt],
    account_names: dict[str, str],
    order: Order | None,
    invoice_number: str | None,
) -> Html:
    """`countries`: each address id (hex) to its country, for the quotes;
    `account_names`: each PSP account id (hex) to its name."""
    lines: list[Child] = []
    for line in session.lines:
        lines.append(
            li(
                {},
                f"{line.quantity} × {line.name} ({line.category}, HS"
                f" {line.customs.hs_code or 'none'}) at ",
                money_text(line.unit_price),
            )
        )
    sections: list[Child] = []
    for quote in quotes:
        heading = (
            f"{quote_public_id(quote.id)} for"
            f" {countries.get(quote.address_id.hex, '?')}"
        )
        match quote:
            case MadeQuote():
                sections.append(section({}, h3({}, heading), _made(quote)))
            case RefusedQuote():
                sections.append(section({}, h3({}, heading), _refused(quote)))
    session_id = session_public_id(session.id)
    return staff_page(
        f"Session {session_id}",
        SESSIONS_PAGE,
        (),
        h1({}, f"Session {session_id}"),
        p(
            {},
            f"{merchant_name}; {session.state.value}; created"
            f" {nato_minute(session.created_at)}, expires"
            f" {nato_minute(session.expires_at)}.",
        ),
        ul({}, lines),
        _order(order, invoice_number),
        section(
            {},
            h2({}, "Payment attempts, newest first"),
            _attempts(attempts, account_names),
        ),
        section(
            {},
            h2({}, "Quotes, newest first"),
            sections or p({"class": "muted"}, "None yet."),
        ),
    )

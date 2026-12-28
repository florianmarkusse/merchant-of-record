"""The buyer's checkout page (`/c/{session}`, docs/design-quote.md §5, 4d-2;
docs/design-payments.md §4): typed HTML, English first, mobile first, the
merchant's name on top and ours only in the one line the law asks for.
While a quote is worked out or a payment confirmed, `ts/waiting.ts` asks
whether the state changed and reloads once it has; without the script the
page refreshes itself (the <meta> refresh in its <noscript>).

What the buyer sees of a price is the four lines decided in
design-architecture §8: items (our fee inside), shipping, duties and
taxes, and the total.
"""

from dataclasses import dataclass
from datetime import datetime
from types import MappingProxyType
from typing import Final

from conventions_core.dates import nato_minute, rfc3339_seconds
from html_builder import (
    Child,
    Html,
    a,
    body,
    button,
    details,
    div,
    document,
    fieldset,
    footer,
    form,
    h1,
    h2,
    head,
    header,
    html,
    input_,
    label,
    legend,
    li,
    link,
    main,
    meta,
    noscript,
    option,
    p,
    script,
    section,
    select,
    span,
    strong,
    summary,
    table,
    tbody,
    td,
    th,
    time,
    title,
    tr,
    ul,
)

from mor.checkout import addresses
from mor.checkout.addresses import Address, AddressError, AddressErrors
from mor.checkout.quotes import MadeQuote, RefusedQuote, StoredOption
from mor.checkout.records import CheckoutSession, SessionState
from mor.entity import ENTITY
from mor.ids import PublicSessionId
from mor.markets.records import Country
from mor.money.amount import Money
from mor.money.currency import Currency
from mor.payments.attempts import Attempt
from mor.payments.transitions import AttemptState
from mor.psp.port import ActionKind, CardFields, PaymentMethod
from mor.quote.build import Part
from mor.quote.groups import group_of
from mor.quote.refusals import RefusalCode
from mor.web.qr import qr_svg
from mor.web.staff_layout import days_text, money_text, static_url


# Wording needs legal input per country (design-merchant-surfaces §5): a
# placeholder until then, and our name with it (src/mor/entity.py).
OUR_NAME = ENTITY.legal_name
REFRESH_SECONDS = 2

REFUSAL_WORDS: Final = MappingProxyType[RefusalCode, str](
    {
        "country_not_supported": "We can't deliver this order to that country.",
        "country_closed": "We can't deliver this order to that country yet.",
        "classification_needed": (
            "This order can't be priced for that country yet. The shop has been told."
        ),
        "duty_rate_unavailable": (
            "We can't work out the duties for that country right now. Please try"
            " again later."
        ),
        "no_service_for_lane": "No delivery service carries this order there.",
        "pricing_unavailable": (
            "We can't price delivery to that country right now. Please try again later."
        ),
    }
)

ERROR_WORDS: Final = MappingProxyType[AddressError, str](
    {
        "required": "Please fill this in.",
        "too_long": "This is too long.",
        "unstorable": "This contains a character we can't use.",
        "email": "This doesn't look like an email address.",
        "phone": "Please give a phone number with digits only.",
        "postcode": "This isn't a postcode for that country.",
        "country": "Please pick a country we deliver to.",
    }
)

LABELS = (
    (addresses.NAME, "Full name", "name"),
    (addresses.EMAIL, "Email", "email"),
    (addresses.LINE1, "Address", "address-line1"),
    (addresses.LINE2, "Address line 2 (optional)", "address-line2"),
    (addresses.CITY, "City or district", "address-level2"),
    (addresses.REGION, "Province or state", "address-level1"),
    (addresses.POSTCODE, "Postcode", "postal-code"),
)


@dataclass(frozen=True, kw_only=True)
class BuyerView:
    session: CheckoutSession
    public_id: PublicSessionId
    merchant_name: str
    countries: tuple[Country, ...]  # sorted by name
    values: dict[str, str]  # the address form, as given or stored
    errors: AddressErrors
    notice: str | None  # a message above the form (too many addresses)
    quote: MadeQuote | None
    refused: RefusedQuote | None
    option_key: str  # the option shown; the cheapest if none or unknown
    now: datetime
    attempt: Attempt | None  # the newest payment attempt
    methods: tuple[PaymentMethod, ...]  # what routing offers; none: no route
    # The merchant's KYB is approved, and the storefront it started in is open.
    takes_payments: bool
    sold_out: bool  # of a line, since the checkout started
    status: str  # what the waiting script compares (`buyer.status_text`)
    # The PSP's card form for the newest attempt's action, if it has one
    # (docs/design-payments.md §4, card fields).
    card_fields: CardFields | None


METHOD_WORDS: Final = MappingProxyType[PaymentMethod, str](
    {
        PaymentMethod.CARD: "Card",
        PaymentMethod.QR: "QR code, with your banking app",
    }
)

ENDED_WORDS: Final = MappingProxyType[AttemptState, str](
    {
        AttemptState.DECLINED: "Your payment was declined. You can try again.",
        AttemptState.EXPIRED: "Your payment ran out of time. You can try again.",
        AttemptState.CANCELLED: "You can choose another way to pay.",
        AttemptState.CAPTURED_AGAIN: (
            "Your payment came in after it had ended. We are refunding it in full."
        ),
    }
)


def waiting(view: BuyerView) -> bool:
    """The page shows a state that changes by itself."""
    state = view.session.state
    if state == SessionState.QUOTING:
        return True
    if state == SessionState.PAYING:
        return view.attempt is None or view.attempt.state != AttemptState.NEEDS_PERSON
    return False


def _page(view: BuyerView, *content: Child) -> Html:
    refresh: Child = None
    scripts: list[Child] = []
    if waiting(view):
        refresh = noscript(
            {}, meta({"http-equiv": "refresh", "content": str(REFRESH_SECONDS)})
        )
        scripts.append(script({"src": static_url("js/waiting.js"), "type": "module"}))
    if _shows_card_fields(view) and view.card_fields is not None:
        # The PSP's script, then our glue that mounts its form.
        scripts.append(script({"src": view.card_fields.script_url}))
        scripts.append(
            script({"src": static_url(f"js/{view.card_fields.glue}"), "type": "module"})
        )
    page = html(
        {"lang": "en"},
        head(
            {},
            meta({"charset": "utf-8"}),
            meta(
                {"name": "viewport", "content": "width=device-width, initial-scale=1"}
            ),
            meta({"name": "robots", "content": "noindex"}),
            # The link is a bearer token: never sent to another site. Not
            # `no-referrer`, which makes the browser send `Origin: null` on
            # the page's own POST and fail the same-origin check (found on
            # the sandbox, 19-Nov-2026).
            meta({"name": "referrer", "content": "same-origin"}),
            link(
                {
                    "rel": "icon",
                    "href": static_url("checkout.svg"),
                    "type": "image/svg+xml",
                }
            ),
            refresh,
            title({}, f"Checkout · {view.merchant_name}"),
            link({"rel": "stylesheet", "href": static_url("css/buyer.css")}),
            scripts,
        ),
        body(
            {
                "data-status-url": f"/c/{view.public_id}/status",
                "data-status": view.status,
            },
            header({}, h1({}, view.merchant_name)),
            main({}, content),
            footer(
                {},
                f"Sold and invoiced by {OUR_NAME} on behalf of {view.merchant_name}.",
            ),
        ),
    )
    return document(page)


def _cart(session: CheckoutSession) -> Html:
    items: list[Child] = []
    for line in session.lines:
        items.append(li({}, f"{line.quantity} × {line.name}"))
    return section({"class": "cart"}, h2({}, "Your order"), ul({}, items))


def _field(view: BuyerView, name: str, label_text: str, autocomplete: str) -> Html:
    error = view.errors.get(name)
    message: Child = None
    if error is not None:
        message = span({"class": "error", "id": f"{name}-error"}, ERROR_WORDS[error])
    kind = "email" if name == addresses.EMAIL else "text"
    return label(
        {},
        span({}, label_text),
        input_(
            {
                "type": kind,
                "name": name,
                "value": view.values.get(name, ""),
                "autocomplete": autocomplete,
                "maxlength": str(addresses.MAX_FIELD),
                "aria-invalid": "true" if error is not None else None,
                "aria-describedby": f"{name}-error" if error is not None else None,
            }
        ),
        message,
    )


def _address_form(view: BuyerView, action: str) -> Html:
    chosen = view.values.get(addresses.COUNTRY, "")
    options: list[Child] = [option({"value": ""}, "Choose a country")]
    for country in view.countries:
        options.append(
            option(
                {"value": str(country.iso2), "selected": country.iso2 == chosen},
                country.name,
            )
        )
    country_error = view.errors.get(addresses.COUNTRY)
    phone_error = view.errors.get(addresses.PHONE)
    rows: list[Child] = [
        label(
            {},
            span({}, "Country"),
            select({"name": addresses.COUNTRY, "autocomplete": "country"}, options),
            None
            if country_error is None
            else span({"class": "error"}, ERROR_WORDS[country_error]),
        )
    ]
    for name, label_text, autocomplete in LABELS:
        rows.append(_field(view, name, label_text, autocomplete))
    rows.append(
        fieldset(
            {"class": "phone"},
            legend({}, "Phone, for the carrier"),
            input_(
                {
                    "type": "text",
                    "name": addresses.DIAL_CODE,
                    "value": view.values.get(addresses.DIAL_CODE, ""),
                    "placeholder": "auto",  # blank: the chosen country's own code
                    "autocomplete": "tel-country-code",
                    "aria-label": "Country code, blank for the country's own",
                    "size": "5",
                }
            ),
            input_(
                {
                    "type": "tel",
                    "name": addresses.PHONE,
                    "value": view.values.get(addresses.PHONE, ""),
                    "autocomplete": "tel-national",
                    "aria-label": "Phone number",
                }
            ),
            None
            if phone_error is None
            else span({"class": "error"}, ERROR_WORDS[phone_error]),
        )
    )
    notice: Child = None
    if view.notice is not None:
        notice = p({"class": "notice"}, view.notice)
    return form(
        {"method": "post", "action": action, "class": "address"},
        notice,
        rows,
        button({"type": "submit"}, "See the price"),
    )


def _sum(parts: tuple[Part, ...], groups: tuple[str, ...]) -> int:
    total = 0
    for part in parts:
        if group_of(part.kind) in groups:
            total += part.amount.amount_minor
    return total


def _chosen(quote: MadeQuote, key: str) -> StoredOption:
    for choice in quote.options:
        if choice.key == key:
            return choice
    return quote.options[0]


def _days(choice: StoredOption) -> str:
    if choice.transit is None:
        return ""
    return days_text(choice.transit.low, choice.transit.high)


def _quote(view: BuyerView, quote: MadeQuote) -> Html:
    currency: Currency = quote.currency
    chosen = _chosen(quote, view.option_key)
    rows: list[Child] = []
    for choice in quote.options:
        name: Child = choice.service_name
        if choice.key != chosen.key:
            name = a({"href": f"?option={choice.key}"}, choice.service_name)
        rows.append(
            tr(
                {"aria-current": "true" if choice.key == chosen.key else None},
                td({}, name),
                td({}, _days(choice)),
                td(
                    {"class": "amount"}, money_text(Money(choice.total_minor, currency))
                ),
            )
        )
    items = _sum(quote.goods, ("goods", "fees"))
    shipping = _sum(chosen.parts, ("shipping",))
    duties = _sum(chosen.parts, ("duties_and_taxes",))
    lines = (
        ("Items", items),
        ("Shipping", shipping),
        ("Duties and taxes", duties),
    )
    breakdown: list[Child] = []
    for line_name, amount in lines:
        breakdown.append(
            tr(
                {},
                th({}, line_name),
                td({"class": "amount"}, money_text(Money(amount, currency))),
            )
        )
    breakdown.append(
        tr(
            {"class": "total"},
            th({}, "Total"),
            td({"class": "amount"}, money_text(Money(chosen.total_minor, currency))),
        )
    )
    held = view.now < quote.valid_until
    until: Child
    if held:
        until = p(
            {},
            "This price is held until ",
            time(
                {"datetime": rfc3339_seconds(quote.valid_until)},
                nato_minute(quote.valid_until),
            ),
            ". Nothing more is due on delivery.",
        )
    else:
        until = form(
            {"method": "post", "action": f"/c/{view.public_id}/refresh"},
            p({}, "This price is no longer held."),
            button({"type": "submit"}, "Get the current price"),
        )
    return section(
        {"class": "quote"},
        h2({}, "Delivery"),
        table({"class": "options"}, tbody({}, rows)),
        h2({}, "Your price"),
        table({"class": "breakdown"}, tbody({}, breakdown)),
        until,
        _pay_form(view, chosen, currency) if held else None,
    )


def _pay_form(view: BuyerView, chosen: StoredOption, currency: Currency) -> Html:
    if not view.takes_payments:
        return p({"class": "notice"}, "This shop can't take payments right now.")
    if view.sold_out:
        return p(
            {"class": "notice", "role": "status"},
            "There aren't enough left of something in this order. ",
            a({"href": view.session.cancel_url}, "Back to your cart"),
        )
    if not view.methods:
        return p(
            {"class": "notice"},
            "Payment isn't available for this country yet. The shop has been told.",
        )
    choices: list[Child] = []
    for number, method in enumerate(view.methods):
        choices.append(
            label(
                {"class": "method"},
                input_(
                    {
                        "type": "radio",
                        "name": "method",
                        "value": method.value,
                        "checked": number == 0,
                    }
                ),
                " ",
                METHOD_WORDS[method],
            )
        )
    ended: Child = None
    if view.attempt is not None and view.attempt.state in ENDED_WORDS:
        ended = p(
            {"class": "refused", "role": "alert"}, ENDED_WORDS[view.attempt.state]
        )
    return form(
        {"method": "post", "action": f"/c/{view.public_id}/pay", "class": "pay"},
        ended,
        fieldset({}, legend({}, "Pay with"), choices),
        input_({"type": "hidden", "name": "option", "value": chosen.key}),
        button(
            {"type": "submit"}, "Pay ", money_text(Money(chosen.total_minor, currency))
        ),
    )


def _another_way(view: BuyerView) -> Html:
    return form(
        {"method": "post", "action": f"/c/{view.public_id}/pay-another-way"},
        button({"type": "submit", "class": "secondary"}, "Pay another way"),
    )


def _paying(view: BuyerView, attempt: Attempt | None) -> Html:
    total = p(
        {},
        "Total: ",
        strong({}, money_text(attempt.amount)) if attempt is not None else None,
    )
    if attempt is None or attempt.state in (
        AttemptState.REQUESTED,
        AttemptState.AUTHORISED,
        AttemptState.CANCELLING,
    ):
        return section(
            {"class": "paying"},
            total,
            p({"class": "waiting", "role": "status"}, "Confirming your payment…"),
        )
    if attempt.state == AttemptState.NEEDS_PERSON:
        return section(
            {"class": "paying"},
            total,
            p(
                {"role": "status"},
                "We're checking your payment with the payment provider. You won't"
                " be charged twice, and you can close this page.",
            ),
        )
    action = attempt.action
    if attempt.state != AttemptState.ACTION_REQUIRED or action is None:
        return section(
            {"class": "paying"},
            total,
            p({"class": "waiting", "role": "status"}, "Confirming your payment…"),
        )
    expiry: Child = None
    if action.expires_at is not None:
        expiry = p(
            {},
            "This code works until ",
            time(
                {"datetime": rfc3339_seconds(action.expires_at)},
                nato_minute(action.expires_at),
            ),
            ".",
        )
    if action.kind == ActionKind.QR:
        return section(
            {"class": "paying"},
            total,
            p({}, "Scan this code with your banking app to pay."),
            qr_svg(action.url, "QR code to pay"),
            expiry,
            p(
                {"class": "waiting", "role": "status"},
                "This page updates by itself once you've paid.",
            ),
            _another_way(view),
        )
    # With card fields, the PSP's form appears here and our glue hides the
    # link once it is mounted; without JavaScript, or if the PSP's script
    # does not load, the link to its page stays.
    fields: Child = None
    if action.fields_secret is not None and view.card_fields is not None:
        fields = div(
            {
                "id": "card-fields",
                "class": "card-fields",
                "data-secret": action.fields_secret,
            }
        )
    return section(
        {"class": "paying"},
        total,
        fields,
        p(
            {"id": "hosted-link"},
            a({"href": action.url, "class": "button"}, "Continue to payment"),
        ),
        p(
            {"class": "waiting", "role": "status"},
            "Once you've paid, this page updates by itself.",
        ),
        _another_way(view),
    )


def _shows_card_fields(view: BuyerView) -> bool:
    """The page shows the PSP's card form: a card attempt waits on the
    buyer, and its PSP gave a secret for its fields."""
    attempt = view.attempt
    if view.session.state != SessionState.PAYING or attempt is None:
        return False
    if attempt.state != AttemptState.ACTION_REQUIRED or attempt.action is None:
        return False
    return attempt.action.fields_secret is not None


def _paid(view: BuyerView) -> Html:
    total: Child = None
    if view.attempt is not None:
        total = p({}, "Total paid: ", strong({}, money_text(view.attempt.amount)))
    return section(
        {"class": "paid"},
        h2({}, "Thank you, your order is paid"),
        total,
        p(
            {},
            f"{view.merchant_name} will send it to you. Your invoice comes from"
            f" {OUR_NAME}.",
        ),
        p({}, a({"href": view.session.return_url}, f"Back to {view.merchant_name}")),
    )


def render_buyer_page(view: BuyerView) -> Html:
    action = f"/c/{view.public_id}/address"
    state = view.session.state
    if state == SessionState.COMPLETED:
        return _page(view, _cart(view.session), _paid(view))
    if state == SessionState.PAYING:
        return _page(view, _cart(view.session), _paying(view, view.attempt))
    if state == SessionState.QUOTING:
        return _page(
            view,
            _cart(view.session),
            p(
                {"class": "waiting", "role": "status"},
                "Working out shipping, duties and taxes for your address…",
            ),
        )
    if state == SessionState.QUOTED and view.quote is not None:
        return _page(
            view,
            _cart(view.session),
            _quote(view, view.quote),
            details({}, summary({}, "Change the address"), _address_form(view, action)),
        )
    refused: Child = None
    if state == SessionState.REFUSED and view.refused is not None:
        refused = p(
            {"class": "refused", "role": "alert"},
            REFUSAL_WORDS[view.refused.code],
            " You can try another address.",
        )
    return _page(
        view,
        _cart(view.session),
        refused,
        h2({}, "Where should we send it?"),
        _address_form(view, action),
    )


def address_values(address: Address) -> dict[str, str]:
    """A stored address back into the form, to change it."""
    return {
        addresses.NAME: address.name,
        addresses.EMAIL: address.email,
        addresses.DIAL_CODE: str(address.phone_dial_code),
        addresses.PHONE: address.phone_number,
        addresses.LINE1: address.line1,
        addresses.LINE2: address.line2 or "",
        addresses.CITY: address.city,
        addresses.REGION: address.region or "",
        addresses.POSTCODE: address.postcode or "",
        addresses.COUNTRY: str(address.country),
    }

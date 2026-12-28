"""The staff quote page's HTML (docs/design-quote.md §5b): the order form,
then every shipping option on one line each, how the chosen one's price
comes to be (each part, what it is a share of, where it came from), and
why the duties and taxes are what they are. Typed functions
from the view to markup; the handler is `staff_markets.quote_page`.

`ts/staff_quote.ts` re-quotes as the form changes, by fetching this same
page and swapping `#result`; without it the form's button does the same,
and an option's name is a plain link to the page showing it."""

from dataclasses import dataclass
from datetime import date
from fractions import Fraction
from types import MappingProxyType
from typing import Final
from urllib.parse import urlencode

from conventions_core.dates import iso_day, nato_date, nato_minute
from html_builder import (
    Child,
    Html,
    a,
    button,
    code,
    div,
    fieldset,
    form,
    h1,
    h2,
    h3,
    input_,
    label,
    legend,
    li,
    option,
    p,
    rect,
    section,
    select,
    span,
    strong,
    svg,
    table,
    tbody,
    td,
    tfoot,
    th,
    thead,
    title,
    tr,
    ul,
)

from mor.carriers.records import PriceQuestion
from mor.ids import CarrierCode, DutyVendorName
from mor.markets.fx import FxMissing
from mor.markets.records import Category, Collector, Country, Standing
from mor.markets.rules import (
    Closed,
    NotListed,
    NotOpen,
    RatesMissing,
    RulesNotConfirmed,
)
from mor.money.amount import Money
from mor.money.currency import Currency, exponent
from mor.money.rounding import RoundingMode, round_fraction
from mor.quote.build import (
    CountryClosed,
    InputsMissing,
    LineRateProblem,
    LineRateRefused,
    NoCurrency,
    NoFeeRule,
    NoReturnWindow,
    NoServiceForLane,
    Part,
    PartKind,
    Quote,
    QuoteResult,
    ShippingOption,
)
from mor.quote.shipping import NotOffered, NotOfferedReason
from mor.tax.explain import CHARGE_WORDS, Explained
from mor.tax.line_rates import (
    RateNeeded,
    RateNotConfirmed,
    VendorNeedsPerson,
    VendorUnknownCode,
)
from mor.web.staff_layout import day_input, days_text, money_text, staff_page


PAGE = "/staff/markets"


@dataclass(frozen=True)
class Ask:
    """The vendor still to be asked about the order's product, and whether
    this environment has an account for it."""

    vendor: DutyVendorName
    has_account: bool


@dataclass(frozen=True)
class ReferenceRate:
    """Units of a reference currency per unit of the quote's currency."""

    currency: Currency
    per_unit: Fraction


@dataclass(frozen=True, kw_only=True)
class QuoteView:
    countries: list[Country]  # researched ones, for the country list
    origins: list[Country]  # every country in the file, for "Made in"
    categories: tuple[Category, ...]
    fields: dict[str, str]  # the form as entered
    errors: dict[str, str]  # per field: what is wrong with it
    on: date
    loaded: bool  # whether any market data is loaded
    quote: QuoteResult | None
    why: Explained | None  # the tax decision, once a country and price are given
    ask: Ask | None
    asked: bool  # the vendor or a carrier was just asked from this page
    back: str  # this page's URL, to come back to after a POST
    # From the load's exchange rates: amounts shown beside the quote's own,
    # for reading only.
    references: tuple[ReferenceRate, ...]
    # Carriers a live route needs a price from but this environment has no
    # account for: nothing can be asked.
    carriers_without_account: frozenset[CarrierCode] = frozenset()


# --- words for people --------------------------------------------------------

PART_WORDS: Final = MappingProxyType[PartKind, str](
    {
        PartKind.GOODS: "Merchant's price",
        PartKind.PSP_FEE: "Payment fee (estimate)",
        PartKind.FX: "Conversion fee",
        PartKind.MOR_MARGIN: "Our margin",
        PartKind.FREIGHT: "Freight",
        PartKind.SURCHARGE: "Surcharge",
        PartKind.FUEL: "Fuel",
        PartKind.DUTY_PAID_FEE: "Carrier's fee for paying duties",
        PartKind.DUTY: "Duty",
        PartKind.ADDITIONAL_DUTY: "Additional duty",
        PartKind.CUSTOMS_FEE: "Customs fee",
        PartKind.IMPORT_TAX: "VAT / GST",
        PartKind.OTHER_TAX: "Other tax",
    }
)

ROUNDING_WORDS: Final = MappingProxyType[RoundingMode, str](
    {
        RoundingMode.CEILING: "up",
        RoundingMode.FLOOR: "down",
        RoundingMode.HALF_EVEN: "half to even",
        RoundingMode.HALF_AWAY_FROM_ZERO: "half up",
        RoundingMode.TOWARD_ZERO: "toward zero",
        RoundingMode.AWAY_FROM_ZERO: "away from zero",
    }
)

COLLECTOR_WORDS: Final = MappingProxyType[Collector, str](
    {
        Collector.BORDER: "at the border",
        Collector.SELLER: "by us",
    }
)

NOT_OFFERED_WORDS: Final = MappingProxyType[NotOfferedReason, str](
    {
        NotOfferedReason.SERVICE_NOT_CONFIRMED: "service not confirmed",
        NotOfferedReason.CARD_NOT_IN_FORCE: "rate card not in force",
        NotOfferedReason.CARD_NOT_CONFIRMED: "rate card not confirmed",
        NotOfferedReason.NO_ZONE: "no zone for the country",
        NotOfferedReason.ZONE_NOT_CONFIRMED: "zone not confirmed",
        NotOfferedReason.OVER_WEIGHT: "too heavy",
        NotOfferedReason.PRICE_RANGE: "price is a range",
        NotOfferedReason.CATEGORY_RESTRICTED: "category restricted",
        NotOfferedReason.SURCHARGE_NOT_CONFIRMED: "a surcharge is not confirmed",
        NotOfferedReason.FUEL_UNKNOWN: "fuel rate unknown",
        NotOfferedReason.NOT_DUTY_PAID: "not duty-paid",
        NotOfferedReason.FX_MISSING: "no exchange rate",
        NotOfferedReason.CARRIER_NOT_SERVED: "the carrier does not serve it",
        NotOfferedReason.CARRIER_NEEDS_PERSON: "the carrier's answer needs a person",
        NotOfferedReason.PLACEHOLDER: "a placeholder, not offered in prod",
    }
)


@dataclass(frozen=True)
class PartGroup:
    label: str
    css_class: str  # its colour
    kinds: frozenset[PartKind]


# The groups a price is built from, in order. The carrier's fee for paying
# duties is the carrier's, so it is shipping.
GROUPS: tuple[PartGroup, ...] = (
    PartGroup("Merchant's price", "s-goods", frozenset({PartKind.GOODS})),
    PartGroup(
        "Our fees",
        "s-fees",
        frozenset({PartKind.PSP_FEE, PartKind.FX, PartKind.MOR_MARGIN}),
    ),
    PartGroup(
        "Shipping",
        "s-ship",
        frozenset(
            {
                PartKind.FREIGHT,
                PartKind.SURCHARGE,
                PartKind.FUEL,
                PartKind.DUTY_PAID_FEE,
            }
        ),
    ),
    PartGroup(
        "Duties and taxes",
        "s-tax",
        frozenset(
            {
                PartKind.DUTY,
                PartKind.ADDITIONAL_DUTY,
                PartKind.CUSTOMS_FEE,
                PartKind.IMPORT_TAX,
                PartKind.OTHER_TAX,
            }
        ),
    ),
)


def closed_text(closed: Closed) -> str:
    match closed:
        case NotListed():
            return "not in our countries file"
        case NotOpen(status=status, note=note):
            return f"{status.value}: {note}" if note else status.value
        case RulesNotConfirmed(line_nos=line_nos):
            lines = ", ".join(str(line_no) for line_no in line_nos)
            return f"its rules are not confirmed (landed_rates.csv lines {lines})"
        case RatesMissing(category=category):
            return f"no import tax recorded for {category}"


# The fields that can be marked, in form order, with their labels.
FIELD_LABELS = (
    ("country", "Ship to"),
    ("goods", "Merchant's price"),
    ("hs", "HS code"),
    ("weight", "Weight"),
    ("length", "Box"),
)


# --- the form ----------------------------------------------------------------------


def _field(
    view: QuoteView,
    name: str,
    label_text: str,
    control: Child,
    wide: bool = False,
    hint: str | None = None,
) -> Html:
    classes = "field"
    if wide:
        classes += " wide"
    # The error slot is always there, so the live update can fill or empty
    # it (`data-live`); the stylesheet marks a field whose slot has text.
    return label(
        {"class": classes},
        span({"class": "label"}, label_text),
        control,
        span({"class": "hint"}, hint) if hint is not None else None,
        span(
            {"id": f"error-{name}", "class": "error", "data-live": ""},
            view.errors.get(name, ""),
        ),
    )


def _input(view: QuoteView, name: str, placeholder: str, mode: str = "text") -> Html:
    return input_(
        {
            "name": name,
            "value": view.fields.get(name, ""),
            # "e.g.", so an example is not read as a value already entered.
            "placeholder": f"e.g. {placeholder}",
            "inputmode": mode,
            "autocomplete": "off",
        }
    )


def _form(view: QuoteView) -> Html:
    countries: list[Child] = [option({"value": ""}, "Choose a country")]
    chosen = view.fields.get("country", "")
    for country in view.countries:
        countries.append(
            option(
                {"value": str(country.iso2), "selected": country.iso2 == chosen},
                f"{country.name} ({country.iso2}) · {country.status.value}",
            )
        )
    categories: list[Child] = []
    chosen_category = view.fields.get("category", "apparel")
    for listed in view.categories:
        categories.append(
            option(
                {
                    "value": str(listed.category),
                    "selected": listed.category == chosen_category,
                },
                listed.label,
            )
        )
    origins: list[Child] = []
    chosen_origin = view.fields.get("origin", "VN").strip().upper() or "VN"
    for country in view.origins:
        origins.append(
            option(
                {"value": str(country.iso2), "selected": country.iso2 == chosen_origin},
                f"{country.name} ({country.iso2})",
            )
        )
    currencies: list[Child] = []
    chosen_currency = view.fields.get("currency", "USD")
    for currency in Currency:
        currencies.append(
            option(
                {
                    "value": currency.value,
                    "selected": currency.value == chosen_currency,
                },
                currency.value,
            )
        )
    return form(
        {"id": "order", "class": "order panel", "method": "get", "action": PAGE},
        fieldset(
            {},
            legend({}, "Order"),
            div(
                {"class": "fields"},
                _field(
                    view,
                    "country",
                    "Ship to",
                    select({"name": "country"}, countries),
                    True,
                ),
                _field(
                    view,
                    "category",
                    "Category",
                    select({"name": "category"}, categories),
                ),
                _field(
                    view,
                    "goods",
                    "Merchant's price",
                    span(
                        {"class": "pair"},
                        _input(view, "goods", "50.00", "decimal"),
                        select(
                            {"name": "currency", "aria-label": "currency"}, currencies
                        ),
                    ),
                    True,
                ),
                _field(view, "hs", "HS code", _input(view, "hs", "610910", "numeric")),
                _field(
                    view,
                    "origin",
                    "Made in (country of origin)",
                    select({"name": "origin"}, origins),
                    hint="Decides trade-agreement rates.",
                ),
                _field(
                    view,
                    "on",
                    "Rules as of",
                    day_input(view.on),
                    True,
                    hint="The market data in force that day; a later day shows"
                    " a change entered ahead.",
                ),
            ),
        ),
        fieldset(
            {},
            legend({}, "Parcel"),
            div(
                {"class": "fields"},
                _field(
                    view,
                    "weight",
                    "Weight (g)",
                    _input(view, "weight", "600", "numeric"),
                ),
                _field(
                    view,
                    "length",
                    "Box (mm): length x width x height",
                    span(
                        {"class": "box"},
                        _input(view, "length", "300", "numeric"),
                        "x",
                        input_(
                            {
                                "name": "width",
                                "value": view.fields.get("width", ""),
                                "placeholder": "e.g. 250",
                                "inputmode": "numeric",
                                "aria-label": "width (mm)",
                            }
                        ),
                        "x",
                        input_(
                            {
                                "name": "height",
                                "value": view.fields.get("height", ""),
                                "placeholder": "e.g. 50",
                                "inputmode": "numeric",
                                "aria-label": "height (mm)",
                            }
                        ),
                    ),
                    True,
                ),
            ),
        ),
        # The option shown below; a name in the options table sets it.
        input_(
            {"type": "hidden", "name": "option", "value": view.fields.get("option", "")}
        ),
        div(
            {"class": "actions"},
            # Pressed, the page also marks what is still missing (`go`).
            button({"type": "submit", "name": "go", "value": "1"}, "Quote"),
            span({"id": "live-status", "class": "live-status", "aria-live": "polite"}),
        ),
    )


# --- the result --------------------------------------------------------------------


def _ask_form(view: QuoteView) -> Html | None:
    if view.ask is None:
        return None
    if not view.ask.has_account:
        return p(
            {},
            f"There is no {view.ask.vendor} account in this environment, so it"
            " cannot be asked.",
        )
    return form(
        {"method": "post", "action": f"{PAGE}/duty_lookups"},
        input_(
            {
                "type": "hidden",
                "name": "country",
                "value": view.fields.get("country", ""),
            }
        ),
        input_(
            {"type": "hidden", "name": "origin", "value": view.fields.get("origin", "")}
        ),
        input_({"type": "hidden", "name": "hs", "value": view.fields.get("hs", "")}),
        input_({"type": "hidden", "name": "back", "value": view.back}),
        button({"type": "submit"}, f"Ask {view.ask.vendor}"),
    )


def _price_form(view: QuoteView, question: PriceQuestion) -> Html:
    parcel = question.parcel
    return form(
        {"method": "post", "action": f"{PAGE}/shipping_prices"},
        input_(
            {"type": "hidden", "name": "country", "value": str(question.destination)}
        ),
        input_({"type": "hidden", "name": "service", "value": str(question.service)}),
        input_({"type": "hidden", "name": "weight", "value": str(parcel.weight_g)}),
        input_({"type": "hidden", "name": "length", "value": str(parcel.length_mm)}),
        input_({"type": "hidden", "name": "width", "value": str(parcel.width_mm)}),
        input_({"type": "hidden", "name": "height", "value": str(parcel.height_mm)}),
        input_({"type": "hidden", "name": "back", "value": view.back}),
        button({"type": "submit"}, f"Ask {question.carrier} for {question.service}"),
    )


def _missing_notices(view: QuoteView, missing: InputsMissing) -> list[Child]:
    """What the quote waits for: the duty vendor, the carriers, or both."""
    notices: list[Child] = []
    if missing.asks:
        notices.append(
            _notice(
                "info",
                strong({}, "The vendor has not been asked about this product yet."),
                " Its duty and tax rates decide here.",
                _ask_form(view),
            )
        )
    elif missing.waiting:
        notices.append(
            _notice(
                "info",
                strong({}, "Waiting for the vendor."),
                " It was asked about this product; the worker records its"
                " answer, then this page quotes.",
            )
        )
    if missing.price_asks:
        forms: list[Child] = []
        for question in missing.price_asks:
            if question.carrier in view.carriers_without_account:
                forms.append(
                    p(
                        {},
                        f"There is no {question.carrier} account in this"
                        " environment, so it cannot be asked.",
                    )
                )
            else:
                forms.append(_price_form(view, question))
        notices.append(
            _notice(
                "info",
                strong({}, "No usable carrier price for this parcel."),
                " A live route is priced by the carrier: it is asked for this"
                " parcel, and its price is used until the account's period"
                " ends.",
                forms,
            )
        )
    elif missing.price_waiting:
        notices.append(
            _notice(
                "info",
                strong({}, "Waiting for the carrier."),
                " It was asked for this parcel's price; the worker records its"
                " answer, then this page quotes.",
            )
        )
    return notices


def _notice(kind: str, *content: Child) -> Html:
    return div({"class": f"notice {kind}"}, content)


def _refusal(view: QuoteView, quote: QuoteResult) -> Child:
    match quote:
        case Quote():
            return None
        case InputsMissing():
            return _missing_notices(view, quote)
        case CountryClosed(category=category, closed=closed):
            return _notice(
                "bad",
                strong({}, "Not sold there"),
                f" for {category}: {closed_text(closed)}.",
            )
        case NoCurrency(currency=currency):
            return _notice("bad", f"No currency we can charge in ({currency}).")
        case NoFeeRule(component=component):
            return _notice("bad", f"No fee rule for {component.value} in fees.csv.")
        case NoReturnWindow():
            return _notice("bad", "No return window for it in return_windows.csv.")
        case LineRateRefused(charge=charge, problem=problem):
            return _notice(
                "bad",
                strong({}, f"No usable {charge.value} rate: "),
                _rate_problem_text(problem),
                " See why below.",
            )
        case NoServiceForLane(not_offered=not_offered):
            return _notice(
                "bad",
                strong({}, "No shipping option can carry it."),
                table({"class": "grid"}, _not_offered_rows(not_offered, 1)),
            )
        case FxMissing(base=base, quote=wanted):
            return _notice(
                "bad",
                f"No confirmed exchange rate from {base.value} to {wanted.value}.",
            )


def _rate_problem_text(problem: LineRateProblem) -> str:
    match problem:
        case RateNeeded(reason="no_hs_code"):
            return "enter the HS code."
        case RateNeeded():
            return "we have no rate for this HS code."
        case RateNotConfirmed(line_no=line_no):
            return f"our rate is not confirmed (hs_rates.csv line {line_no})."
        case VendorUnknownCode():
            return "the vendor does not know this HS code."
        case VendorNeedsPerson(detail=detail):
            return f"the vendor's answer needs a person ({detail})."


def _not_offered_rows(items: tuple[NotOffered, ...], columns: int) -> list[Child]:
    """A table row per route that cannot carry the order: its card or live
    service, then why across `span` columns."""
    rows: list[Child] = []
    for item in items:
        rows.append(
            tr(
                {"class": "not-offered"},
                td({}, code({}, item.key)),
                td(
                    {"colspan": str(columns)},
                    f"Not offered: {NOT_OFFERED_WORDS[item.reason]} ",
                    span({"class": "muted"}, f"({item.detail})"),
                ),
            )
        )
    return rows


def _converted(money: Money, reference: ReferenceRate) -> Money:
    """`money` in a reference currency, rounded half to even: for reading."""
    major = Fraction(money.amount_minor, 10 ** exponent(money.currency))
    minor = major * reference.per_unit * 10 ** exponent(reference.currency)
    return Money(round_fraction(minor, RoundingMode.HALF_EVEN), reference.currency)


def approx_text(view: QuoteView, money: Money) -> str:
    """ "≈ 221.47 USD · 198.36 EUR", or "" with no reference currency."""
    said: list[str] = []
    for reference in view.references:
        said.append(money_text(_converted(money, reference)))
    if not said:
        return ""
    return "≈ " + " · ".join(said)


def _first_reference(view: QuoteView, money: Money) -> str:
    """The amount in the first reference currency, for a table column."""
    for reference in view.references:
        return money_text(_converted(money, reference))
    return ""


def _reference_heading(view: QuoteView) -> str:
    for reference in view.references:
        return f"≈ {reference.currency.value}"
    return ""


def _sum(parts: list[Part], currency: Currency) -> Money:
    total = 0
    for part in parts:
        total += part.amount.amount_minor
    return Money(total, currency)


def chosen_option(quote: Quote, key: str) -> ShippingOption:
    """The option asked for by its key, else the cheapest."""
    for offer in quote.options:
        if offer.key == key:
            return offer
    return quote.options[0]


def _option_href(view: QuoteView, key: str) -> str:
    """This page with the same order, showing another option."""
    params: dict[str, str] = {}
    for name, value in view.fields.items():
        if name != "option" and value:
            params[name] = value
    params["on"] = iso_day(view.on)
    params["option"] = key
    return f"{PAGE}?{urlencode(params)}"


def _option_tags(offer: ShippingOption) -> list[Child]:
    tags: list[Child] = []
    if offer.fuel_stale_since is not None:
        tags.append(
            span(
                {"class": "tag warn"},
                f"fuel rate ended {nato_date(offer.fuel_stale_since)}",
            )
        )
    if offer.standing == Standing.PLACEHOLDER:
        tags.append(span({"class": "tag warn"}, "placeholder route"))
    if offer.live is not None:
        tags.append(
            span(
                {"class": "tag"},
                f"carrier's price, used until {nato_minute(offer.live.usable_until)}",
            )
        )
        if offer.live.own is not None:
            carrier = offer.live.carrier_total
            ours = offer.live.own.total
            tags.append(
                span(
                    {"class": "tag"},
                    f"carrier {money_text(carrier)}, our card {money_text(ours)}",
                )
            )
    return tags


def _days_text(offer: ShippingOption) -> str:
    if offer.transit_days is None:
        return "unknown"
    return days_text(offer.transit_days.low, offer.transit_days.high)


def _options_table(view: QuoteView, quote: Quote, chosen: ShippingOption) -> Html:
    """Every option on one line each, cheapest first; the chosen one is
    explained below, and each name shows another."""
    rows: list[Child] = []
    for index, offer in enumerate(quote.options):
        name: list[Child] = [
            a(
                {
                    "href": _option_href(view, offer.key),
                    "data-option": offer.key,
                    "aria-current": "true" if offer is chosen else None,
                },
                offer.service_name,
            )
        ]
        if index == 0 and len(quote.options) > 1:
            name.append(span({"class": "tag good"}, "cheapest"))
        rows.append(
            tr(
                {"class": "chosen" if offer is chosen else None},
                td({}, name),
                td({}, offer.tier.value.replace("_", " ")),
                td({}, _days_text(offer)),
                td({}, _option_tags(offer)),
                td({"class": "num"}, strong({}, money_text(offer.total))),
                td({"class": "num muted"}, approx_text(view, offer.total)),
            )
        )
    return div(
        {"class": "scroll"},
        table(
            {"class": "grid options-table"},
            tr(
                {},
                th({}, "Service"),
                th({}, "Type"),
                th({}, "Delivery"),
                th({}, "Notes"),
                th({"class": "num"}, "Buyer pays"),
                th({"class": "num"}, ""),
            ),
            rows,
            # Cards that cannot carry it, greyed, with why.
            _not_offered_rows(quote.not_offered, 5),
        ),
    )


@dataclass(frozen=True)
class _Grouped:
    group: PartGroup
    parts: list[Part]


def _grouped(quote: Quote, offer: ShippingOption) -> list[_Grouped]:
    """The chosen option's parts in the order the price is built, by group;
    empty groups left out."""
    found: list[_Grouped] = []
    for group in GROUPS:
        parts: list[Part] = []
        for part in quote.goods + offer.parts:
            if part.kind in group.kinds:
                parts.append(part)
        if parts:
            found.append(_Grouped(group, parts))
    return found


def _share_bar(groups: list[_Grouped], quote: Quote, total: Money) -> Html:
    """One bar, each group's share of what the buyer pays. Drawn as SVG,
    whose widths are attributes: the CSP refuses `style` attributes."""
    pieces: list[Child] = []
    swatches: list[Child] = []
    start = Fraction(0)
    for grouped in groups:
        group = grouped.group
        amount = _sum(grouped.parts, quote.currency)
        if total.amount_minor <= 0 or amount.amount_minor <= 0:
            continue
        share = Fraction(amount.amount_minor * 100, total.amount_minor)
        percent = round_fraction(share, RoundingMode.HALF_EVEN)
        pieces.append(
            rect(
                {
                    "class": group.css_class,
                    "x": f"{float(start):.2f}",
                    "y": "0",
                    "width": f"{float(share):.2f}",
                    "height": "1",
                },
                title({}, group.label),
            )
        )
        start += share
        swatches.append(
            li(
                {},
                span({"class": f"swatch {group.css_class}"}),
                f"{group.label} {percent}%",
            )
        )
    return div(
        {"class": "shares"},
        svg(
            {
                "class": "bar",
                "viewBox": "0 0 100 1",
                "preserveAspectRatio": "none",
                "aria-hidden": "true",
            },
            pieces,
        ),
        ul({"class": "legend"}, swatches),
    )


def _part_note(part: Part) -> str:
    """Where a part's number came from and how it was rounded."""
    said = [f"from {part.source}", f"rounded {ROUNDING_WORDS[part.mode]}"]
    if part.collector is not None:
        said.append(f"paid {COLLECTOR_WORDS[part.collector]}")
    return " · ".join(said)


def _how(part: Part, lines: int) -> list[Child]:
    """How a part was reached, and where from; its order line named only
    when the order has more than one."""
    how = part.label
    if part.line is not None and lines > 1:
        how = f"line {part.line + 1}: {how}"
    return [
        span({"class": "how"}, how),
        span({"class": "note"}, _part_note(part)),
    ]


def _buildup(view: QuoteView, quote: Quote, offer: ShippingOption) -> Html:
    """How the chosen option's price comes to be: each group with its
    subtotal, each part with what it is a share of and where it came from,
    then what the buyer pays."""
    groups = _grouped(quote, offer)
    lines = 0
    for part in quote.goods:
        if part.kind == PartKind.GOODS:
            lines += 1
    body: list[Child] = []
    for number, grouped in enumerate(groups):
        group = grouped.group
        parts = grouped.parts
        subtotal = _sum(parts, quote.currency)
        sign = "" if number == 0 else "+ "
        heading: list[Child] = [
            span({"class": f"swatch {group.css_class}"}),
            " ",
            span({"class": "what"}, f"{sign}{group.label}"),
            " ",
        ]
        if len(parts) == 1:
            # One part: its group's line says how it was reached.
            heading.extend(_how(parts[0], lines))
        rows: list[Child] = [
            tr(
                {"class": "group"},
                th({"scope": "rowgroup"}, heading),
                td({"class": "num"}, money_text(subtotal)),
                td({"class": "num muted"}, _first_reference(view, subtotal)),
            )
        ]
        for part in parts:
            if len(parts) == 1:
                break  # said on the group's line
            rows.append(
                tr(
                    {"class": "part"},
                    td(
                        {},
                        span({"class": "what"}, PART_WORDS[part.kind]),
                        " ",
                        _how(part, lines),
                    ),
                    td({"class": "num"}, money_text(part.amount)),
                    td({"class": "num muted"}, _first_reference(view, part.amount)),
                )
            )
        body.append(tbody({}, rows))
    if not groups or groups[-1].group.css_class != "s-tax":
        # Said, not left out: none due is an answer too.
        none = Money(0, quote.currency)
        body.append(
            tbody(
                {},
                tr(
                    {"class": "group"},
                    th(
                        {"scope": "rowgroup"},
                        span({"class": "swatch s-tax"}),
                        " ",
                        span({"class": "what"}, "+ Duties and taxes"),
                        " ",
                        span({"class": "how"}, "none due on this order"),
                        span({"class": "note"}, "why: see Duties and taxes below"),
                    ),
                    td({"class": "num"}, money_text(none)),
                    td({"class": "num muted"}, _first_reference(view, none)),
                ),
            )
        )
    return section(
        {"class": "panel buildup"},
        h2({}, f"How {offer.service_name} comes to {money_text(offer.total)}"),
        _share_bar(groups, quote, offer.total),
        div(
            {"class": "scroll"},
            table(
                {"class": "build"},
                thead(
                    {},
                    tr(
                        {},
                        th({}, "Part"),
                        th({"class": "num"}, quote.currency.value),
                        th({"class": "num"}, _reference_heading(view)),
                    ),
                ),
                body,
                tfoot(
                    {},
                    tr(
                        {"class": "total"},
                        th({}, "= Buyer pays"),
                        td({"class": "num"}, money_text(offer.total)),
                        td({"class": "num muted"}, _first_reference(view, offer.total)),
                    ),
                ),
            ),
        ),
    )


def _quote_block(view: QuoteView, quote: Quote) -> list[Child]:
    count = len(quote.options)
    plural = "s" if count != 1 else ""
    blocks: list[Child] = [
        h2(
            {},
            f"{count} shipping option{plural}, paid in {quote.currency.value}",
        )
    ]
    if view.references:
        blocks.append(
            p(
                {"class": "muted"},
                f"The buyer pays in {quote.currency.value}. Amounts after ≈ are"
                " converted at the market data's exchange rates, for reading only.",
            )
        )
    if quote.placeholders:
        blocks.append(
            _notice(
                "warn",
                strong({}, "Placeholder numbers in this quote: "),
                ", ".join(quote.placeholders),
                ". Prod refuses to quote on a placeholder.",
            )
        )
    chosen = chosen_option(quote, view.fields.get("option", ""))
    blocks.append(_options_table(view, quote, chosen))
    blocks.append(_buildup(view, quote, chosen))
    return blocks


def _duties_panel(why: Explained, ask: Child) -> Html:
    """Who collects each duty and tax and at what rate: a summary, one row
    per charge, then the data rows that decided it, folded."""
    summary: list[Child] = []
    for sentence in why.summary:
        summary.append(p({}, sentence))
    rows: list[Child] = []
    for charge in why.charges:
        rate: list[Child] = [charge.rate or "none"]
        if charge.problem is not None:
            rate.append(span({"class": "note bad"}, charge.problem))
        for missed in charge.missed:
            rate.append(span({"class": "note"}, missed))
        own: Child = ""
        if charge.own is not None:
            if charge.own.differs:
                own = span({"class": "tag warn"}, charge.own.text)
            else:
                own = charge.own.text
        rows.append(
            tr(
                {},
                td({}, strong({}, CHARGE_WORDS[charge.charge])),
                td({}, charge.collected),
                td({}, rate),
                td({}, charge.says or ""),
                td({}, own),
            )
        )
    listing: Child = None
    if rows:
        listing = div(
            {"class": "scroll"},
            table(
                {"class": "grid duties"},
                tr(
                    {},
                    th({}, "Charge"),
                    th({}, "Collected"),
                    th({}, "Rate"),
                    th({}, "Who says so"),
                    th({}, "Our own data"),
                ),
                rows,
            ),
        )
    sources: Child = None
    if why.rows:
        lines: list[Child] = []
        for row in why.rows:
            lines.append(
                tr(
                    {},
                    td({}, row.where),
                    td({}, row.says),
                    td({}, row.research or ""),
                )
            )
        sources = section(
            {},
            h3({}, "The data rows used"),
            div(
                {"class": "scroll"},
                table(
                    {"class": "grid sources"},
                    tr(
                        {},
                        th({}, "Where"),
                        th({}, "What it says"),
                        th({}, "Research"),
                    ),
                    lines,
                ),
            ),
        )
    return section(
        {"class": "panel duties-panel"},
        h2({}, "Duties and taxes: who collects them, and at what rate"),
        div({"class": "duties-summary"}, summary),
        listing,
        ask,
        sources,
    )


def _result(view: QuoteView) -> Html:
    blocks: list[Child] = []
    if not view.loaded:
        blocks.append(
            _notice(
                "warn",
                "No market data loaded yet: run `python -m mor.markets.load --write`.",
            )
        )
    elif view.errors:
        names: list[str] = []
        for name, field_name in FIELD_LABELS:
            if name in view.errors:
                names.append(field_name)
        blocks.append(
            _notice("bad", f"Fix the fields marked above: {', '.join(names)}.")
        )
    elif view.why is None:
        blocks.append(
            p(
                {"class": "muted"},
                "Choose a country and enter a price; add a parcel weight to see"
                " the shipping options and the full price.",
            )
        )
    if view.asked:
        blocks.append(
            _notice("info", "Asked. The worker sends the question; reload in a moment.")
        )
    if view.quote is not None:
        if isinstance(view.quote, Quote):
            blocks.append(_quote_block(view, view.quote))
        else:
            blocks.append(_refusal(view, view.quote))
    elif view.why is not None:
        blocks.append(
            p({"class": "muted"}, "Add a parcel weight to see the shipping options.")
        )
    if view.why is not None:
        ask = _ask_form(view) if view.quote is None else None
        blocks.append(_duties_panel(view.why, ask))
    return section({"id": "result"}, blocks)


def render_quote_page(view: QuoteView) -> Html:
    return staff_page(
        "Quote",
        PAGE,
        ("staff_quote.js",),
        h1({}, "Quote an order"),
        p(
            {"class": "muted"},
            "What a buyer would pay, from the market data in force: every"
            " shipping option with each part of its price.",
        ),
        _form(view),
        _result(view),
    )

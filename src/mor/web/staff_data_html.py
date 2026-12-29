"""The staff pages beside the quote (docs/design-quote.md §5b): how vendor
answers compare with our own rows, and the market data in force (the
loads, what the newest changed, each researched country's answer).
`ts/table_filter.ts` adds a filter over their tables; without it every
row shows."""

from dataclasses import dataclass
from datetime import date, datetime
from types import MappingProxyType
from typing import Final

from conventions_core.dates import nato_date, nato_minute
from html_builder import (
    Child,
    Html,
    button,
    code,
    details,
    div,
    form,
    h1,
    h2,
    input_,
    label,
    li,
    option,
    p,
    section,
    select,
    span,
    summary,
    table,
    td,
    th,
    tr,
    ul,
)

from mor.carriers.prices import LivePriceRow
from mor.carriers.records import PriceState
from mor.duties.lookups import Agreement, AnswerRow, Comparison
from mor.ids import GoodsCategory
from mor.markets.changes import percent_text, value_text
from mor.markets.records import LandedRate, MarketSet, MarketStatus
from mor.markets.rules import Open, country_rules
from mor.markets.store import LoadRow
from mor.money.amount import Money
from mor.web.staff_layout import day_input, money_text, staff_page
from mor.web.staff_quote_html import closed_text


ANSWERS_PAGE = "/staff/markets/answers"
DATA_PAGE = "/staff/markets/data"

COMPARISON_WORDS: Final = MappingProxyType[Comparison, str](
    {
        "differs": "differs",
        "not_a_rate": "not a plain rate",
        "own_none": "we had no row",
        "agrees": "agrees",
    }
)


def _filters(filtered: str, only_class: str, only_label: str) -> Html:
    """A text filter and a "only these rows" box over the table
    whose HTML id is `filtered`; hidden until
    the script shows them, since they need it."""
    return div(
        {"class": "filters", "hidden": True, "data-filters": filtered},
        input_(
            {
                "type": "search",
                "placeholder": "Filter rows",
                "aria-label": "Filter rows",
            }
        ),
        label({}, input_({"type": "checkbox", "value": only_class}), only_label),
        span({"class": "muted", "data-count": ""}),
    )


# --- vendor answers ------------------------------------------------------------


def _agreement_table(rows: list[Agreement]) -> Html:
    if not rows:
        return p({"class": "muted"}, "No vendor answers yet.")
    lines: list[Child] = []
    for row in rows:
        lines.append(
            tr(
                {},
                td({}, code({}, row.destination)),
                td({}, row.charge.value),
                td({"class": "num"}, str(row.matched)),
                td({"class": "num"}, str(row.differed)),
                td({"class": "num"}, str(row.own_none)),
                td({"class": "num"}, str(row.not_a_rate)),
            )
        )
    return div(
        {"class": "scroll"},
        table(
            {"class": "grid"},
            tr(
                {},
                th({}, "Country"),
                th({}, "Charge"),
                th({"class": "num"}, "Agreed"),
                th({"class": "num"}, "Differed"),
                th({"class": "num"}, "We had no row"),
                th({"class": "num"}, "Not a plain rate"),
            ),
            lines,
        ),
    )


def _answers_table(rows: list[AnswerRow]) -> list[Html] | None:
    if not rows:
        return None
    lines: list[Child] = []
    for row in rows:
        ours = "none"
        if row.own_rate is not None and row.own_line_no is not None:
            ours = f"{percent_text(row.own_rate)} (hs_rates.csv line {row.own_line_no})"
        said = row.formula
        if row.note is not None:
            said = f"{said}; note: {row.note}"
        lines.append(
            tr(
                {"class": row.comparison},
                td({}, code({}, row.destination)),
                td({}, row.origin),
                td({}, code({}, row.hs_code)),
                td({}, row.charge.value),
                td({}, f"{row.vendor}: {said}"),
                td({}, ours),
                td({}, COMPARISON_WORDS[row.comparison]),
                td({}, nato_minute(row.answered_at)),
            )
        )
    return [
        _filters("answers", "differs", "differences only"),
        div(
            {"class": "scroll"},
            table(
                {"id": "answers", "class": "grid"},
                tr(
                    {},
                    th({}, "Country"),
                    th({}, "Origin"),
                    th({}, "HS code"),
                    th({}, "Charge"),
                    th({}, "Vendor said"),
                    th({}, "Our row"),
                    th({}, ""),
                    th({}, "Answered"),
                ),
                lines,
            ),
        ),
    ]


PRICE_STATE_WORDS: Final = MappingProxyType[PriceState, str](
    {
        PriceState.REQUESTED: "asking",
        PriceState.ANSWERED: "priced",
        PriceState.NOT_SERVED: "not served",
        PriceState.NEEDS_PERSON: "needs a person",
    }
)


def _difference(row: LivePriceRow) -> Money | None:
    """The carrier's price less our card's, both in the carrier's currency."""
    if row.total is None or row.own is None:
        return None
    return Money(
        row.total.amount_minor - row.own.total.amount_minor, row.total.currency
    )


def _prices_table(rows: list[LivePriceRow], now: datetime) -> list[Html] | None:
    if not rows:
        return None
    differing: list[LivePriceRow] = []
    rest: list[LivePriceRow] = []
    for row in rows:
        difference = _difference(row)
        if difference is not None and difference.amount_minor != 0:
            differing.append(row)
        else:
            rest.append(row)
    lines: list[Child] = []
    for row in differing + rest:
        question = row.question
        parcel = question.parcel
        difference = _difference(row)
        ours = "no card prices it"
        if row.own is not None:
            ours = f"{money_text(row.own.total)} ({row.own.rate_card})"
        said = PRICE_STATE_WORDS[row.state]
        if row.total is not None:
            said = money_text(row.total)
        elif row.detail:
            said = f"{said}: {row.detail}"
        until = ""
        if row.usable_until is not None:
            until = nato_minute(row.usable_until)
            if row.usable_until <= now:
                until += " (expired)"
        lines.append(
            tr(
                {
                    "class": "differs"
                    if difference is not None and difference.amount_minor
                    else None
                },
                td({}, code({}, question.destination)),
                td({}, f"{question.carrier} {question.service}"),
                td(
                    {},
                    f"{parcel.weight_g} g, {parcel.length_mm}x{parcel.width_mm}"
                    f"x{parcel.height_mm} mm",
                ),
                td({}, said),
                td({}, ours),
                td(
                    {"class": "num"},
                    "" if difference is None else money_text(difference),
                ),
                td({}, "" if row.finished_at is None else nato_minute(row.finished_at)),
                td({}, until),
                td({"class": "num"}, str(row.calls)),
            )
        )
    return [
        _filters("prices", "differs", "differences only"),
        div(
            {"class": "scroll"},
            table(
                {"id": "prices", "class": "grid"},
                tr(
                    {},
                    th({}, "Country"),
                    th({}, "Carrier"),
                    th({}, "Parcel"),
                    th({}, "Carrier said"),
                    th({}, "Our card"),
                    th({"class": "num"}, "Difference"),
                    th({}, "Answered"),
                    th({}, "Used until"),
                    th({"class": "num"}, "Calls"),
                ),
                lines,
            ),
        ),
    ]


def render_answers_page(
    agreement: list[Agreement],
    answers: list[AnswerRow],
    prices: list[LivePriceRow],
    now: datetime,
) -> Html:
    return staff_page(
        "Vendor answers",
        ANSWERS_PAGE,
        h1({}, "Vendor answers against our own rows"),
        p(
            {"class": "muted"},
            "Every rate a duty vendor gave, beside our own row in force when"
            " it came. A country moves from vendor to own_first when its rows"
            " hold up here.",
        ),
        section({}, h2({}, "Per country and charge"), _agreement_table(agreement)),
        section(
            {},
            h2({}, "Each answer, differences first"),
            _answers_table(answers) or p({"class": "muted"}, "None yet."),
        ),
        section(
            {},
            h2({}, "Live carrier prices against our cards, differences first"),
            p(
                {"class": "muted"},
                "Each price a carrier gave, beside what our own card for the same"
                " service charged for that parcel when it came (freight, the"
                " surcharges that always apply, and fuel). How long a price is"
                " used is a setting on the carrier's account.",
            ),
            _prices_table(prices, now) or p({"class": "muted"}, "None yet."),
        ),
        scripts=("table_filter.js",),
    )


# --- market data -----------------------------------------------------------------


@dataclass(frozen=True, kw_only=True)
class DataView:
    loads: list[LoadRow]
    market: MarketSet | None
    changes: list[str]
    category: GoodsCategory
    on: date


def _rate_text(rate: LandedRate) -> str:
    place = rate.scope.country or rate.scope.group or ""
    band = rate.band.value
    if rate.limit is not None:
        band = f"{band} {value_text(rate.limit)}"
    started = ""
    if rate.effective_from is not None:
        started = f", from {nato_date(rate.effective_from)}"
    return (
        f"{rate.charge.value}: {value_text(rate.amount)}, {rate.collector.value},"
        f" {band} [{place}, {rate.status.value}{started}]"
    )


def _loads_table(loads: list[LoadRow]) -> Html:
    if not loads:
        return p({}, "No loads yet: run `python -m mor.markets.load --write`.")
    rows: list[Child] = []
    for index, load in enumerate(loads):
        rows.append(
            tr(
                {},
                td({}, nato_minute(load.loaded_at)),
                td({}, code({}, load.git_commit)),
                td({}, code({}, str(load.id))),
                td({}, span({"class": "tag good"}, "in force") if index == 0 else ""),
            )
        )
    return div(
        {"class": "scroll"},
        table(
            {"class": "grid"},
            tr({}, th({}, "Loaded"), th({}, "Git commit"), th({}, "Load"), th({}, "")),
            rows,
        ),
    )


def _changes(view: DataView) -> Html:
    if len(view.loads) < 2:
        return p({"class": "muted"}, "The first load: nothing to compare with.")
    if not view.changes:
        return p({"class": "muted"}, "No differences.")
    items: list[Child] = []
    for line in view.changes:
        items.append(li({}, code({}, line)))
    return details(
        {},
        summary({}, f"{len(view.changes)} changes against the load before"),
        ul({}, items),
    )


def _country_rows(view: DataView) -> list[Child]:
    rows: list[Child] = []
    if view.market is None:
        return rows
    for country in view.market.countries:
        if country.status == MarketStatus.NOT_ASSESSED:
            continue
        answer = country_rules(view.market, country.iso2, view.category, view.on)
        rates: list[Child] = []
        if isinstance(answer, Open):
            for candidates in answer.candidates.values():
                for rate in candidates:
                    rates.append(li({}, _rate_text(rate)))
            said: Child = span({"class": "tag good"}, "open")
        else:
            said = closed_text(answer)
        rows.append(
            tr(
                {"class": "open" if isinstance(answer, Open) else "closed"},
                td({}, code({}, country.iso2)),
                td({}, country.name),
                td({}, said),
                td({}, ul({}, rates) if rates else ""),
            )
        )
    return rows


def _filter_form(view: DataView) -> Html:
    options: list[Child] = []
    if view.market is not None:
        for category in view.market.categories:
            options.append(
                option(
                    {
                        "value": str(category.category),
                        "selected": category.category == view.category,
                    },
                    category.label,
                )
            )
    return form(
        {"method": "get", "action": DATA_PAGE, "class": "filters"},
        label({}, "Category ", select({"name": "category"}, options)),
        label({}, "on ", day_input(view.on)),
        button({"type": "submit"}, "Show"),
    )


def render_data_page(view: DataView) -> Html:
    return staff_page(
        "Market data",
        DATA_PAGE,
        h1({}, "Market data in force"),
        p(
            {"class": "muted"},
            "Edit docs/markets/ and run `python -m mor.markets.load --write`"
            " to change it.",
        ),
        section({}, h2({}, "Loads"), _loads_table(view.loads)),
        section({}, h2({}, "What the newest load changed"), _changes(view)),
        section(
            {},
            h2({}, f"Countries on {nato_date(view.on)}"),
            _filter_form(view),
            p(
                {"class": "muted"},
                "Researched countries only. Open means a quote may be made; the"
                " rates are those in force, most specific first.",
            ),
            _filters("countries", "open", "open only"),
            div(
                {"class": "scroll"},
                table(
                    {"id": "countries", "class": "grid"},
                    tr(
                        {},
                        th({}, "Code"),
                        th({}, "Country"),
                        th({}, "Answer"),
                        th({}, "Rates in force"),
                    ),
                    _country_rows(view),
                ),
            ),
        ),
        scripts=("table_filter.js",),
    )

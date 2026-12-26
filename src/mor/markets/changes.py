"""What a new load changes against the one in force, for a person to read
before it is written (docs/design-quote.md §2). Pure. Rows are matched by
their natural key; a landed rate by place, category, charge, collector,
band and start date, never by its line in the file, which moves when rows
are inserted above it. A changed row lists only the fields that changed,
written as people read them (9%, 400.00 SGD, 01-Jul-2026)."""

from collections.abc import Callable, Hashable, Sequence
from dataclasses import dataclass
from datetime import date
from enum import StrEnum
from fractions import Fraction
from types import MappingProxyType
from typing import Final

from conventions_core.dates import nato_date

from mor.ids import CountryCode, GroupCode
from mor.markets.records import (
    Base,
    CardRate,
    CardZone,
    Category,
    Country,
    DutySource,
    FeeRule,
    FxRate,
    Group,
    HsRate,
    LandedRate,
    Limit,
    MarketSet,
    Percent,
    PerLine,
    PerParcel,
    Preference,
    RateCard,
    Registration,
    ReturnService,
    ReturnWindow,
    Scope,
    Service,
    ServiceRestriction,
    ShippingRoute,
    Surcharge,
    Transit,
    Undeliverable,
)
from mor.money.amount import Money, format_major


def describe_changes(old: MarketSet | None, new: MarketSet) -> list[str]:
    if old is None:
        return [
            f"first load: {len(new.countries)} countries, {len(new.groups)} groups,"
            f" {len(new.categories)} categories, {len(new.landed_rates)} landed"
            f" rates, {len(new.registrations)} registrations,"
            f" {len(new.fx_rates)} FX rates, {len(new.hs_rates)} HS rates,"
            f" {len(new.duty_sources)} duty sources, {len(new.services)} services,"
            f" {len(new.rate_cards)} rate cards, {len(new.rates)} weight rates,"
            f" {len(new.surcharges)} surcharges, {len(new.routes)} shipping routes,"
            f" {len(new.fees)} fee rules,"
            f" {len(new.return_windows)} return windows,"
            f" {len(new.undeliverable)} undeliverable rules,"
            f" {len(new.return_services)} return services"
        ]
    lines: list[str] = []
    lines.extend(
        _table(
            "category", old.categories, new.categories, _category_key, _category_fields
        )
    )
    lines.extend(
        _table("country", old.countries, new.countries, _country_key, _country_fields)
    )
    lines.extend(_table("group", old.groups, new.groups, _group_key, _group_fields))
    lines.extend(
        _table(
            "landed rate",
            old.landed_rates,
            new.landed_rates,
            _landed_key,
            _landed_fields,
        )
    )
    lines.extend(
        _table(
            "registration",
            old.registrations,
            new.registrations,
            _registration_key,
            _registration_fields,
        )
    )
    lines.extend(_table("FX rate", old.fx_rates, new.fx_rates, _fx_key, _fx_fields))
    lines.extend(_table("HS rate", old.hs_rates, new.hs_rates, _hs_key, _hs_fields))
    lines.extend(
        _table(
            "duty source",
            old.duty_sources,
            new.duty_sources,
            _duty_source_key,
            _duty_source_fields,
        )
    )
    lines.extend(
        _table("service", old.services, new.services, _service_key, _service_fields)
    )
    lines.extend(
        _table("rate card", old.rate_cards, new.rate_cards, _card_key, _card_fields)
    )
    lines.extend(_table("zone", old.zones, new.zones, _zone_key, _zone_fields))
    lines.extend(
        _table("weight rate", old.rates, new.rates, _card_rate_key, _card_rate_fields)
    )
    lines.extend(
        _table(
            "surcharge",
            old.surcharges,
            new.surcharges,
            _surcharge_key,
            _surcharge_fields,
        )
    )
    lines.extend(
        _table("transit", old.transit, new.transit, _transit_key, _transit_fields)
    )
    lines.extend(
        _table(
            "restriction",
            old.restrictions,
            new.restrictions,
            _restriction_key,
            _restriction_fields,
        )
    )
    lines.extend(
        _table("shipping route", old.routes, new.routes, _route_key, _route_fields)
    )
    lines.extend(_table("fee rule", old.fees, new.fees, _fee_key, _fee_fields))
    lines.extend(
        _table(
            "return window",
            old.return_windows,
            new.return_windows,
            _return_window_key,
            _return_window_fields,
        )
    )
    lines.extend(
        _table(
            "undeliverable rule",
            old.undeliverable,
            new.undeliverable,
            _undeliverable_key,
            _undeliverable_fields,
        )
    )
    lines.extend(
        _table(
            "return service",
            old.return_services,
            new.return_services,
            _return_service_key,
            _return_service_fields,
        )
    )
    return lines


def _service_key(row: Service) -> Hashable:
    return row.code


def _card_key(row: RateCard) -> Hashable:
    return row.code


def _zone_key(row: CardZone) -> Hashable:
    return f"{row.rate_card} {row.destination}"


def _card_rate_key(row: CardRate) -> Hashable:
    return f"{row.rate_card} zone {row.zone} {decimal_text(row.weight_kg)} kg"


def _surcharge_key(row: Surcharge) -> Hashable:
    card = row.rate_card or "every card"
    places = " ".join(row.destinations) or "everywhere"
    return f"{row.service} {card} {row.name} {places}"


def _transit_key(row: Transit) -> Hashable:
    return f"{row.service} {row.scope.country or row.scope.group}"


def _restriction_key(row: ServiceRestriction) -> Hashable:
    return f"{row.service} {row.category}"


def _route_key(row: ShippingRoute) -> Hashable:
    return f"{row.scope.country or row.scope.group} {row.service}"


def _fee_key(row: FeeRule) -> Hashable:
    place = "default"
    if row.scope is not None:
        place = row.scope.country or row.scope.group or ""
    return f"{row.component.value} {place} from {nato_date(row.effective_from)}"


def _return_window_key(row: ReturnWindow) -> Hashable:
    place = "default"
    if row.scope is not None:
        place = row.scope.country or row.scope.group or ""
    return f"{place} from {nato_date(row.effective_from)}"


def _undeliverable_key(row: Undeliverable) -> Hashable:
    place = "everywhere"
    if row.scope is not None:
        place = row.scope.country or row.scope.group or ""
    return f"{row.service} {place}"


def _return_service_key(row: ReturnService) -> Hashable:
    leaves_from = row.leaves_from.country or row.leaves_from.group
    return f"{row.service} {leaves_from} to {row.goes_to.country or row.goes_to.group}"


def _category_key(row: Category) -> Hashable:
    return row.category


def _country_key(row: Country) -> Hashable:
    return row.iso2


def _group_key(row: Group) -> Hashable:
    return row.code


def _registration_key(row: Registration) -> Hashable:
    return f"{row.country} {row.scheme}"


def _fx_key(row: FxRate) -> Hashable:
    return f"{row.base.value}/{row.quote.value}"


def _hs_key(rate: HsRate) -> Hashable:
    place = rate.scope.country or rate.scope.group
    origin = rate.origin or "any origin"
    agreement = rate.preference.agreement if rate.preference else "standard"
    started = ""
    if rate.effective_from is not None:
        started = f" from {nato_date(rate.effective_from)}"
    return (
        f"{place}, HS {rate.hs_prefix}, {rate.charge.value}, {origin},"
        f" {agreement}{started}"
    )


def _duty_source_key(row: DutySource) -> Hashable:
    return row.country


def _landed_key(rate: LandedRate) -> Hashable:
    place = rate.scope.country or rate.scope.group
    category = rate.category or "every category"
    started = ""
    if rate.effective_from is not None:
        started = f" from {nato_date(rate.effective_from)}"
    return (
        f"{place}, {category}, {rate.charge.value}, {rate.collector.value},"
        f" {rate.band.value}{started}"
    )


@dataclass(frozen=True)
class _Field:
    name: str
    value: object
    text: str


def _f(name: str, value: object) -> _Field:
    return _Field(name=name, value=value, text=value_text(value))


def _percent(name: str, rate: Fraction) -> _Field:
    return _Field(name=name, value=rate, text=percent_text(rate))


def _places(name: str, places: tuple[CountryCode | GroupCode, ...]) -> _Field:
    return _Field(name=name, value=places, text=" ".join(places) or "everywhere")


# Each table's fields, in column order. `line_no` is left out: it says where a
# row sits, not what it says, so a move is no change.


def _category_fields(row: Category) -> list[_Field]:
    return [
        _f("category", row.category),
        _f("label", row.label),
        _f("hs_prefixes", " ".join(row.hs_prefixes)),
    ]


def _country_fields(row: Country) -> list[_Field]:
    return [
        _f("iso2", row.iso2),
        _f("name", row.name),
        _f("currency", row.currency),
        _f("status", row.status),
        _f("status_note", row.status_note),
    ]


def _group_fields(row: Group) -> list[_Field]:
    return [
        _f("code", row.code),
        _f("label", row.label),
        _f("kind", row.kind),
        _Field(name="members", value=row.members, text=" ".join(row.members)),
    ]


def _landed_fields(row: LandedRate) -> list[_Field]:
    return [
        _f("scope", row.scope),
        _f("category", row.category),
        _f("charge", row.charge),
        _f("collector", row.collector),
        _f("band", row.band),
        _f("limit", row.limit),
        _f("amount", row.amount),
        _f("effective_from", row.effective_from),
        _f("status", row.status),
        _f("source", row.source),
        _f("source_url", row.source_url),
    ]


def _hs_fields(row: HsRate) -> list[_Field]:
    return [
        _f("scope", row.scope),
        _f("hs_prefix", row.hs_prefix),
        _f("charge", row.charge),
        _f("origin", row.origin),
        _f("preference", row.preference),
        _percent("rate", row.rate),
        _f("effective_from", row.effective_from),
        _f("status", row.status),
        _f("source", row.source),
        _f("source_url", row.source_url),
    ]


def _duty_source_fields(row: DutySource) -> list[_Field]:
    return [_f("country", row.country), _f("mode", row.mode), _f("vendor", row.vendor)]


def _registration_fields(row: Registration) -> list[_Field]:
    return [
        _f("country", row.country),
        _f("scheme", row.scheme),
        _f("number", row.number),
        _f("effective_from", row.effective_from),
    ]


def _fx_fields(row: FxRate) -> list[_Field]:
    return [
        _f("base", row.base),
        _f("quote", row.quote),
        _f("rate", row.rate),
        _f("as_of", row.as_of),
        _f("status", row.status),
        _f("source", row.source),
    ]


def _service_fields(row: Service) -> list[_Field]:
    return [
        _f("code", row.code),
        _f("carrier", row.carrier),
        _f("name", row.name),
        _f("origin", row.origin),
        _f("tier", row.tier),
        _f("duties_paid", row.duties_paid),
        _f("volumetric_divisor", row.volumetric_divisor),
        _f("max_weight_kg", row.max_weight_kg),
        _f("status", row.status),
    ]


def _card_fields(row: RateCard) -> list[_Field]:
    return [
        _f("code", row.code),
        _f("service", row.service),
        _f("currency", row.currency),
        _f("effective_from", row.effective_from),
        _f("effective_to", row.effective_to),
        _f("fuel", row.fuel),
        _f("status", row.status),
        _f("source", row.source),
    ]


def _zone_fields(row: CardZone) -> list[_Field]:
    return [
        _f("rate_card", row.rate_card),
        _f("destination", row.destination),
        _f("zone", row.zone),
        _f("status", row.status),
    ]


def _card_rate_fields(row: CardRate) -> list[_Field]:
    return [
        _f("rate_card", row.rate_card),
        _f("zone", row.zone),
        _f("weight_kg", row.weight_kg),
        _f("amount_minor", row.amount_minor),
        _f("amount_max_minor", row.amount_max_minor),
    ]


def _surcharge_fields(row: Surcharge) -> list[_Field]:
    rate = _f("rate", None)
    if row.rate is not None:
        rate = _percent("rate", row.rate)
    return [
        _f("service", row.service),
        _f("rate_card", row.rate_card),
        _f("name", row.name),
        _f("basis", row.basis),
        rate,
        _f("amount_minor", row.amount_minor),
        _f("min_amount_minor", row.min_amount_minor),
        _f("currency", row.currency),
        _f("trigger", row.trigger),
        _places("destinations", row.destinations),
        _f("fuel_applies", row.fuel_applies),
        _f("valid_until", row.valid_until),
        _f("status", row.status),
        _f("source", row.source),
    ]


def _transit_fields(row: Transit) -> list[_Field]:
    return [
        _f("service", row.service),
        _f("scope", row.scope),
        _f("days_min", row.days_min),
        _f("days_max", row.days_max),
        _f("status", row.status),
    ]


def _restriction_fields(row: ServiceRestriction) -> list[_Field]:
    return [
        _f("service", row.service),
        _f("category", row.category),
        _f("rule", row.rule),
        _f("status", row.status),
    ]


def _route_fields(row: ShippingRoute) -> list[_Field]:
    return [
        _f("scope", row.scope),
        _f("service", row.service),
        _f("rate_card", row.rate_card),
        _f("source", row.source),
        _f("standing", row.standing),
    ]


def _fee_fields(row: FeeRule) -> list[_Field]:
    return [
        _f("component", row.component),
        _f("scope", row.scope),
        _percent("rate", row.rate),
        _f("fixed", row.fixed),
        _f("effective_from", row.effective_from),
        _f("standing", row.standing),
        _f("source", row.source),
    ]


def _return_window_fields(row: ReturnWindow) -> list[_Field]:
    return [
        _f("scope", row.scope),
        _f("days", row.days),
        _f("effective_from", row.effective_from),
        _f("standing", row.standing),
        _f("source", row.source),
    ]


def _undeliverable_fields(row: Undeliverable) -> list[_Field]:
    return [
        _f("service", row.service),
        _f("scope", row.scope),
        _f("outcome", row.outcome),
        _f("status", row.status),
        _f("source", row.source),
    ]


def _return_service_fields(row: ReturnService) -> list[_Field]:
    return [
        _f("service", row.service),
        _f("leaves_from", row.leaves_from),
        _f("goes_to", row.goes_to),
        _f("standing", row.standing),
        _f("source", row.source),
    ]


def _table[R](
    name: str,
    old: Sequence[R],
    new: Sequence[R],
    key: Callable[[R], Hashable],
    fields_of: Callable[[R], list[_Field]],
) -> list[str]:
    before: dict[Hashable, R] = {}
    for row in old:
        before[key(row)] = row
    after: dict[Hashable, R] = {}
    for row in new:
        after[key(row)] = row
    lines: list[str] = []
    for row_key, row in after.items():
        if row_key not in before:
            lines.append(f"+ {name} {row_key}: {_record_text(fields_of(row))}")
            continue
        changed = _changed_fields(fields_of(before[row_key]), fields_of(row))
        if changed:
            lines.append(f"~ {name} {row_key}: {'; '.join(changed)}")
    for row_key, row in before.items():
        if row_key not in after:
            lines.append(f"- {name} {row_key}: {_record_text(fields_of(row))}")
    return lines


def _changed_fields(old: list[_Field], new: list[_Field]) -> list[str]:
    changed: list[str] = []
    for before, after in zip(old, new, strict=True):
        if before.value != after.value:
            changed.append(f"{after.name} {before.text} -> {after.text}")
    return changed


def _record_text(row: list[_Field]) -> str:
    parts: list[str] = []
    for field in row:
        parts.append(f"{field.name} {field.text}")
    return "; ".join(parts)


def value_text(value: object) -> str:
    """A field's value as a person reads it."""
    match value:
        case None:
            return "none"
        case StrEnum():
            return value.value
        case Money():
            return f"{format_major(value)} {value.currency.value}"
        case Fraction():
            return decimal_text(value)
        case date():
            return nato_date(value)
        case Limit(amount=amount, basis=basis):
            return f"{value_text(amount)} on {basis.value}"
        case Percent(rate=rate, base=base):
            return f"{percent_text(rate)} of {base.value}"
        case PerLine(amount=amount):
            return f"{value_text(amount)} per line"
        case PerParcel(amount=amount):
            return f"{value_text(amount)} per parcel"
        case Preference(agreement=agreement, conditions=conditions):
            needs: list[str] = []
            for condition in conditions:
                needs.append(condition.value)
            if not needs:
                return agreement
            return f"{agreement} (needs {', '.join(sorted(needs))})"
        case Scope(country=country, group=group):
            if country:
                return str(country)
            if group:
                return str(group)
            return "none"
        case _:
            return str(value)


# What a percentage is of, for a person. "The price" is the merchant's
# price with its share of our fees: what customs values.
BASE_WORDS: Final = MappingProxyType[Base, str](
    {
        Base.GOODS: "the price with fees",
        Base.GOODS_PLUS_FREIGHT: "the price with fees + freight",
        Base.GOODS_FREIGHT_DUTY: "the price with fees + freight + duty",
    }
)


def percent_text(rate: Fraction) -> str:
    """12.5% from Fraction(1, 8); exact rates that are not a short decimal
    are written as a fraction of a percent."""
    percent = rate * 100
    if percent.denominator == 1:
        return f"{percent.numerator}%"
    for places in range(1, 5):
        scaled = percent * 10**places
        if scaled.denominator == 1:
            whole, rest = divmod(scaled.numerator, 10**places)
            return f"{whole}.{rest:0{places}d}%"
    return f"{percent.numerator}/{percent.denominator}%"


def decimal_text(value: Fraction) -> str:
    """25600 or 1.4309 when the fraction has a short decimal; else n/d."""
    if value.denominator == 1:
        return str(value.numerator)
    for places in range(1, 9):
        scaled = value * 10**places
        if scaled.denominator == 1:
            whole, rest = divmod(scaled.numerator, 10**places)
            return f"{whole}.{rest:0{places}d}"
    return f"{value.numerator}/{value.denominator}"

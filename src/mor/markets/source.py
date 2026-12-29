"""Read `docs/markets/` into a `MarketSet` (docs/design-quote.md §2). Every
value is parsed and every reference checked here, so a load either gets a
complete, consistent set or a list of errors naming file, line and
problem. Nothing is guessed: a value that does not parse is an error.

The research script (`scripts/markets.py check`) checks the same files for
people; this is the check for what quoting relies on.
"""

import csv
import io
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
from enum import StrEnum
from fractions import Fraction
from pathlib import Path

from conventions_core.dates import parse_iso_day

from mor.ids import (
    CarrierCode,
    CountryCode,
    DutyVendorName,
    GoodsCategory,
    GroupCode,
    HsCode,
    RateCardCode,
    ServiceCode,
    TaxNumber,
    ZoneCode,
)
from mor.markets.changes import hs_key, landed_key, surcharge_key
from mor.markets.records import (
    Amount,
    Band,
    Base,
    CardFuel,
    CardRate,
    CardZone,
    Category,
    Charge,
    Collector,
    Country,
    DutiesPaid,
    DutyMode,
    DutySource,
    FeeComponent,
    FeeRule,
    FuelApplies,
    FxRate,
    Group,
    GroupKind,
    HsRate,
    LandedRate,
    Limit,
    LimitBasis,
    MarketSet,
    MarketStatus,
    Percent,
    PerLine,
    PerParcel,
    Preference,
    PreferenceCondition,
    PriceSource,
    RateCard,
    Registration,
    ResearchStatus,
    RestrictionRule,
    ReturnService,
    ReturnWindow,
    Scope,
    Service,
    ServiceRestriction,
    ServiceTier,
    ShippingRoute,
    Standing,
    Surcharge,
    SurchargeBasis,
    SurchargeTrigger,
    Transit,
    Undeliverable,
    UndeliverableOutcome,
)
from mor.money.amount import Money
from mor.money.currency import Currency, currency_of


FILES = (
    "categories",
    "countries",
    "groups",
    "landed_rates",
    "registrations",
    "fx_rates",
    "hs_rates",
    "duty_sources",
    "services",
    "rate_cards",
    "zones",
    "rates",
    "surcharges",
    "transit",
    "service_restrictions",
    "shipping_routes",
    "fees",
    "return_windows",
    "undeliverable",
    "return_services",
)

_ISO2 = re.compile(r"[A-Z]{2}")
_INTEGER = re.compile(r"[0-9]+")
_DECIMAL = re.compile(r"[0-9]+(\.[0-9]+)?")
_VENDOR_NAME = re.compile(r"[a-z][a-z0-9_]*")
_HS_PREFIX = re.compile(r"[0-9]{2,10}")

type Row = Mapping[str, str]


@dataclass(frozen=True)
class SourceError:
    file: str
    line_no: int  # 1 is the header; 0 is the file as a whole
    problem: str


def error_text(error: SourceError) -> str:
    """The error as the loader prints it."""
    return f"{error.file}.csv line {error.line_no}: {error.problem}"


@dataclass(frozen=True)
class At:
    """Where a field is read: its file, line and row."""

    file: str
    line_no: int
    row: Row


@dataclass(frozen=True)
class Unparsed:
    """A field that did not parse; its error is already recorded."""


def read_texts(directory: Path) -> dict[str, str] | list[SourceError]:
    texts: dict[str, str] = {}
    errors: list[SourceError] = []
    for name in FILES:
        path = directory / f"{name}.csv"
        try:
            texts[name] = path.read_text(encoding="utf-8")
        except OSError as error:
            errors.append(SourceError(name, 0, f"cannot read: {error.strerror}"))
    if errors:
        return errors
    return texts


def parse(texts: Mapping[str, str]) -> MarketSet | list[SourceError]:
    errors: list[SourceError] = []
    countries = _countries(texts["countries"], errors)
    country_codes: set[CountryCode] = set()
    for country in countries:
        country_codes.add(country.iso2)
    market = MarketSet(
        categories=tuple(_categories(texts["categories"], errors)),
        countries=tuple(countries),
        groups=tuple(_groups(texts["groups"], errors)),
        landed_rates=tuple(_landed_rates(texts["landed_rates"], country_codes, errors)),
        registrations=tuple(_registrations(texts["registrations"], errors)),
        fx_rates=tuple(_fx_rates(texts["fx_rates"], errors)),
        hs_rates=tuple(_hs_rates(texts["hs_rates"], country_codes, errors)),
        duty_sources=tuple(_duty_sources(texts["duty_sources"], errors)),
        services=tuple(_services(texts["services"], errors)),
        rate_cards=tuple(_rate_cards(texts["rate_cards"], errors)),
        zones=tuple(_zones(texts["zones"], errors)),
        rates=tuple(_card_rates(texts["rates"], errors)),
        surcharges=tuple(_surcharges(texts["surcharges"], country_codes, errors)),
        transit=tuple(_transit(texts["transit"], country_codes, errors)),
        restrictions=tuple(_restrictions(texts["service_restrictions"], errors)),
        routes=tuple(_routes(texts["shipping_routes"], country_codes, errors)),
        fees=tuple(_fees(texts["fees"], country_codes, errors)),
        return_windows=tuple(
            _return_windows(texts["return_windows"], country_codes, errors)
        ),
        undeliverable=tuple(
            _undeliverable(texts["undeliverable"], country_codes, errors)
        ),
        return_services=tuple(
            _return_services(texts["return_services"], country_codes, errors)
        ),
    )
    _check_references(market, errors)
    if errors:
        return errors
    return market


# --- fields -------------------------------------------------------------------


def _rows(file: str, text: str, errors: list[SourceError]) -> list[At]:
    rows: list[At] = []
    try:
        reader = csv.DictReader(io.StringIO(text, newline=""))
        for line_no, raw in enumerate(reader, start=2):
            row: dict[str, str] = {}
            for key, value in raw.items():
                if isinstance(key, str) and isinstance(value, str):
                    row[key] = value.strip()
            rows.append(At(file, line_no, row))
    except csv.Error as error:
        errors.append(SourceError(file, 0, f"not CSV: {error}"))
    return rows


def _fail(errors: list[SourceError], at: At, problem: str) -> None:
    errors.append(SourceError(at.file, at.line_no, problem))


def _text(errors: list[SourceError], at: At, column: str) -> str | Unparsed:
    value = at.row.get(column)
    if value is None:
        _fail(errors, at, f"no column {column!r}")
        return Unparsed()
    return value


def _required(errors: list[SourceError], at: At, column: str) -> str | Unparsed:
    value = _text(errors, at, column)
    if value == "":
        _fail(errors, at, f"{column} is empty")
        return Unparsed()
    return value


def _iso2(errors: list[SourceError], at: At, column: str) -> CountryCode | Unparsed:
    value = _required(errors, at, column)
    if isinstance(value, Unparsed):
        return value
    if not _ISO2.fullmatch(value):
        _fail(errors, at, f"{column} {value!r} is not an ISO 3166 code")
        return Unparsed()
    return CountryCode(value)


def _currency(errors: list[SourceError], at: At, column: str) -> Currency | Unparsed:
    value = _required(errors, at, column)
    if isinstance(value, Unparsed):
        return value
    currency = currency_of(value)
    if currency is not None:
        return currency
    _fail(errors, at, f"{column} {value!r} is not a currency we support")
    return Unparsed()


def _minor(errors: list[SourceError], at: At, column: str) -> int | Unparsed:
    value = _required(errors, at, column)
    if isinstance(value, Unparsed):
        return value
    if not _INTEGER.fullmatch(value):
        _fail(errors, at, f"{column} {value!r} is not a whole number")
        return Unparsed()
    return int(value)


def _decimal(errors: list[SourceError], at: At, column: str) -> Fraction | Unparsed:
    value = _required(errors, at, column)
    if isinstance(value, Unparsed):
        return value
    if not _DECIMAL.fullmatch(value):
        _fail(errors, at, f"{column} {value!r} is not a decimal number")
        return Unparsed()
    return Fraction(value)


def _day(errors: list[SourceError], at: At, column: str) -> date | Unparsed:
    value = _required(errors, at, column)
    if isinstance(value, Unparsed):
        return value
    day = parse_iso_day(value)
    if day is None:
        _fail(errors, at, f"{column} {value!r} is not a date (YYYY-MM-DD)")
        return Unparsed()
    return day


def _choice[E: StrEnum](
    errors: list[SourceError], at: At, column: str, options: type[E]
) -> E | Unparsed:
    value = _required(errors, at, column)
    if isinstance(value, Unparsed):
        return value
    for option in options:
        if option.value == value:
            return option
    allowed = ", ".join(option.value for option in options)
    _fail(errors, at, f"{column} {value!r} is not one of: {allowed}")
    return Unparsed()


# --- files --------------------------------------------------------------------


def _category_prefixes(
    errors: list[SourceError], at: At
) -> tuple[HsCode, ...] | Unparsed:
    """Separated by spaces, in order; none where a code does not settle it."""
    text = _text(errors, at, "hs_prefixes")
    if isinstance(text, Unparsed):
        return text
    prefixes: list[HsCode] = []
    for prefix in text.split():
        if not _HS_PREFIX.fullmatch(prefix):
            _fail(errors, at, f"hs_prefixes: {prefix!r} is not 2 to 10 digits")
            return Unparsed()
        prefixes.append(HsCode(prefix))
    return tuple(sorted(prefixes))


def _categories(text: str, errors: list[SourceError]) -> list[Category]:
    parsed: list[Category] = []
    for at in _rows("categories", text, errors):
        category = _required(errors, at, "category")
        label = _required(errors, at, "label")
        prefixes = _category_prefixes(errors, at)
        if (
            isinstance(category, Unparsed)
            or isinstance(label, Unparsed)
            or isinstance(prefixes, Unparsed)
        ):
            continue
        parsed.append(Category(GoodsCategory(category), label, prefixes))
    return parsed


def _countries(text: str, errors: list[SourceError]) -> list[Country]:
    parsed: list[Country] = []
    for at in _rows("countries", text, errors):
        iso2 = _iso2(errors, at, "iso2")
        name = _required(errors, at, "name")
        currency = _text(errors, at, "currency")
        status = _choice(errors, at, "market_status", MarketStatus)
        note = _text(errors, at, "status_note")
        if (
            isinstance(iso2, str)
            and isinstance(name, str)
            and isinstance(currency, str)
            and isinstance(status, MarketStatus)
            and isinstance(note, str)
        ):
            parsed.append(
                Country(
                    iso2=iso2,
                    name=name,
                    currency=currency or None,
                    status=status,
                    status_note=note,
                )
            )
    return parsed


def _groups(text: str, errors: list[SourceError]) -> list[Group]:
    parsed: list[Group] = []
    for at in _rows("groups", text, errors):
        code = _required(errors, at, "group")
        label = _required(errors, at, "label")
        kind = _choice(errors, at, "kind", GroupKind)
        members = _text(errors, at, "members")
        if (
            isinstance(code, str)
            and isinstance(label, str)
            and isinstance(kind, GroupKind)
            and isinstance(members, str)
        ):
            # Member order means nothing; sorted, as the database returns it.
            parsed.append(
                Group(
                    code=GroupCode(code),
                    label=label,
                    kind=kind,
                    members=tuple(
                        CountryCode(iso2) for iso2 in sorted(members.split())
                    ),
                )
            )
    return parsed


def _landed_rates(
    text: str, country_codes: set[CountryCode], errors: list[SourceError]
) -> list[LandedRate]:
    """A row's `country` is a country if the countries file lists it, else a
    group (EU looks like a country code, but is a group)."""
    parsed: list[LandedRate] = []
    for at in _rows("landed_rates", text, errors):
        place = _required(errors, at, "country")
        category = _text(errors, at, "category")
        charge = _choice(errors, at, "charge", Charge)
        collector = _choice(errors, at, "collected", Collector)
        band = _choice(errors, at, "applies", Band)
        limit = _limit(errors, at, band)
        amount = _amount(errors, at)
        effective_from: date | None | Unparsed = None
        if at.row.get("effective_from", ""):
            effective_from = _day(errors, at, "effective_from")
        status = _choice(errors, at, "status", ResearchStatus)
        source = _text(errors, at, "source")
        source_url = _text(errors, at, "source_url")
        if (
            isinstance(place, Unparsed)
            or isinstance(category, Unparsed)
            or isinstance(charge, Unparsed)
            or isinstance(collector, Unparsed)
            or isinstance(band, Unparsed)
            or isinstance(limit, Unparsed)
            or isinstance(amount, Unparsed)
            or isinstance(effective_from, Unparsed)
            or isinstance(status, Unparsed)
            or isinstance(source, Unparsed)
            or isinstance(source_url, Unparsed)
        ):
            continue
        if place in country_codes:
            scope = Scope(CountryCode(place), None)
        else:
            scope = Scope(None, GroupCode(place))
        parsed.append(
            LandedRate(
                line_no=at.line_no,
                scope=scope,
                category=GoodsCategory(category) if category else None,
                charge=charge,
                collector=collector,
                band=band,
                limit=limit,
                amount=amount,
                effective_from=effective_from,
                status=status,
                source=source,
                source_url=source_url,
            )
        )
    return parsed


def _limit(
    errors: list[SourceError], at: At, band: Band | Unparsed
) -> Limit | None | Unparsed:
    """The band's limit, or None for an `always` band."""
    if isinstance(band, Unparsed):
        return band
    if band == Band.ALWAYS:
        for column in ("limit_minor", "limit_currency", "limit_basis"):
            if at.row.get(column, ""):
                _fail(errors, at, f"{column} is set on an `always` band")
                return Unparsed()
        return None
    amount = _minor(errors, at, "limit_minor")
    currency = _currency(errors, at, "limit_currency")
    basis = _choice(errors, at, "limit_basis", LimitBasis)
    if (
        isinstance(amount, Unparsed)
        or isinstance(currency, Unparsed)
        or isinstance(basis, Unparsed)
    ):
        return Unparsed()
    return Limit(Money(amount, currency), basis)


def _amount(errors: list[SourceError], at: At) -> Amount | Unparsed:
    basis = at.row.get("basis", "")
    match basis:
        case "percent":
            rate = _decimal(errors, at, "rate_percent")
            base = _choice(errors, at, "base", Base)
            if isinstance(rate, Unparsed) or isinstance(base, Unparsed):
                return Unparsed()
            return Percent(rate / 100, base)
        case "per_line" | "per_parcel":
            minor = _minor(errors, at, "amount_minor")
            currency = _currency(errors, at, "currency")
            if isinstance(minor, Unparsed) or isinstance(currency, Unparsed):
                return Unparsed()
            if basis == "per_line":
                return PerLine(Money(minor, currency))
            return PerParcel(Money(minor, currency))
        case _:
            _fail(
                errors,
                at,
                f"basis {basis!r} is not one of: percent, per_line, per_parcel",
            )
            return Unparsed()


def _registrations(text: str, errors: list[SourceError]) -> list[Registration]:
    parsed: list[Registration] = []
    for at in _rows("registrations", text, errors):
        country = _iso2(errors, at, "country")
        scheme = _required(errors, at, "scheme")
        number = _required(errors, at, "number")
        effective_from = _day(errors, at, "effective_from")
        if (
            isinstance(country, str)
            and isinstance(scheme, str)
            and isinstance(number, str)
            and isinstance(effective_from, date)
        ):
            parsed.append(
                Registration(
                    country=country,
                    scheme=scheme,
                    number=TaxNumber(number),
                    effective_from=effective_from,
                )
            )
    return parsed


def _fx_rates(text: str, errors: list[SourceError]) -> list[FxRate]:
    parsed: list[FxRate] = []
    for at in _rows("fx_rates", text, errors):
        base = _currency(errors, at, "base")
        quote = _currency(errors, at, "quote")
        rate = _decimal(errors, at, "rate")
        as_of = _day(errors, at, "as_of")
        status = _choice(errors, at, "status", ResearchStatus)
        source = _required(errors, at, "source")
        if isinstance(rate, Fraction) and rate == 0:
            _fail(errors, at, "rate is zero")
            continue
        if (
            isinstance(base, Currency)
            and isinstance(quote, Currency)
            and isinstance(rate, Fraction)
            and isinstance(as_of, date)
            and isinstance(status, ResearchStatus)
            and isinstance(source, str)
        ):
            parsed.append(
                FxRate(
                    base=base,
                    quote=quote,
                    rate=rate,
                    as_of=as_of,
                    status=status,
                    source=source,
                )
            )
    return parsed


def _hs_rates(
    text: str, country_codes: set[CountryCode], errors: list[SourceError]
) -> list[HsRate]:
    parsed: list[HsRate] = []
    for at in _rows("hs_rates", text, errors):
        place = _required(errors, at, "country")
        prefix = _required(errors, at, "hs_prefix")
        if isinstance(prefix, str) and not _HS_PREFIX.fullmatch(prefix):
            _fail(errors, at, f"hs_prefix {prefix!r} is not 2 to 10 digits")
            prefix = Unparsed()
        charge = _choice(errors, at, "charge", Charge)
        origin: CountryCode | None | Unparsed = None
        if at.row.get("origin", ""):
            origin = _iso2(errors, at, "origin")
        preference = _preference(errors, at, origin)
        rate = _decimal(errors, at, "rate_percent")
        effective_from: date | None | Unparsed = None
        if at.row.get("effective_from", ""):
            effective_from = _day(errors, at, "effective_from")
        status = _choice(errors, at, "status", ResearchStatus)
        source = _text(errors, at, "source")
        source_url = _text(errors, at, "source_url")
        if (
            isinstance(place, Unparsed)
            or isinstance(prefix, Unparsed)
            or isinstance(charge, Unparsed)
            or isinstance(origin, Unparsed)
            or isinstance(preference, Unparsed)
            or isinstance(rate, Unparsed)
            or isinstance(effective_from, Unparsed)
            or isinstance(status, Unparsed)
            or isinstance(source, Unparsed)
            or isinstance(source_url, Unparsed)
        ):
            continue
        if place in country_codes:
            scope = Scope(CountryCode(place), None)
        else:
            scope = Scope(None, GroupCode(place))
        parsed.append(
            HsRate(
                line_no=at.line_no,
                scope=scope,
                hs_prefix=HsCode(prefix),
                charge=charge,
                origin=origin,
                preference=preference,
                rate=rate / 100,
                effective_from=effective_from,
                status=status,
                source=source,
                source_url=source_url,
            )
        )
    return parsed


def _preference(
    errors: list[SourceError], at: At, origin: CountryCode | None | Unparsed
) -> Preference | None | Unparsed:
    """A trade agreement's rate: an agreement, the origin it is for, and
    conditions from the closed list. No agreement: the standard rate."""
    agreement = at.row.get("agreement", "")
    words = at.row.get("conditions", "").split()
    if not agreement:
        if words:
            _fail(errors, at, "conditions without an agreement")
            return Unparsed()
        return None
    if origin is None:
        _fail(errors, at, f"agreement {agreement} without the origin it is for")
        return Unparsed()
    conditions: set[PreferenceCondition] = set()
    for word in words:
        found: PreferenceCondition | None = None
        for condition in PreferenceCondition:
            if condition.value == word:
                found = condition
        if found is None:
            allowed = ", ".join(condition.value for condition in PreferenceCondition)
            _fail(errors, at, f"condition {word!r} is not one of: {allowed}")
            return Unparsed()
        conditions.add(found)
    return Preference(agreement, frozenset(conditions))


def _duty_sources(text: str, errors: list[SourceError]) -> list[DutySource]:
    parsed: list[DutySource] = []
    for at in _rows("duty_sources", text, errors):
        country = _iso2(errors, at, "country")
        mode = _choice(errors, at, "mode", DutyMode)
        vendor = _text(errors, at, "vendor")
        if isinstance(mode, Unparsed) or isinstance(vendor, Unparsed):
            continue
        if mode == DutyMode.OWN_ONLY and vendor != "":
            _fail(errors, at, "own_only names no vendor")
            continue
        if mode != DutyMode.OWN_ONLY and not _VENDOR_NAME.fullmatch(vendor):
            _fail(errors, at, f"{mode.value} needs a vendor name (a-z, 0-9, _)")
            continue
        if isinstance(country, str):
            parsed.append(
                DutySource(country, mode, DutyVendorName(vendor) if vendor else None)
            )
    return parsed


def _optional_decimal(
    errors: list[SourceError], at: At, column: str
) -> Fraction | None | Unparsed:
    if at.row.get(column, "") == "":
        return None
    return _decimal(errors, at, column)


def _optional_minor(
    errors: list[SourceError], at: At, column: str
) -> int | None | Unparsed:
    if at.row.get(column, "") == "":
        return None
    return _minor(errors, at, column)


def _optional_day(
    errors: list[SourceError], at: At, column: str
) -> date | None | Unparsed:
    if at.row.get(column, "") == "":
        return None
    return _day(errors, at, column)


def _place(
    errors: list[SourceError], at: At, column: str, country_codes: set[CountryCode]
) -> Scope | Unparsed:
    """A country if the countries file lists it, else a group (checked
    against the groups with the other references)."""
    place = _required(errors, at, column)
    if isinstance(place, Unparsed):
        return place
    if place in country_codes:
        return Scope(CountryCode(place), None)
    return Scope(None, GroupCode(place))


def _places(
    text: str, country_codes: set[CountryCode]
) -> tuple[CountryCode | GroupCode, ...]:
    """Places separated by spaces, each read as `_place` reads one."""
    places: list[CountryCode | GroupCode] = []
    for place in text.split():
        if place in country_codes:
            places.append(CountryCode(place))
        else:
            places.append(GroupCode(place))
    return tuple(places)


def _services(text: str, errors: list[SourceError]) -> list[Service]:
    parsed: list[Service] = []
    for at in _rows("services", text, errors):
        code = _required(errors, at, "service")
        carrier = _required(errors, at, "carrier")
        name = _required(errors, at, "name")
        origin = _iso2(errors, at, "origin")
        tier = _choice(errors, at, "tier", ServiceTier)
        duties_paid = _choice(errors, at, "ddp", DutiesPaid)
        divisor = _optional_minor(errors, at, "volumetric_divisor")
        max_weight = _optional_decimal(errors, at, "max_weight_kg")
        status = _choice(errors, at, "status", ResearchStatus)
        if divisor == 0:
            _fail(errors, at, "volumetric_divisor is zero")
            continue
        if (
            isinstance(code, str)
            and isinstance(carrier, str)
            and isinstance(name, str)
            and isinstance(origin, str)
            and isinstance(tier, ServiceTier)
            and isinstance(duties_paid, DutiesPaid)
            and not isinstance(divisor, Unparsed)
            and not isinstance(max_weight, Unparsed)
            and isinstance(status, ResearchStatus)
        ):
            parsed.append(
                Service(
                    code=ServiceCode(code),
                    carrier=CarrierCode(carrier),
                    name=name,
                    origin=origin,
                    tier=tier,
                    duties_paid=duties_paid,
                    volumetric_divisor=divisor,
                    max_weight_kg=max_weight,
                    status=status,
                )
            )
    return parsed


def _rate_cards(text: str, errors: list[SourceError]) -> list[RateCard]:
    parsed: list[RateCard] = []
    for at in _rows("rate_cards", text, errors):
        code = _required(errors, at, "rate_card")
        service = _required(errors, at, "service")
        currency = _currency(errors, at, "currency")
        effective_from = _optional_day(errors, at, "effective_from")
        effective_to = _optional_day(errors, at, "effective_to")
        fuel = _choice(errors, at, "fuel", CardFuel)
        status = _choice(errors, at, "status", ResearchStatus)
        source = _text(errors, at, "source")
        if (
            isinstance(code, str)
            and isinstance(service, str)
            and isinstance(currency, Currency)
            and not isinstance(effective_from, Unparsed)
            and not isinstance(effective_to, Unparsed)
            and isinstance(fuel, CardFuel)
            and isinstance(status, ResearchStatus)
            and isinstance(source, str)
        ):
            parsed.append(
                RateCard(
                    code=RateCardCode(code),
                    service=ServiceCode(service),
                    currency=currency,
                    effective_from=effective_from,
                    effective_to=effective_to,
                    fuel=fuel,
                    status=status,
                    source=source,
                )
            )
    return parsed


def _zones(text: str, errors: list[SourceError]) -> list[CardZone]:
    parsed: list[CardZone] = []
    for at in _rows("zones", text, errors):
        card = _required(errors, at, "rate_card")
        destination = _iso2(errors, at, "destination")
        zone = _required(errors, at, "zone")
        status = _choice(errors, at, "status", ResearchStatus)
        if (
            isinstance(card, str)
            and isinstance(destination, str)
            and isinstance(zone, str)
            and isinstance(status, ResearchStatus)
        ):
            parsed.append(
                CardZone(
                    rate_card=RateCardCode(card),
                    destination=destination,
                    zone=ZoneCode(zone),
                    status=status,
                )
            )
    return parsed


def _card_rates(text: str, errors: list[SourceError]) -> list[CardRate]:
    parsed: list[CardRate] = []
    for at in _rows("rates", text, errors):
        card = _required(errors, at, "rate_card")
        zone = _required(errors, at, "zone")
        weight = _decimal(errors, at, "weight_kg")
        amount = _minor(errors, at, "amount_minor")
        amount_max = _optional_minor(errors, at, "amount_max_minor")
        if weight == 0:
            _fail(errors, at, "weight_kg is zero")
            continue
        if (
            isinstance(card, str)
            and isinstance(zone, str)
            and isinstance(weight, Fraction)
            and isinstance(amount, int)
            and not isinstance(amount_max, Unparsed)
        ):
            parsed.append(
                CardRate(
                    rate_card=RateCardCode(card),
                    zone=ZoneCode(zone),
                    weight_kg=weight,
                    amount_minor=amount,
                    amount_max_minor=amount_max,
                )
            )
    return parsed


def _surcharges(
    text: str, country_codes: set[CountryCode], errors: list[SourceError]
) -> list[Surcharge]:
    parsed: list[Surcharge] = []
    for at in _rows("surcharges", text, errors):
        service = _required(errors, at, "service")
        card = _text(errors, at, "rate_card")
        name = _required(errors, at, "surcharge")
        basis = _choice(errors, at, "basis", SurchargeBasis)
        percent = _optional_decimal(errors, at, "rate_percent")
        amount = _optional_minor(errors, at, "amount_minor")
        minimum = _optional_minor(errors, at, "min_amount_minor")
        currency = _currency(errors, at, "currency")
        trigger = _choice(errors, at, "trigger", SurchargeTrigger)
        destinations = _text(errors, at, "destinations")
        fuel_applies = _choice(errors, at, "fuel_applies", FuelApplies)
        valid_until = _optional_day(errors, at, "valid_until")
        status = _choice(errors, at, "status", ResearchStatus)
        source = _text(errors, at, "source")
        if (
            isinstance(service, Unparsed)
            or isinstance(card, Unparsed)
            or isinstance(name, Unparsed)
            or isinstance(basis, Unparsed)
            or isinstance(percent, Unparsed)
            or isinstance(amount, Unparsed)
            or isinstance(minimum, Unparsed)
            or isinstance(currency, Unparsed)
            or isinstance(trigger, Unparsed)
            or isinstance(destinations, Unparsed)
            or isinstance(fuel_applies, Unparsed)
            or isinstance(valid_until, Unparsed)
            or isinstance(status, Unparsed)
            or isinstance(source, Unparsed)
        ):
            continue
        rate = percent / 100 if percent is not None else None
        parsed.append(
            Surcharge(
                line_no=at.line_no,
                service=ServiceCode(service),
                rate_card=RateCardCode(card) if card else None,
                name=name,
                basis=basis,
                rate=rate,
                amount_minor=amount,
                min_amount_minor=minimum,
                currency=currency,
                trigger=trigger,
                destinations=_places(destinations, country_codes),
                fuel_applies=fuel_applies,
                valid_until=valid_until,
                status=status,
                source=source,
            )
        )
    return parsed


def _transit(
    text: str, country_codes: set[CountryCode], errors: list[SourceError]
) -> list[Transit]:
    parsed: list[Transit] = []
    for at in _rows("transit", text, errors):
        service = _required(errors, at, "service")
        scope = _place(errors, at, "destination", country_codes)
        days_min = _minor(errors, at, "days_min")
        days_max = _minor(errors, at, "days_max")
        status = _choice(errors, at, "status", ResearchStatus)
        if (
            isinstance(service, str)
            and isinstance(scope, Scope)
            and isinstance(days_min, int)
            and isinstance(days_max, int)
            and isinstance(status, ResearchStatus)
        ):
            if days_min > days_max:
                _fail(errors, at, "days_min is above days_max")
                continue
            parsed.append(
                Transit(
                    service=ServiceCode(service),
                    scope=scope,
                    days_min=days_min,
                    days_max=days_max,
                    status=status,
                )
            )
    return parsed


def _restrictions(text: str, errors: list[SourceError]) -> list[ServiceRestriction]:
    parsed: list[ServiceRestriction] = []
    for at in _rows("service_restrictions", text, errors):
        service = _required(errors, at, "service")
        category = _required(errors, at, "category")
        rule = _choice(errors, at, "rule", RestrictionRule)
        status = _choice(errors, at, "status", ResearchStatus)
        if (
            isinstance(service, str)
            and isinstance(category, str)
            and isinstance(rule, RestrictionRule)
            and isinstance(status, ResearchStatus)
        ):
            parsed.append(
                ServiceRestriction(
                    service=ServiceCode(service),
                    category=GoodsCategory(category),
                    rule=rule,
                    status=status,
                )
            )
    return parsed


def _routes(
    text: str, country_codes: set[CountryCode], errors: list[SourceError]
) -> list[ShippingRoute]:
    parsed: list[ShippingRoute] = []
    for at in _rows("shipping_routes", text, errors):
        scope = _place(errors, at, "destination", country_codes)
        service = _required(errors, at, "service")
        card_text = at.row.get("rate_card", "")
        card = RateCardCode(card_text) if card_text else None
        source = _choice(errors, at, "source", PriceSource)
        standing = _choice(errors, at, "standing", Standing)
        if isinstance(source, PriceSource):
            match source:
                case PriceSource.OWN_TABLE:
                    if card is None:
                        problem = "own_table needs a rate_card"
                        errors.append(SourceError(at.file, at.line_no, problem))
                case PriceSource.CARRIER_API:
                    if card is not None:
                        problem = "carrier_api is priced by the carrier: no rate_card"
                        errors.append(SourceError(at.file, at.line_no, problem))
        if (
            isinstance(scope, Scope)
            and isinstance(service, str)
            and isinstance(source, PriceSource)
            and isinstance(standing, Standing)
        ):
            parsed.append(
                ShippingRoute(
                    scope=scope,
                    service=ServiceCode(service),
                    rate_card=card,
                    source=source,
                    standing=standing,
                )
            )
    return parsed


def _fees(
    text: str, country_codes: set[CountryCode], errors: list[SourceError]
) -> list[FeeRule]:
    parsed: list[FeeRule] = []
    for at in _rows("fees", text, errors):
        component = _choice(errors, at, "component", FeeComponent)
        scope: Scope | None | Unparsed = None
        if at.row.get("country", ""):
            scope = _place(errors, at, "country", country_codes)
        percent = _decimal(errors, at, "percent")
        fixed: Money | None | Unparsed = None
        if at.row.get("fixed_minor", "") or at.row.get("currency", ""):
            fixed_minor = _minor(errors, at, "fixed_minor")
            currency = _currency(errors, at, "currency")
            fixed = Unparsed()
            if isinstance(fixed_minor, int) and isinstance(currency, Currency):
                fixed = Money(fixed_minor, currency)
        effective_from = _day(errors, at, "effective_from")
        standing = _choice(errors, at, "standing", Standing)
        source = _required(errors, at, "source")
        if (
            isinstance(component, FeeComponent)
            and not isinstance(scope, Unparsed)
            and isinstance(percent, Fraction)
            and not isinstance(fixed, Unparsed)
            and isinstance(effective_from, date)
            and isinstance(standing, Standing)
            and isinstance(source, str)
        ):
            parsed.append(
                FeeRule(
                    line_no=at.line_no,
                    component=component,
                    scope=scope,
                    rate=percent / 100,
                    fixed=fixed,
                    effective_from=effective_from,
                    standing=standing,
                    source=source,
                )
            )
    return parsed


def _return_windows(
    text: str, country_codes: set[CountryCode], errors: list[SourceError]
) -> list[ReturnWindow]:
    parsed: list[ReturnWindow] = []
    for at in _rows("return_windows", text, errors):
        scope: Scope | None | Unparsed = None
        if at.row.get("country", ""):
            scope = _place(errors, at, "country", country_codes)
        days = _minor(errors, at, "days")
        if days == 0:
            _fail(errors, at, "days is at least 1")
        effective_from = _day(errors, at, "effective_from")
        standing = _choice(errors, at, "standing", Standing)
        source = _required(errors, at, "source")
        if (
            not isinstance(scope, Unparsed)
            and isinstance(days, int)
            and isinstance(effective_from, date)
            and isinstance(standing, Standing)
            and isinstance(source, str)
        ):
            parsed.append(
                ReturnWindow(
                    line_no=at.line_no,
                    scope=scope,
                    days=days,
                    effective_from=effective_from,
                    standing=standing,
                    source=source,
                )
            )
    return parsed


def _undeliverable(
    text: str, country_codes: set[CountryCode], errors: list[SourceError]
) -> list[Undeliverable]:
    parsed: list[Undeliverable] = []
    for at in _rows("undeliverable", text, errors):
        service = _required(errors, at, "service")
        scope: Scope | None | Unparsed = None
        if at.row.get("destination", ""):
            scope = _place(errors, at, "destination", country_codes)
        outcome = _choice(errors, at, "outcome", UndeliverableOutcome)
        status = _choice(errors, at, "status", ResearchStatus)
        source = _required(errors, at, "source")
        if (
            isinstance(service, str)
            and not isinstance(scope, Unparsed)
            and isinstance(outcome, UndeliverableOutcome)
            and isinstance(status, ResearchStatus)
            and isinstance(source, str)
        ):
            parsed.append(
                Undeliverable(
                    line_no=at.line_no,
                    service=ServiceCode(service),
                    scope=scope,
                    outcome=outcome,
                    status=status,
                    source=source,
                )
            )
    return parsed


def _return_services(
    text: str, country_codes: set[CountryCode], errors: list[SourceError]
) -> list[ReturnService]:
    parsed: list[ReturnService] = []
    for at in _rows("return_services", text, errors):
        service = _required(errors, at, "service")
        leaves_from = _place(errors, at, "leaves_from", country_codes)
        goes_to = _place(errors, at, "goes_to", country_codes)
        standing = _choice(errors, at, "standing", Standing)
        source = _required(errors, at, "source")
        if (
            isinstance(service, str)
            and isinstance(leaves_from, Scope)
            and isinstance(goes_to, Scope)
            and isinstance(standing, Standing)
            and isinstance(source, str)
        ):
            parsed.append(
                ReturnService(
                    line_no=at.line_no,
                    service=ServiceCode(service),
                    leaves_from=leaves_from,
                    goes_to=goes_to,
                    standing=standing,
                    source=source,
                )
            )
    return parsed


# --- references -----------------------------------------------------------------


def _check_references(market: MarketSet, errors: list[SourceError]) -> None:
    """Every name a row uses exists in the set, and keys are unique."""
    categories: set[GoodsCategory] = set()
    prefixes: set[HsCode] = set()
    for category in market.categories:
        if category.category in categories:
            errors.append(SourceError("categories", 0, f"{category.category} twice"))
        categories.add(category.category)
        for prefix in category.hs_prefixes:
            if prefix in prefixes:
                errors.append(SourceError("categories", 0, f"HS {prefix} twice"))
            prefixes.add(prefix)
    countries: set[CountryCode] = set()
    for country in market.countries:
        if country.iso2 in countries:
            errors.append(SourceError("countries", 0, f"{country.iso2} twice"))
        countries.add(country.iso2)
    groups: set[GroupCode] = set()
    for group in market.groups:
        if group.code in groups or group.code in countries:
            errors.append(SourceError("groups", 0, f"{group.code} twice"))
        groups.add(group.code)
        for member in group.members:
            if member not in countries:
                problem = f"{group.code} lists unknown country {member}"
                errors.append(SourceError("groups", 0, problem))
    landed: set[str] = set()
    for rate in market.landed_rates:
        _once_at(errors, "landed_rates", rate.line_no, landed, landed_key(rate))
        country, group = rate.scope.country, rate.scope.group
        if country is not None and country not in countries:
            problem = f"unknown country {country}"
            errors.append(SourceError("landed_rates", rate.line_no, problem))
        if group is not None and group not in groups:
            problem = f"{group} is neither a country code nor a group"
            errors.append(SourceError("landed_rates", rate.line_no, problem))
        if rate.category is not None and rate.category not in categories:
            problem = f"unknown category {rate.category}"
            errors.append(SourceError("landed_rates", rate.line_no, problem))
    registered: set[str] = set()
    for registration in market.registrations:
        if registration.country not in countries:
            problem = f"unknown country {registration.country}"
            errors.append(SourceError("registrations", 0, problem))
        scheme = f"{registration.country} {registration.scheme}"
        _once(errors, "registrations", registered, scheme)
    groups_and_countries = groups | countries
    by_code: set[str] = set()
    for hs in market.hs_rates:
        _once_at(errors, "hs_rates", hs.line_no, by_code, hs_key(hs))
        place = hs.scope.country or hs.scope.group or ""
        if place not in groups_and_countries:
            problem = f"{place} is neither a country code nor a group"
            errors.append(SourceError("hs_rates", hs.line_no, problem))
        if hs.origin is not None and hs.origin not in countries:
            problem = f"unknown origin {hs.origin}"
            errors.append(SourceError("hs_rates", hs.line_no, problem))
    sourced: set[CountryCode] = set()
    for duty_source in market.duty_sources:
        if duty_source.country not in countries:
            problem = f"unknown country {duty_source.country}"
            errors.append(SourceError("duty_sources", 0, problem))
        if duty_source.country in sourced:
            problem = f"{duty_source.country} twice"
            errors.append(SourceError("duty_sources", 0, problem))
        sourced.add(duty_source.country)
    pairs: set[str] = set()
    for fx in market.fx_rates:
        _once(errors, "fx_rates", pairs, f"{fx.base}/{fx.quote}")
    _check_shipping(market, countries, groups, categories, errors)
    windows: set[str] = set()
    for window in market.return_windows:
        place = "default"
        if window.scope is not None:
            place = window.scope.country or window.scope.group or ""
            if place not in groups_and_countries:
                problem = f"{place} is neither a country code nor a group"
                errors.append(SourceError("return_windows", window.line_no, problem))
        _once(errors, "return_windows", windows, f"{place} {window.effective_from}")
    services: set[ServiceCode] = set()
    for service in market.services:
        services.add(service.code)
    _check_returns(market, services, groups_and_countries, errors)


def _check_returns(
    market: MarketSet,
    services: set[ServiceCode],
    places: set[CountryCode | GroupCode],
    errors: list[SourceError],
) -> None:
    ruled: set[str] = set()
    for rule in market.undeliverable:
        place = "everywhere"
        if rule.scope is not None:
            place = rule.scope.country or rule.scope.group or ""
            if place not in places:
                problem = f"{place} is neither a country code nor a group"
                errors.append(SourceError("undeliverable", rule.line_no, problem))
        if rule.service not in services:
            problem = f"unknown service {rule.service}"
            errors.append(SourceError("undeliverable", rule.line_no, problem))
        _once(errors, "undeliverable", ruled, f"{rule.service} {place}")
    carried: set[str] = set()
    for back in market.return_services:
        leaves_from = back.leaves_from.country or back.leaves_from.group or ""
        goes_to = back.goes_to.country or back.goes_to.group or ""
        for place in (leaves_from, goes_to):
            if place not in places:
                problem = f"{place} is neither a country code nor a group"
                errors.append(SourceError("return_services", back.line_no, problem))
        if back.service not in services:
            problem = f"unknown service {back.service}"
            errors.append(SourceError("return_services", back.line_no, problem))
        lane = f"{back.service} {leaves_from} to {goes_to}"
        _once(errors, "return_services", carried, lane)


def _once[Key: str](
    errors: list[SourceError], file: str, seen: set[Key], key: Key
) -> None:
    """Record `key` as seen in `file`; a second time is an error."""
    if key in seen:
        errors.append(SourceError(file, 0, f"{key} twice"))
    seen.add(key)


def _once_at(
    errors: list[SourceError], file: str, line_no: int, seen: set[str], key: str
) -> None:
    """The same for rows that know their line. The key is what the loader calls the
    row by, so two of one key would show as a change of one and both be loaded."""
    if key in seen:
        errors.append(SourceError(file, line_no, f"{key} is given twice"))
    seen.add(key)


def _check_shipping(
    market: MarketSet,
    countries: set[CountryCode],
    groups: set[GroupCode],
    categories: set[GoodsCategory],
    errors: list[SourceError],
) -> None:
    places = countries | groups
    services: set[ServiceCode] = set()
    for service in market.services:
        _once(errors, "services", services, service.code)
        if service.origin not in countries:
            errors.append(
                SourceError("services", 0, f"unknown origin {service.origin}")
            )
    card_service: dict[RateCardCode, ServiceCode] = {}
    for card in market.rate_cards:
        if card.code in card_service:
            errors.append(SourceError("rate_cards", 0, f"{card.code} twice"))
        card_service[card.code] = card.service
        if card.service not in services:
            problem = f"{card.code} names unknown service {card.service}"
            errors.append(SourceError("rate_cards", 0, problem))
    zoned: set[str] = set()
    for zone in market.zones:
        _once(errors, "zones", zoned, f"{zone.rate_card} {zone.destination}")
        if zone.rate_card not in card_service:
            problem = f"unknown rate_card {zone.rate_card}"
            errors.append(SourceError("zones", 0, problem))
        if zone.destination not in countries:
            problem = f"unknown destination {zone.destination}"
            errors.append(SourceError("zones", 0, problem))
    priced: set[str] = set()
    for rate in market.rates:
        _once(errors, "rates", priced, f"{rate.rate_card} {rate.zone} {rate.weight_kg}")
        if rate.rate_card not in card_service:
            problem = f"unknown rate_card {rate.rate_card}"
            errors.append(SourceError("rates", 0, problem))
    charged: set[str] = set()
    for surcharge in market.surcharges:
        key = surcharge_key(surcharge)
        _once_at(errors, "surcharges", surcharge.line_no, charged, key)
        if surcharge.service not in services:
            problem = f"unknown service {surcharge.service}"
            errors.append(SourceError("surcharges", surcharge.line_no, problem))
        card = surcharge.rate_card
        if card is not None and card_service.get(card) != surcharge.service:
            problem = f"rate_card {card} is not a card of {surcharge.service}"
            errors.append(SourceError("surcharges", surcharge.line_no, problem))
        for place in surcharge.destinations:
            if place not in places:
                problem = f"unknown destination {place}"
                errors.append(SourceError("surcharges", surcharge.line_no, problem))
    timed: set[str] = set()
    for transit in market.transit:
        place = transit.scope.country or transit.scope.group or ""
        _once(errors, "transit", timed, f"{transit.service} {place}")
        if transit.service not in services or place not in places:
            problem = f"unknown service or place: {transit.service} {place}"
            errors.append(SourceError("transit", 0, problem))
    restricted: set[str] = set()
    for restriction in market.restrictions:
        _once(
            errors,
            "service_restrictions",
            restricted,
            f"{restriction.service} {restriction.category}",
        )
        if restriction.service not in services:
            problem = f"unknown service {restriction.service}"
            errors.append(SourceError("service_restrictions", 0, problem))
        if restriction.category not in categories:
            problem = f"unknown category {restriction.category}"
            errors.append(SourceError("service_restrictions", 0, problem))
    routed: set[str] = set()
    for route in market.routes:
        place = route.scope.country or route.scope.group or ""
        _once(errors, "shipping_routes", routed, f"{place} {route.service}")
        if place not in places:
            problem = f"{place} is neither a country code nor a group"
            errors.append(SourceError("shipping_routes", 0, problem))
        if route.service not in services:
            problem = f"unknown service {route.service}"
            errors.append(SourceError("shipping_routes", 0, problem))
        if route.rate_card is not None:
            if route.rate_card not in card_service:
                problem = f"unknown rate_card {route.rate_card}"
                errors.append(SourceError("shipping_routes", 0, problem))
            elif card_service[route.rate_card] != route.service:
                problem = f"{route.rate_card} is not a card of {route.service}"
                errors.append(SourceError("shipping_routes", 0, problem))
    ruled: set[str] = set()
    for fee in market.fees:
        place = "default"
        if fee.scope is not None:
            place = fee.scope.country or fee.scope.group or ""
            if place not in places:
                problem = f"{place} is neither a country code nor a group"
                errors.append(SourceError("fees", fee.line_no, problem))
        key = f"{fee.component.value} {place} {fee.effective_from}"
        _once(errors, "fees", ruled, key)

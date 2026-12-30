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
from fractions import Fraction
from pathlib import Path
from typing import Annotated, Literal

import msgspec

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
    LandedBasis,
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
from mor.money.currency import Currency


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

_DECIMAL = re.compile(r"[0-9]+(\.[0-9]+)?")
_VENDOR_NAME = re.compile(r"[a-z][a-z0-9_]*")
_HS_PREFIX = re.compile(r"[0-9]{2,10}")

type _Text = Annotated[str, msgspec.Meta(min_length=1)]
type _Whole = Annotated[int, msgspec.Meta(ge=0)]
type _Iso2 = Annotated[CountryCode, msgspec.Meta(pattern=r"^[A-Z]{2}$")]
type _HsPrefix = Annotated[HsCode, msgspec.Meta(pattern=r"^[0-9]{2,10}$")]


@dataclass(frozen=True)
class SourceError:
    file: str
    line_no: int  # 1 is the header; 0 is the file as a whole
    problem: str


def error_text(error: SourceError) -> str:
    """The error as the loader prints it."""
    return f"{error.file}.csv line {error.line_no}: {error.problem}"


@dataclass(frozen=True)
class _Decoded[R]:
    line_no: int
    row: R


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


# --- decoding -----------------------------------------------------------------


def _dec_hook(target: type, value: object) -> object:
    if target is Fraction and isinstance(value, str):
        if not _DECIMAL.fullmatch(value):
            raise ValueError("not a decimal number")
        return Fraction(value)
    raise TypeError(f"cannot decode {target}")


def _decode_rows[R: msgspec.Struct](
    file: str,
    text: str,
    columns: tuple[str, ...],
    row_type: type[R],
    errors: list[SourceError],
) -> list[_Decoded[R]]:
    decoded: list[_Decoded[R]] = []
    try:
        reader = csv.DictReader(io.StringIO(text, newline=""))
        header = reader.fieldnames
        if header is None:
            return []
        missing = False
        for column in columns:
            if column not in header:
                errors.append(SourceError(file, 1, f"no column {column!r}"))
                missing = True
        if missing:
            return []
        for line_no, raw in enumerate(reader, start=2):
            cells: dict[str, str] = {}
            for column in columns:
                value = raw.get(column)
                if isinstance(value, str):
                    stripped = value.strip()
                    if stripped:
                        cells[column] = stripped
            try:
                row = msgspec.convert(cells, row_type, strict=False, dec_hook=_dec_hook)
            except msgspec.ValidationError as error:
                errors.append(SourceError(file, line_no, str(error)))
            else:
                decoded.append(_Decoded(line_no, row))
    except csv.Error as error:
        errors.append(SourceError(file, 0, f"not CSV: {error}"))
    return decoded


def _scope(place: str, country_codes: set[CountryCode]) -> Scope:
    """A country if the countries file lists it, else a group (checked
    against the groups with the other references)."""
    if place in country_codes:
        return Scope(CountryCode(place), None)
    return Scope(None, GroupCode(place))


def _places(
    text: str, country_codes: set[CountryCode]
) -> tuple[CountryCode | GroupCode, ...]:
    """Places separated by spaces, each read as `_scope` reads one."""
    places: list[CountryCode | GroupCode] = []
    for place in text.split():
        if place in country_codes:
            places.append(CountryCode(place))
        else:
            places.append(GroupCode(place))
    return tuple(places)


# --- CSV row structs ----------------------------------------------------------


class _CategoryCsv(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    category: GoodsCategory
    label: _Text
    hs_prefixes: str = ""


class _CountryCsv(
    msgspec.Struct, frozen=True, forbid_unknown_fields=True, kw_only=True
):
    iso2: _Iso2
    name: _Text
    market_status: MarketStatus
    currency: str = ""
    status_note: str = ""


class _GroupCsv(msgspec.Struct, frozen=True, forbid_unknown_fields=True, kw_only=True):
    group: GroupCode
    label: _Text
    kind: GroupKind
    members: str = ""


class _LandedRateCsv(
    msgspec.Struct, frozen=True, forbid_unknown_fields=True, kw_only=True
):
    country: _Text
    charge: Charge
    collected: Collector
    applies: Band
    basis: LandedBasis
    status: ResearchStatus
    category: GoodsCategory | None = None
    limit_minor: _Whole | None = None
    limit_currency: Currency | None = None
    limit_basis: LimitBasis | None = None
    rate_percent: Fraction | None = None
    amount_minor: _Whole | None = None
    currency: Currency | None = None
    base: Base | None = None
    effective_from: date | None = None
    source: str = ""
    source_url: str = ""


class _RegistrationCsv(
    msgspec.Struct, frozen=True, forbid_unknown_fields=True, kw_only=True
):
    country: _Iso2
    scheme: _Text
    number: TaxNumber
    effective_from: date


class _FxRateCsv(msgspec.Struct, frozen=True, forbid_unknown_fields=True, kw_only=True):
    base: Currency
    quote: Currency
    rate: Fraction
    as_of: date
    status: ResearchStatus
    source: _Text


class _HsRateCsv(msgspec.Struct, frozen=True, forbid_unknown_fields=True, kw_only=True):
    country: _Text
    hs_prefix: _HsPrefix
    charge: Charge
    rate_percent: Fraction
    status: ResearchStatus
    origin: _Iso2 | None = None
    agreement: str = ""
    conditions: str = ""
    effective_from: date | None = None
    source: str = ""
    source_url: str = ""


class _DutySourceCsv(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    country: _Iso2
    mode: DutyMode
    vendor: DutyVendorName | None = None


class _ServiceCsv(
    msgspec.Struct, frozen=True, forbid_unknown_fields=True, kw_only=True
):
    service: ServiceCode
    carrier: CarrierCode
    name: _Text
    origin: _Iso2
    tier: ServiceTier
    ddp: DutiesPaid
    status: ResearchStatus
    volumetric_divisor: _Whole | None = None
    max_weight_kg: Fraction | None = None


class _RateCardCsv(
    msgspec.Struct, frozen=True, forbid_unknown_fields=True, kw_only=True
):
    rate_card: RateCardCode
    service: ServiceCode
    currency: Currency
    fuel: CardFuel
    status: ResearchStatus
    effective_from: date | None = None
    effective_to: date | None = None
    source: str = ""


class _ZoneCsv(msgspec.Struct, frozen=True, forbid_unknown_fields=True, kw_only=True):
    rate_card: RateCardCode
    destination: _Iso2
    zone: ZoneCode
    status: ResearchStatus


class _CardRateCsv(
    msgspec.Struct, frozen=True, forbid_unknown_fields=True, kw_only=True
):
    rate_card: RateCardCode
    zone: ZoneCode
    weight_kg: Fraction
    amount_minor: _Whole
    amount_max_minor: _Whole | None = None


class _SurchargeCsv(
    msgspec.Struct, frozen=True, forbid_unknown_fields=True, kw_only=True
):
    service: ServiceCode
    surcharge: _Text
    basis: SurchargeBasis
    currency: Currency
    trigger: SurchargeTrigger
    fuel_applies: FuelApplies
    status: ResearchStatus
    rate_card: RateCardCode | None = None
    rate_percent: Fraction | None = None
    amount_minor: _Whole | None = None
    min_amount_minor: _Whole | None = None
    destinations: str = ""
    valid_until: date | None = None
    source: str = ""


class _TransitCsv(
    msgspec.Struct, frozen=True, forbid_unknown_fields=True, kw_only=True
):
    service: ServiceCode
    destination: _Text
    days_min: _Whole
    days_max: _Whole
    status: ResearchStatus


class _RestrictionCsv(
    msgspec.Struct, frozen=True, forbid_unknown_fields=True, kw_only=True
):
    service: ServiceCode
    category: GoodsCategory
    rule: RestrictionRule
    status: ResearchStatus


class _RouteCsv(msgspec.Struct, frozen=True, forbid_unknown_fields=True, kw_only=True):
    destination: _Text
    service: ServiceCode
    source: PriceSource
    standing: Standing
    rate_card: RateCardCode | None = None


class _FeeCsv(msgspec.Struct, frozen=True, forbid_unknown_fields=True, kw_only=True):
    component: FeeComponent
    percent: Fraction
    effective_from: date
    standing: Standing
    source: _Text
    country: str = ""
    fixed_minor: _Whole | None = None
    currency: Currency | None = None


class _ReturnWindowCsv(
    msgspec.Struct, frozen=True, forbid_unknown_fields=True, kw_only=True
):
    days: _Whole
    effective_from: date
    standing: Standing
    source: _Text
    country: str = ""


class _UndeliverableCsv(
    msgspec.Struct, frozen=True, forbid_unknown_fields=True, kw_only=True
):
    service: ServiceCode
    outcome: UndeliverableOutcome
    status: ResearchStatus
    source: _Text
    destination: str = ""


class _ReturnServiceCsv(
    msgspec.Struct, frozen=True, forbid_unknown_fields=True, kw_only=True
):
    service: ServiceCode
    leaves_from: _Text
    goes_to: _Text
    standing: Standing
    source: _Text


# --- files --------------------------------------------------------------------


def _categories(text: str, errors: list[SourceError]) -> list[Category]:
    parsed: list[Category] = []
    for item in _decode_rows(
        "categories", text, ("category", "label", "hs_prefixes"), _CategoryCsv, errors
    ):
        prefixes: list[HsCode] = []
        valid = True
        for prefix in item.row.hs_prefixes.split():
            if not _HS_PREFIX.fullmatch(prefix):
                problem = f"hs_prefixes: {prefix!r} is not 2 to 10 digits"
                errors.append(SourceError("categories", item.line_no, problem))
                valid = False
                break
            prefixes.append(HsCode(prefix))
        if valid:
            parsed.append(
                Category(item.row.category, item.row.label, tuple(sorted(prefixes)))
            )
    return parsed


def _countries(text: str, errors: list[SourceError]) -> list[Country]:
    parsed: list[Country] = []
    columns = ("iso2", "name", "currency", "market_status", "status_note")
    for item in _decode_rows("countries", text, columns, _CountryCsv, errors):
        row = item.row
        parsed.append(
            Country(
                iso2=row.iso2,
                name=row.name,
                currency=row.currency or None,
                status=row.market_status,
                status_note=row.status_note,
            )
        )
    return parsed


def _groups(text: str, errors: list[SourceError]) -> list[Group]:
    parsed: list[Group] = []
    for item in _decode_rows(
        "groups", text, ("group", "label", "kind", "members"), _GroupCsv, errors
    ):
        row = item.row
        # Member order means nothing; sorted, as the database returns it.
        parsed.append(
            Group(
                code=row.group,
                label=row.label,
                kind=row.kind,
                members=tuple(
                    CountryCode(iso2) for iso2 in sorted(row.members.split())
                ),
            )
        )
    return parsed


def _landed_rates(
    text: str, country_codes: set[CountryCode], errors: list[SourceError]
) -> list[LandedRate]:
    """A row's `country` is a country if the countries file lists it, else a
    group (EU looks like a country code, but is a group)."""
    columns = (
        "country",
        "category",
        "charge",
        "collected",
        "applies",
        "limit_minor",
        "limit_currency",
        "limit_basis",
        "basis",
        "rate_percent",
        "amount_minor",
        "currency",
        "base",
        "effective_from",
        "status",
        "source",
        "source_url",
    )
    parsed: list[LandedRate] = []
    for item in _decode_rows("landed_rates", text, columns, _LandedRateCsv, errors):
        row = item.row
        limit = _limit(errors, item.line_no, row)
        amount = _amount(errors, item.line_no, row)
        if limit == "bad" or amount is None:
            continue
        parsed.append(
            LandedRate(
                line_no=item.line_no,
                scope=_scope(row.country, country_codes),
                category=row.category,
                charge=row.charge,
                collector=row.collected,
                band=row.applies,
                limit=limit,
                amount=amount,
                effective_from=row.effective_from,
                status=row.status,
                source=row.source,
                source_url=row.source_url,
            )
        )
    return parsed


def _limit(
    errors: list[SourceError], line_no: int, row: _LandedRateCsv
) -> Limit | None | Literal["bad"]:
    """The band's limit, or None for an `always` band, or `"bad"` on error."""
    if row.applies == Band.ALWAYS:
        if (
            row.limit_minor is not None
            or row.limit_currency is not None
            or row.limit_basis is not None
        ):
            errors.append(
                SourceError("landed_rates", line_no, "limit is set on an `always` band")
            )
            return "bad"
        return None
    if row.limit_minor is None or row.limit_currency is None or row.limit_basis is None:
        errors.append(
            SourceError(
                "landed_rates",
                line_no,
                "limit_minor, limit_currency and limit_basis are required",
            )
        )
        return "bad"
    return Limit(Money(row.limit_minor, row.limit_currency), row.limit_basis)


def _amount(
    errors: list[SourceError], line_no: int, row: _LandedRateCsv
) -> Amount | None:
    match row.basis:
        case LandedBasis.PERCENT:
            if row.rate_percent is None or row.base is None:
                errors.append(
                    SourceError(
                        "landed_rates",
                        line_no,
                        "percent basis needs rate_percent and base",
                    )
                )
                return None
            return Percent(row.rate_percent / 100, row.base)
        case LandedBasis.PER_LINE:
            if row.amount_minor is None or row.currency is None:
                errors.append(
                    SourceError(
                        "landed_rates",
                        line_no,
                        "per_line basis needs amount_minor and currency",
                    )
                )
                return None
            return PerLine(Money(row.amount_minor, row.currency))
        case LandedBasis.PER_PARCEL:
            if row.amount_minor is None or row.currency is None:
                errors.append(
                    SourceError(
                        "landed_rates",
                        line_no,
                        "per_parcel basis needs amount_minor and currency",
                    )
                )
                return None
            return PerParcel(Money(row.amount_minor, row.currency))


def _registrations(text: str, errors: list[SourceError]) -> list[Registration]:
    parsed: list[Registration] = []
    columns = ("country", "scheme", "number", "effective_from")
    for item in _decode_rows("registrations", text, columns, _RegistrationCsv, errors):
        row = item.row
        parsed.append(
            Registration(
                country=row.country,
                scheme=row.scheme,
                number=row.number,
                effective_from=row.effective_from,
            )
        )
    return parsed


def _fx_rates(text: str, errors: list[SourceError]) -> list[FxRate]:
    parsed: list[FxRate] = []
    columns = ("base", "quote", "rate", "as_of", "status", "source")
    for item in _decode_rows("fx_rates", text, columns, _FxRateCsv, errors):
        row = item.row
        if row.rate == 0:
            errors.append(SourceError("fx_rates", item.line_no, "rate is zero"))
            continue
        parsed.append(
            FxRate(
                base=row.base,
                quote=row.quote,
                rate=row.rate,
                as_of=row.as_of,
                status=row.status,
                source=row.source,
            )
        )
    return parsed


def _hs_rates(
    text: str, country_codes: set[CountryCode], errors: list[SourceError]
) -> list[HsRate]:
    columns = (
        "country",
        "hs_prefix",
        "charge",
        "origin",
        "agreement",
        "conditions",
        "rate_percent",
        "effective_from",
        "status",
        "source",
        "source_url",
    )
    parsed: list[HsRate] = []
    for item in _decode_rows("hs_rates", text, columns, _HsRateCsv, errors):
        row = item.row
        preference = _preference(
            errors, item.line_no, row.agreement, row.conditions, row.origin
        )
        if preference == "bad":
            continue
        parsed.append(
            HsRate(
                line_no=item.line_no,
                scope=_scope(row.country, country_codes),
                hs_prefix=row.hs_prefix,
                charge=row.charge,
                origin=row.origin,
                preference=preference,
                rate=row.rate_percent / 100,
                effective_from=row.effective_from,
                status=row.status,
                source=row.source,
                source_url=row.source_url,
            )
        )
    return parsed


def _preference(
    errors: list[SourceError],
    line_no: int,
    agreement: str,
    conditions_text: str,
    origin: CountryCode | None,
) -> Preference | None | Literal["bad"]:
    """A trade agreement's rate: an agreement, the origin it is for, and
    conditions from the closed list. No agreement: the standard rate."""
    words = conditions_text.split()
    if not agreement:
        if words:
            errors.append(
                SourceError("hs_rates", line_no, "conditions without an agreement")
            )
            return "bad"
        return None
    if origin is None:
        errors.append(
            SourceError(
                "hs_rates",
                line_no,
                f"agreement {agreement} without the origin it is for",
            )
        )
        return "bad"
    conditions: set[PreferenceCondition] = set()
    for word in words:
        found: PreferenceCondition | None = None
        for condition in PreferenceCondition:
            if condition.value == word:
                found = condition
        if found is None:
            allowed = ", ".join(condition.value for condition in PreferenceCondition)
            errors.append(
                SourceError(
                    "hs_rates", line_no, f"condition {word!r} is not one of: {allowed}"
                )
            )
            return "bad"
        conditions.add(found)
    return Preference(agreement, frozenset(conditions))


def _duty_sources(text: str, errors: list[SourceError]) -> list[DutySource]:
    parsed: list[DutySource] = []
    for item in _decode_rows(
        "duty_sources", text, ("country", "mode", "vendor"), _DutySourceCsv, errors
    ):
        row = item.row
        if row.mode == DutyMode.OWN_ONLY and row.vendor is not None:
            errors.append(
                SourceError("duty_sources", item.line_no, "own_only names no vendor")
            )
            continue
        if row.mode != DutyMode.OWN_ONLY and (
            row.vendor is None or not _VENDOR_NAME.fullmatch(row.vendor)
        ):
            problem = f"{row.mode.value} needs a vendor name (a-z, 0-9, _)"
            errors.append(SourceError("duty_sources", item.line_no, problem))
            continue
        parsed.append(DutySource(row.country, row.mode, row.vendor))
    return parsed


def _services(text: str, errors: list[SourceError]) -> list[Service]:
    columns = (
        "service",
        "carrier",
        "name",
        "origin",
        "tier",
        "ddp",
        "volumetric_divisor",
        "max_weight_kg",
        "status",
    )
    parsed: list[Service] = []
    for item in _decode_rows("services", text, columns, _ServiceCsv, errors):
        row = item.row
        if row.volumetric_divisor == 0:
            errors.append(
                SourceError("services", item.line_no, "volumetric_divisor is zero")
            )
            continue
        parsed.append(
            Service(
                code=row.service,
                carrier=row.carrier,
                name=row.name,
                origin=row.origin,
                tier=row.tier,
                duties_paid=row.ddp,
                volumetric_divisor=row.volumetric_divisor,
                max_weight_kg=row.max_weight_kg,
                status=row.status,
            )
        )
    return parsed


def _rate_cards(text: str, errors: list[SourceError]) -> list[RateCard]:
    columns = (
        "rate_card",
        "service",
        "currency",
        "effective_from",
        "effective_to",
        "fuel",
        "status",
        "source",
    )
    parsed: list[RateCard] = []
    for item in _decode_rows("rate_cards", text, columns, _RateCardCsv, errors):
        row = item.row
        parsed.append(
            RateCard(
                code=row.rate_card,
                service=row.service,
                currency=row.currency,
                effective_from=row.effective_from,
                effective_to=row.effective_to,
                fuel=row.fuel,
                status=row.status,
                source=row.source,
            )
        )
    return parsed


def _zones(text: str, errors: list[SourceError]) -> list[CardZone]:
    parsed: list[CardZone] = []
    columns = ("rate_card", "destination", "zone", "status")
    for item in _decode_rows("zones", text, columns, _ZoneCsv, errors):
        row = item.row
        parsed.append(
            CardZone(
                rate_card=row.rate_card,
                destination=row.destination,
                zone=row.zone,
                status=row.status,
            )
        )
    return parsed


def _card_rates(text: str, errors: list[SourceError]) -> list[CardRate]:
    columns = ("rate_card", "zone", "weight_kg", "amount_minor", "amount_max_minor")
    parsed: list[CardRate] = []
    for item in _decode_rows("rates", text, columns, _CardRateCsv, errors):
        row = item.row
        if row.weight_kg == 0:
            errors.append(SourceError("rates", item.line_no, "weight_kg is zero"))
            continue
        parsed.append(
            CardRate(
                rate_card=row.rate_card,
                zone=row.zone,
                weight_kg=row.weight_kg,
                amount_minor=row.amount_minor,
                amount_max_minor=row.amount_max_minor,
            )
        )
    return parsed


def _surcharges(
    text: str, country_codes: set[CountryCode], errors: list[SourceError]
) -> list[Surcharge]:
    columns = (
        "service",
        "rate_card",
        "surcharge",
        "basis",
        "rate_percent",
        "amount_minor",
        "min_amount_minor",
        "currency",
        "trigger",
        "destinations",
        "fuel_applies",
        "valid_until",
        "status",
        "source",
    )
    parsed: list[Surcharge] = []
    for item in _decode_rows("surcharges", text, columns, _SurchargeCsv, errors):
        row = item.row
        parsed.append(
            Surcharge(
                line_no=item.line_no,
                service=row.service,
                rate_card=row.rate_card,
                name=row.surcharge,
                basis=row.basis,
                rate=row.rate_percent / 100 if row.rate_percent is not None else None,
                amount_minor=row.amount_minor,
                min_amount_minor=row.min_amount_minor,
                currency=row.currency,
                trigger=row.trigger,
                destinations=_places(row.destinations, country_codes),
                fuel_applies=row.fuel_applies,
                valid_until=row.valid_until,
                status=row.status,
                source=row.source,
            )
        )
    return parsed


def _transit(
    text: str, country_codes: set[CountryCode], errors: list[SourceError]
) -> list[Transit]:
    columns = ("service", "destination", "days_min", "days_max", "status")
    parsed: list[Transit] = []
    for item in _decode_rows("transit", text, columns, _TransitCsv, errors):
        row = item.row
        if row.days_min > row.days_max:
            errors.append(
                SourceError("transit", item.line_no, "days_min is above days_max")
            )
            continue
        parsed.append(
            Transit(
                service=row.service,
                scope=_scope(row.destination, country_codes),
                days_min=row.days_min,
                days_max=row.days_max,
                status=row.status,
            )
        )
    return parsed


def _restrictions(text: str, errors: list[SourceError]) -> list[ServiceRestriction]:
    parsed: list[ServiceRestriction] = []
    columns = ("service", "category", "rule", "status")
    for item in _decode_rows(
        "service_restrictions", text, columns, _RestrictionCsv, errors
    ):
        row = item.row
        parsed.append(
            ServiceRestriction(
                service=row.service,
                category=row.category,
                rule=row.rule,
                status=row.status,
            )
        )
    return parsed


def _routes(
    text: str, country_codes: set[CountryCode], errors: list[SourceError]
) -> list[ShippingRoute]:
    columns = ("destination", "service", "rate_card", "source", "standing")
    parsed: list[ShippingRoute] = []
    for item in _decode_rows("shipping_routes", text, columns, _RouteCsv, errors):
        row = item.row
        match row.source:
            case PriceSource.OWN_TABLE:
                if row.rate_card is None:
                    errors.append(
                        SourceError(
                            "shipping_routes",
                            item.line_no,
                            "own_table needs a rate_card",
                        )
                    )
                    continue
            case PriceSource.CARRIER_API:
                if row.rate_card is not None:
                    errors.append(
                        SourceError(
                            "shipping_routes",
                            item.line_no,
                            "carrier_api is priced by the carrier: no rate_card",
                        )
                    )
                    continue
        parsed.append(
            ShippingRoute(
                scope=_scope(row.destination, country_codes),
                service=row.service,
                rate_card=row.rate_card,
                source=row.source,
                standing=row.standing,
            )
        )
    return parsed


def _fees(
    text: str, country_codes: set[CountryCode], errors: list[SourceError]
) -> list[FeeRule]:
    columns = (
        "component",
        "country",
        "percent",
        "fixed_minor",
        "currency",
        "effective_from",
        "standing",
        "source",
    )
    parsed: list[FeeRule] = []
    for item in _decode_rows("fees", text, columns, _FeeCsv, errors):
        row = item.row
        fixed: Money | None = None
        if row.fixed_minor is not None or row.currency is not None:
            if row.fixed_minor is None or row.currency is None:
                errors.append(
                    SourceError(
                        "fees",
                        item.line_no,
                        "fixed_minor and currency must be set together",
                    )
                )
                continue
            fixed = Money(row.fixed_minor, row.currency)
        parsed.append(
            FeeRule(
                line_no=item.line_no,
                component=row.component,
                scope=_scope(row.country, country_codes) if row.country else None,
                rate=row.percent / 100,
                fixed=fixed,
                effective_from=row.effective_from,
                standing=row.standing,
                source=row.source,
            )
        )
    return parsed


def _return_windows(
    text: str, country_codes: set[CountryCode], errors: list[SourceError]
) -> list[ReturnWindow]:
    columns = ("country", "days", "effective_from", "standing", "source")
    parsed: list[ReturnWindow] = []
    for item in _decode_rows("return_windows", text, columns, _ReturnWindowCsv, errors):
        row = item.row
        if row.days == 0:
            errors.append(
                SourceError("return_windows", item.line_no, "days is at least 1")
            )
            continue
        parsed.append(
            ReturnWindow(
                line_no=item.line_no,
                scope=_scope(row.country, country_codes) if row.country else None,
                days=row.days,
                effective_from=row.effective_from,
                standing=row.standing,
                source=row.source,
            )
        )
    return parsed


def _undeliverable(
    text: str, country_codes: set[CountryCode], errors: list[SourceError]
) -> list[Undeliverable]:
    columns = ("service", "destination", "outcome", "status", "source")
    parsed: list[Undeliverable] = []
    for item in _decode_rows("undeliverable", text, columns, _UndeliverableCsv, errors):
        row = item.row
        parsed.append(
            Undeliverable(
                line_no=item.line_no,
                service=row.service,
                scope=(
                    _scope(row.destination, country_codes) if row.destination else None
                ),
                outcome=row.outcome,
                status=row.status,
                source=row.source,
            )
        )
    return parsed


def _return_services(
    text: str, country_codes: set[CountryCode], errors: list[SourceError]
) -> list[ReturnService]:
    columns = ("service", "leaves_from", "goes_to", "standing", "source")
    parsed: list[ReturnService] = []
    for item in _decode_rows(
        "return_services", text, columns, _ReturnServiceCsv, errors
    ):
        row = item.row
        parsed.append(
            ReturnService(
                line_no=item.line_no,
                service=row.service,
                leaves_from=_scope(row.leaves_from, country_codes),
                goes_to=_scope(row.goes_to, country_codes),
                standing=row.standing,
                source=row.source,
            )
        )
    return parsed


# --- references -----------------------------------------------------------------


def _known[K: str](
    errors: list[SourceError],
    file: str,
    line_no: int,
    what: str,
    name: K,
    known: set[K],
) -> None:
    if name not in known:
        errors.append(SourceError(file, line_no, f"unknown {what} {name}"))


def _place_known(
    errors: list[SourceError],
    file: str,
    line_no: int,
    scope: Scope,
    places: set[CountryCode | GroupCode],
) -> str:
    place = scope.country or scope.group or ""
    if place not in places:
        errors.append(
            SourceError(file, line_no, f"{place} is neither a country code nor a group")
        )
    return str(place)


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


def _check_references(market: MarketSet, errors: list[SourceError]) -> None:
    """Every name a row uses exists in the set, and keys are unique."""
    categories: set[GoodsCategory] = set()
    prefixes: set[str] = set()
    for category in market.categories:
        _once(errors, "categories", categories, category.category)
        for prefix in category.hs_prefixes:
            _once(errors, "categories", prefixes, f"HS {prefix}")
    countries: set[CountryCode] = set()
    for country in market.countries:
        _once(errors, "countries", countries, country.iso2)
    groups: set[GroupCode] = set()
    for group in market.groups:
        if group.code in groups or group.code in countries:
            errors.append(SourceError("groups", 0, f"{group.code} twice"))
        groups.add(group.code)
        for member in group.members:
            if member not in countries:
                problem = f"{group.code} lists unknown country {member}"
                errors.append(SourceError("groups", 0, problem))
    places = groups | countries
    landed: set[str] = set()
    for rate in market.landed_rates:
        _once_at(errors, "landed_rates", rate.line_no, landed, landed_key(rate))
        _place_known(errors, "landed_rates", rate.line_no, rate.scope, places)
        if rate.category is not None:
            _known(
                errors,
                "landed_rates",
                rate.line_no,
                "category",
                rate.category,
                categories,
            )
    registered: set[str] = set()
    for registration in market.registrations:
        _known(errors, "registrations", 0, "country", registration.country, countries)
        _once(
            errors,
            "registrations",
            registered,
            f"{registration.country} {registration.scheme}",
        )
    by_code: set[str] = set()
    for hs in market.hs_rates:
        _once_at(errors, "hs_rates", hs.line_no, by_code, hs_key(hs))
        _place_known(errors, "hs_rates", hs.line_no, hs.scope, places)
        if hs.origin is not None:
            _known(errors, "hs_rates", hs.line_no, "origin", hs.origin, countries)
    sourced: set[CountryCode] = set()
    for duty_source in market.duty_sources:
        _known(errors, "duty_sources", 0, "country", duty_source.country, countries)
        _once(errors, "duty_sources", sourced, duty_source.country)
    pairs: set[str] = set()
    for fx in market.fx_rates:
        _once(errors, "fx_rates", pairs, f"{fx.base}/{fx.quote}")
    _check_shipping(market, countries, places, categories, errors)
    windows: set[str] = set()
    for window in market.return_windows:
        place = "default"
        if window.scope is not None:
            place = _place_known(
                errors, "return_windows", window.line_no, window.scope, places
            )
        _once(errors, "return_windows", windows, f"{place} {window.effective_from}")
    services: set[ServiceCode] = set()
    for service in market.services:
        services.add(service.code)
    _check_returns(market, services, places, errors)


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
            place = _place_known(
                errors, "undeliverable", rule.line_no, rule.scope, places
            )
        _known(errors, "undeliverable", rule.line_no, "service", rule.service, services)
        _once(errors, "undeliverable", ruled, f"{rule.service} {place}")
    carried: set[str] = set()
    for back in market.return_services:
        leaves_from = _place_known(
            errors, "return_services", back.line_no, back.leaves_from, places
        )
        goes_to = _place_known(
            errors, "return_services", back.line_no, back.goes_to, places
        )
        _known(
            errors, "return_services", back.line_no, "service", back.service, services
        )
        _once(
            errors,
            "return_services",
            carried,
            f"{back.service} {leaves_from} to {goes_to}",
        )


def _check_shipping(
    market: MarketSet,
    countries: set[CountryCode],
    places: set[CountryCode | GroupCode],
    categories: set[GoodsCategory],
    errors: list[SourceError],
) -> None:
    services: set[ServiceCode] = set()
    for service in market.services:
        _once(errors, "services", services, service.code)
        _known(errors, "services", 0, "origin", service.origin, countries)
    card_service: dict[RateCardCode, ServiceCode] = {}
    for card in market.rate_cards:
        if card.code in card_service:
            errors.append(SourceError("rate_cards", 0, f"{card.code} twice"))
        card_service[card.code] = card.service
        if card.service not in services:
            problem = f"{card.code} names unknown service {card.service}"
            errors.append(SourceError("rate_cards", 0, problem))
    known_cards = set(card_service)
    zoned: set[str] = set()
    for zone in market.zones:
        _once(errors, "zones", zoned, f"{zone.rate_card} {zone.destination}")
        _known(errors, "zones", 0, "rate_card", zone.rate_card, known_cards)
        _known(errors, "zones", 0, "destination", zone.destination, countries)
    priced: set[str] = set()
    for rate in market.rates:
        _once(errors, "rates", priced, f"{rate.rate_card} {rate.zone} {rate.weight_kg}")
        _known(errors, "rates", 0, "rate_card", rate.rate_card, known_cards)
    charged: set[str] = set()
    for surcharge in market.surcharges:
        _once_at(
            errors, "surcharges", surcharge.line_no, charged, surcharge_key(surcharge)
        )
        _known(
            errors,
            "surcharges",
            surcharge.line_no,
            "service",
            surcharge.service,
            services,
        )
        card = surcharge.rate_card
        if card is not None and card_service.get(card) != surcharge.service:
            problem = f"rate_card {card} is not a card of {surcharge.service}"
            errors.append(SourceError("surcharges", surcharge.line_no, problem))
        for place in surcharge.destinations:
            _known(
                errors, "surcharges", surcharge.line_no, "destination", place, places
            )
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
        _known(
            errors,
            "service_restrictions",
            0,
            "service",
            restriction.service,
            services,
        )
        _known(
            errors,
            "service_restrictions",
            0,
            "category",
            restriction.category,
            categories,
        )
    routed: set[str] = set()
    for route in market.routes:
        place = _place_known(errors, "shipping_routes", 0, route.scope, places)
        _once(errors, "shipping_routes", routed, f"{place} {route.service}")
        _known(errors, "shipping_routes", 0, "service", route.service, services)
        if route.rate_card is not None:
            if route.rate_card not in card_service:
                errors.append(
                    SourceError(
                        "shipping_routes", 0, f"unknown rate_card {route.rate_card}"
                    )
                )
            elif card_service[route.rate_card] != route.service:
                problem = f"{route.rate_card} is not a card of {route.service}"
                errors.append(SourceError("shipping_routes", 0, problem))
    ruled: set[str] = set()
    for fee in market.fees:
        place = "default"
        if fee.scope is not None:
            place = _place_known(errors, "fees", fee.line_no, fee.scope, places)
        _once(
            errors, "fees", ruled, f"{fee.component.value} {place} {fee.effective_from}"
        )

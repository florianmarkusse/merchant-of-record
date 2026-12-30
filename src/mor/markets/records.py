"""Markets as plain records: one complete set per load (docs/design-quote.md
§2). The enums match the PostgreSQL enum types of `0008_markets.sql`.
Categories are strings that must name a row of the set's categories: they
grow with the data, so they are not an enum."""

import hashlib
from dataclasses import dataclass
from datetime import date
from enum import StrEnum
from fractions import Fraction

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
from mor.money.amount import Money
from mor.money.currency import Currency


class MarketStatus(StrEnum):
    OPEN = "open"
    CONDITIONAL = "conditional"
    CLOSED = "closed"
    UNDECIDED = "undecided"
    NOT_ASSESSED = "not_assessed"


class ResearchStatus(StrEnum):
    VERIFIED = "verified"
    SECONDARY = "secondary"
    ESTIMATE = "estimate"
    UNVERIFIED = "unverified"
    TO_FETCH = "to_fetch"
    AWAITING_ANSWER = "awaiting_answer"
    NOT_APPLICABLE = "n/a"


# What a quote may rely on (decided 17-Nov-2026, docs/design-quote.md Q1).
USABLE_STATUSES = frozenset({ResearchStatus.VERIFIED, ResearchStatus.SECONDARY})


class GroupKind(StrEnum):
    LEGAL = "legal"
    REGION = "region"


class Charge(StrEnum):
    DUTY = "duty"
    ADDITIONAL_DUTY = "additional_duty"
    FEE = "fee"
    IMPORT_TAX = "import_tax"
    OTHER_TAX = "other_tax"


class Collector(StrEnum):
    BORDER = "border"
    SELLER = "seller"


class Band(StrEnum):
    ALWAYS = "always"
    UP_TO = "up_to"
    ABOVE = "above"


class LimitBasis(StrEnum):
    GOODS = "goods"
    GOODS_PLUS_FREIGHT = "goods_plus_freight"


class LandedBasis(StrEnum):
    """Matches the `landed_basis` enum type: which `Amount` a landed rate
    row holds."""

    PERCENT = "percent"
    PER_LINE = "per_line"
    PER_PARCEL = "per_parcel"


class Base(StrEnum):
    GOODS = "goods"
    GOODS_PLUS_FREIGHT = "goods_plus_freight"
    GOODS_FREIGHT_DUTY = "goods_freight_duty"


class PreferenceCondition(StrEnum):
    """What a trade agreement's preferential rate requires (decided
    18-Nov-2026: a closed list, not free text). A new kind needs code to
    check it, so it is an enum."""

    ORIGIN_STATEMENT = "origin_statement"
    CERTIFICATE_OF_ORIGIN = "certificate_of_origin"
    EXPORTER_REGISTRATION = "exporter_registration"
    DIRECT_SHIPMENT = "direct_shipment"
    NOT_UNDER_IOSS = "not_under_ioss"


class DutyMode(StrEnum):
    """Who decides a country's rates per HS code (duty and import tax);
    matches `duty_mode` (docs/design-quote.md §3, 4b-2)."""

    VENDOR = "vendor"  # the vendor's answer; our rows are compared with it
    OWN_FIRST = "own_first"  # our rows; the vendor fills the gaps
    OWN_ONLY = "own_only"  # our rows; none refuses the quote


@dataclass(frozen=True)
class Category:
    category: GoodsCategory
    label: str
    # An HS code under one of these is of this category; none where a code does not
    # settle it.
    hs_prefixes: tuple[HsCode, ...]


@dataclass(frozen=True, kw_only=True)
class Country:
    iso2: CountryCode
    name: str
    currency: str | None
    status: MarketStatus
    status_note: str


@dataclass(frozen=True, kw_only=True)
class Group:
    code: GroupCode
    label: str
    kind: GroupKind
    members: tuple[CountryCode, ...]


@dataclass(frozen=True)
class Limit:
    """The band's edge: the order's value on `basis`, in its currency."""

    amount: Money
    basis: LimitBasis


@dataclass(frozen=True)
class Percent:
    """A share of a base, exact: 12.5% is Fraction(1, 8)."""

    rate: Fraction
    base: Base


class PerLine(msgspec.Struct, frozen=True, forbid_unknown_fields=True, tag=True):
    amount: Money


class PerParcel(msgspec.Struct, frozen=True, forbid_unknown_fields=True, tag=True):
    amount: Money


type Amount = Percent | PerLine | PerParcel


@dataclass(frozen=True)
class Scope:
    """Exactly one of a country or a group."""

    country: CountryCode | None
    group: GroupCode | None


@dataclass(frozen=True, kw_only=True)
class LandedRate:
    line_no: int  # the row in landed_rates.csv, 2 for the first
    scope: Scope
    category: GoodsCategory | None  # None: every category
    charge: Charge
    collector: Collector
    band: Band
    limit: Limit | None  # None exactly when the band is `always`
    amount: Amount
    effective_from: date | None  # None: in force before our records
    status: ResearchStatus
    source: str
    source_url: str


@dataclass(frozen=True)
class Preference:
    """A trade agreement's rate: applies only when every condition is met."""

    agreement: str
    conditions: frozenset[PreferenceCondition]


@dataclass(frozen=True, kw_only=True)
class HsRate:
    """A rate for products whose HS code starts with `hs_prefix`, into one
    destination (or group), from one origin (None: any)."""

    line_no: int  # the row in hs_rates.csv, 2 for the first
    scope: Scope
    hs_prefix: HsCode  # digits only, 2 to 10
    charge: Charge
    origin: CountryCode | None
    preference: Preference | None  # None: the standard rate
    rate: Fraction
    effective_from: date | None
    status: ResearchStatus
    source: str
    source_url: str


@dataclass(frozen=True)
class DutySource:
    country: CountryCode
    mode: DutyMode
    vendor: (
        DutyVendorName | None
    )  # the vendor's name (`zonos`); None exactly for own_only


@dataclass(frozen=True, kw_only=True)
class Registration:
    country: CountryCode
    scheme: str
    number: TaxNumber
    effective_from: date


@dataclass(frozen=True, kw_only=True)
class FxRate:
    """Units of `quote` per one unit of `base`, exact."""

    base: Currency
    quote: Currency
    rate: Fraction
    as_of: date
    status: ResearchStatus
    source: str


# --- shipping and fees (4c, docs/design-quote.md §4) ------------------------------


class ServiceTier(StrEnum):
    EXPRESS = "express"
    DAY_DEFINITE = "day_definite"
    ECONOMY = "economy"
    POSTAL = "postal"


class DutiesPaid(StrEnum):
    """Whether the carrier can pay duties and taxes and bill us (DDP)."""

    YES = "yes"
    MANDATORY = "mandatory"
    IOSS_ONLY = "ioss_only"  # only into the EU (EU VAT and the flat duty)
    ON_REQUEST = "on_request"
    NO = "no"
    UNKNOWN = "unknown"


class CardFuel(StrEnum):
    EXTRA = "extra"  # a fuel surcharge row adds it
    INCLUDED = "included"
    UNKNOWN = "unknown"


class SurchargeBasis(StrEnum):
    PERCENT_OF_FREIGHT = "percent_of_freight"
    PERCENT_OF_DUTIES = "percent_of_duties"
    PERCENT_OF_VALUE = "percent_of_value"
    PER_SHIPMENT = "per_shipment"
    PER_PIECE = "per_piece"
    PER_KG = "per_kg"
    PER_LINE = "per_line"


class SurchargeTrigger(StrEnum):
    """When a surcharge is charged. A quote adds `always`, and
    `duties_paid` when something is paid at the border; the others are
    not known at checkout (decided 18-Nov-2026, design-quote §4)."""

    ALWAYS = "always"
    DUTIES_PAID = "duties_paid"
    PASSTHROUGH = "passthrough"
    OPTIONAL = "optional"
    ON_EVENT = "on_event"


class FuelApplies(StrEnum):
    YES = "yes"
    NO = "no"
    UNKNOWN = "unknown"


class RestrictionRule(StrEnum):
    ALLOWED = "allowed"
    RESTRICTED = "restricted"
    PROHIBITED = "prohibited"
    UNKNOWN = "unknown"


class PriceSource(StrEnum):
    """Where a route's shipping price comes from: our rate card, or the
    carrier's live rate call (4c-2)."""

    OWN_TABLE = "own_table"
    CARRIER_API = "carrier_api"


class Standing(StrEnum):
    """`placeholder`: a stand-in until a contract or a decision exists; prod
    refuses to quote on one (decided 17-Nov-2026, design-quote Q5)."""

    PLACEHOLDER = "placeholder"
    AGREED = "agreed"


class FeeComponent(StrEnum):
    """The named parts of our fee (design-architecture §8)."""

    PSP_FEE = "psp_fee"
    FX = "fx"
    MOR_MARGIN = "mor_margin"


@dataclass(frozen=True, kw_only=True)
class Service:
    code: ServiceCode
    carrier: CarrierCode
    name: str
    origin: CountryCode
    tier: ServiceTier
    duties_paid: DutiesPaid
    volumetric_divisor: int | None  # cm³ per kg
    max_weight_kg: Fraction | None
    status: ResearchStatus


@dataclass(frozen=True, kw_only=True)
class RateCard:
    code: RateCardCode
    service: ServiceCode
    currency: Currency
    effective_from: date | None
    effective_to: date | None
    fuel: CardFuel
    status: ResearchStatus
    source: str


@dataclass(frozen=True, kw_only=True)
class CardZone:
    rate_card: RateCardCode
    destination: CountryCode  # a country
    zone: ZoneCode
    status: ResearchStatus


@dataclass(frozen=True, kw_only=True)
class CardRate:
    """The price of one weight break in one zone, in the card's currency.
    With a maximum, the card gives a range: an estimate, not a price."""

    rate_card: RateCardCode
    zone: ZoneCode
    weight_kg: Fraction
    amount_minor: int
    amount_max_minor: int | None


@dataclass(frozen=True, kw_only=True)
class Surcharge:
    line_no: int  # the row in surcharges.csv
    service: ServiceCode
    rate_card: RateCardCode | None  # None: every card of the service
    name: str
    basis: SurchargeBasis
    rate: Fraction | None  # for the percent bases, exact
    amount_minor: int | None
    min_amount_minor: int | None
    currency: Currency
    trigger: SurchargeTrigger
    destinations: tuple[CountryCode | GroupCode, ...]  # empty: everywhere
    fuel_applies: FuelApplies
    valid_until: date | None  # a weekly fuel rate's last day
    status: ResearchStatus
    source: str


@dataclass(frozen=True, kw_only=True)
class Transit:
    service: ServiceCode
    scope: Scope
    days_min: int
    days_max: int
    status: ResearchStatus


@dataclass(frozen=True, kw_only=True)
class ServiceRestriction:
    service: ServiceCode
    category: GoodsCategory
    rule: RestrictionRule
    status: ResearchStatus


@dataclass(frozen=True, kw_only=True)
class ShippingRoute:
    """A service offered into a country or group, priced from a rate card
    (`own_table`) or by the carrier (`carrier_api`, no card)."""

    scope: Scope
    service: ServiceCode
    rate_card: RateCardCode | None  # set exactly when the source is own_table
    source: PriceSource
    standing: Standing


def route_key(route: ShippingRoute) -> str:
    """What names the option a route gives: the card, or the live service."""
    if route.rate_card is not None:
        return str(route.rate_card)
    return f"live:{route.service}"


@dataclass(frozen=True, kw_only=True)
class FeeRule:
    """One fee component for buyers in a country or group (None: the
    default), from a date. A percentage of the merchant's price plus an
    optional fixed amount (decided 18-Nov-2026, design-quote §4)."""

    line_no: int  # the row in fees.csv
    component: FeeComponent
    scope: Scope | None
    rate: Fraction
    fixed: Money | None
    effective_from: date
    standing: Standing
    source: str


@dataclass(frozen=True, kw_only=True)
class ReturnWindow:
    """How long buyers in a country or group (None: the default) may return an
    order, from a date: whole days after the day of delivery, as the law
    counts them (docs/design-shipments.md §7)."""

    line_no: int  # the row in return_windows.csv
    scope: Scope | None
    days: int
    effective_from: date
    standing: Standing
    source: str


class UndeliverableOutcome(StrEnum):
    """Matches the `undeliverable_outcome` enum type: what a carrier does with a
    parcel it cannot deliver."""

    RETURNED = "returned"
    DESTROYED = "destroyed"
    UNKNOWN = "unknown"  # no source says, or they disagree


@dataclass(frozen=True, kw_only=True)
class Undeliverable:
    """What a service does with an undeliverable parcel in a country or group (None:
    everywhere it goes)."""

    line_no: int  # the row in undeliverable.csv
    service: ServiceCode
    scope: Scope | None
    outcome: UndeliverableOutcome
    status: ResearchStatus
    source: str


@dataclass(frozen=True, kw_only=True)
class ReturnService:
    """A service that carries a parcel back from a buyer's country."""

    line_no: int  # the row in return_services.csv
    service: ServiceCode
    leaves_from: Scope
    goes_to: Scope
    standing: Standing
    source: str


@dataclass(frozen=True, kw_only=True)
class MarketSet:
    """Everything one load holds. Tuples in file order."""

    categories: tuple[Category, ...]
    countries: tuple[Country, ...]
    groups: tuple[Group, ...]
    landed_rates: tuple[LandedRate, ...]
    registrations: tuple[Registration, ...]
    fx_rates: tuple[FxRate, ...]
    hs_rates: tuple[HsRate, ...]
    duty_sources: tuple[DutySource, ...]  # a destination not listed: own_only
    services: tuple[Service, ...]
    rate_cards: tuple[RateCard, ...]
    zones: tuple[CardZone, ...]
    rates: tuple[CardRate, ...]
    surcharges: tuple[Surcharge, ...]
    transit: tuple[Transit, ...]
    restrictions: tuple[ServiceRestriction, ...]
    routes: tuple[ShippingRoute, ...]
    fees: tuple[FeeRule, ...]
    return_windows: tuple[ReturnWindow, ...]
    undeliverable: tuple[Undeliverable, ...]
    return_services: tuple[ReturnService, ...]


def _encode_value(value: object) -> str:
    if isinstance(value, Fraction):
        return f"{value.numerator}/{value.denominator}"
    raise TypeError(f"cannot encode {type(value).__name__} in market hash")


def content_sha256(market: MarketSet) -> str:
    encoded = msgspec.json.encode(market, enc_hook=_encode_value, order="deterministic")
    return hashlib.sha256(encoded).hexdigest()

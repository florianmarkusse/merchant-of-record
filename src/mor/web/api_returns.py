"""The merchant API's return settings (docs/design-refunds.md §8): what a merchant
sends, and what then applies in each country we sell into, with why."""

from datetime import date
from typing import Annotated

import msgspec
from conventions_core.dates import rfc3339_seconds
from msgspec import Meta

from mor.checkout.addresses import (
    ADDRESS_RULES,
    CITY,
    COUNTRY,
    DIAL_CODE,
    EMAIL,
    LINE1,
    LINE2,
    NAME,
    PHONE,
    POSTCODE,
    REGION,
    Address,
    parse_address,
)
from mor.checkout.records import OFFERED_CATEGORIES
from mor.ids import CountryCode
from mor.markets.records import MarketSet
from mor.markets.rules import Open, country_rules
from mor.merchants.return_settings import (
    CountryChoice,
    KeepIt,
    ReturnChoices,
    ReturnSettings,
    Wanted,
    WhyApplied,
    what_applies,
)
from mor.web.api_wire import ApiError, Country, ErrorType, Text


class ReturnAddress(
    msgspec.Struct, frozen=True, forbid_unknown_fields=True, kw_only=True
):
    """The same coming in and going out. Checked by the rules of its country."""

    name: Text
    email: Text
    phone: Text
    phone_dial_code: Text | None = None  # none: its country's
    line1: Text
    line2: Text | None = None
    city: Text
    region: Text | None = None
    postcode: Text | None = None
    country: Country


class KeepItChoice(
    msgspec.Struct,
    frozen=True,
    forbid_unknown_fields=True,
    tag_field="type",
    tag="keep_it",
):
    """The buyer is refunded and keeps the goods."""


class ReturnToChoice(
    msgspec.Struct,
    frozen=True,
    forbid_unknown_fields=True,
    tag_field="type",
    tag="return_to",
):
    address: ReturnAddress


type Choice = KeepItChoice | ReturnToChoice


class ReturnsIn(msgspec.Struct, frozen=True, forbid_unknown_fields=True, kw_only=True):
    """The settings whole: a country left out has the default from then on."""

    default: Choice
    countries: Annotated[dict[Country, Choice], Meta(max_length=300)]


class AppliesOut(msgspec.Struct, frozen=True, forbid_unknown_fields=True, kw_only=True):
    country: CountryCode  # the buyer's
    choice: Choice
    why: WhyApplied


class ReturnsOut(msgspec.Struct, frozen=True, forbid_unknown_fields=True, kw_only=True):
    object: str
    default: Choice | None  # none: nothing was ever set
    countries: dict[CountryCode, Choice]
    set_at: str | None
    applies: list[AppliesOut]  # every country we sell into


def sold_into(market: MarketSet, on: date) -> tuple[CountryCode, ...]:
    """Where a buyer may live: a country with an address rule, open for something we
    offer."""
    found: list[CountryCode] = []
    for rule in ADDRESS_RULES:
        for category in sorted(OFFERED_CATEGORIES):
            if isinstance(country_rules(market, rule.country, category, on), Open):
                found.append(rule.country)
                break
    return tuple(sorted(found))


def _parsed(sent: Choice, param: str) -> Wanted | ApiError:
    match sent:
        case KeepItChoice():
            return KeepIt()
        case ReturnToChoice(address=given):
            pass
    known: set[CountryCode] = set()
    for rule in ADDRESS_RULES:
        known.add(rule.country)
    address = parse_address(
        {
            NAME: given.name,
            EMAIL: given.email,
            DIAL_CODE: given.phone_dial_code or "",
            PHONE: given.phone,
            LINE1: given.line1,
            LINE2: given.line2 or "",
            CITY: given.city,
            REGION: given.region or "",
            POSTCODE: given.postcode or "",
            COUNTRY: str(given.country),
        },
        frozenset(known),
    )
    if isinstance(address, Address):
        return address
    field, error = sorted(address.items())[0]
    message = "is required" if error == "required" else "is not valid there"
    if field == COUNTRY:
        message = "is not one we can send a return to"
    return ApiError(
        status=400,
        type=ErrorType.INVALID_REQUEST,
        code="invalid_field",
        message=f"{field} {message}",
        param=f"{param}.address.{field}",
    )


def return_choices(
    sent: ReturnsIn, sold: tuple[CountryCode, ...]
) -> ReturnChoices | ApiError:
    default = _parsed(sent.default, "default")
    if isinstance(default, ApiError):
        return default
    countries: list[CountryChoice] = []
    for country in sorted(sent.countries):
        param = f"countries.{country}"
        if country not in sold:
            return ApiError(
                status=400,
                type=ErrorType.INVALID_REQUEST,
                code="country_not_supported",
                message=f"we do not sell into {country}",
                param=param,
            )
        wanted = _parsed(sent.countries[country], param)
        if isinstance(wanted, ApiError):
            return wanted
        countries.append(CountryChoice(country, wanted))
    return ReturnChoices(default, tuple(countries))


def _choice_out(wanted: Wanted) -> Choice:
    match wanted:
        case KeepIt():
            return KeepItChoice()
        case Address():
            return ReturnToChoice(
                ReturnAddress(
                    name=wanted.name,
                    email=wanted.email,
                    phone=wanted.phone_number,
                    phone_dial_code=str(wanted.phone_dial_code),
                    line1=wanted.line1,
                    line2=wanted.line2,
                    city=wanted.city,
                    region=wanted.region,
                    postcode=wanted.postcode,
                    country=wanted.country,
                )
            )


def returns_out(
    market: MarketSet,
    held: ReturnSettings | None,
    sold: tuple[CountryCode, ...],
    placeholders_count: bool,
) -> bytes:
    choices = None if held is None else held.choices
    countries: dict[CountryCode, Choice] = {}
    if choices is not None:
        for chosen in choices.countries:
            countries[chosen.country] = _choice_out(chosen.wanted)
    applies: list[AppliesOut] = []
    for country in sold:
        applied = what_applies(market, choices, country, placeholders_count)
        applies.append(
            AppliesOut(
                country=applied.country,
                choice=_choice_out(applied.wanted),
                why=applied.why,
            )
        )
    return msgspec.json.encode(
        ReturnsOut(
            object="return_settings",
            default=None if choices is None else _choice_out(choices.default),
            countries=countries,
            set_at=None if held is None else rfc3339_seconds(held.created_at),
            applies=applies,
        )
    )

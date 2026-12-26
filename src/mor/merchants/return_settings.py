"""What a merchant wants done with goods its buyers send back, per buyer country with
a default (docs/design-refunds.md §8). Each change is the settings whole, append-only,
the newest in force. The buyer's rights never depend on it. Never commits."""

import random
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from postgresql_kit.rows import fetch_all, fetch_one, one_row, one_value
from psycopg.rows import class_row

from mor.audit import Actor
from mor.checkout.addresses import Address
from mor.db.connect import Connection
from mor.ids import (
    CountryCode,
    DialCode,
    MerchantId,
    MerchantReturnChoiceId,
    MerchantReturnSettingsId,
    new_uuid7,
)
from mor.markets.records import MarketSet
from mor.merchants.records import ReturnChoice
from mor.merchants.store import lock_merchant
from mor.quote.returning import return_services


@dataclass(frozen=True)
class KeepIt:
    """The buyer is refunded and keeps the goods."""


type Wanted = KeepIt | Address


@dataclass(frozen=True)
class CountryChoice:
    country: CountryCode  # the buyer's
    wanted: Wanted


@dataclass(frozen=True)
class ReturnChoices:
    default: Wanted
    countries: tuple[CountryChoice, ...]  # by country, each once


@dataclass(frozen=True)
class ReturnSettings:
    choices: ReturnChoices
    created_at: datetime


# --- what applies ---------------------------------------------------------------

# `not_set`: the merchant chose nothing. `no_service`: it named an address, and no
# service carries a return there from that country.
type WhyApplied = Literal["chosen", "default", "not_set", "no_service"]


@dataclass(frozen=True)
class Applied:
    country: CountryCode  # the buyer's
    wanted: Wanted
    why: WhyApplied


def what_applies(
    market: MarketSet,
    choices: ReturnChoices | None,
    country: CountryCode,
    placeholders_count: bool,
) -> Applied:
    """To goods sent back from the country, today."""
    if choices is None:
        return Applied(country, KeepIt(), "not_set")
    wanted = choices.default
    why: WhyApplied = "default"
    for choice in choices.countries:
        if choice.country == country:
            wanted = choice.wanted
            why = "chosen"
    match wanted:
        case KeepIt():
            return Applied(country, wanted, why)
        case Address(country=goes_to):
            if return_services(market, country, goes_to, placeholders_count):
                return Applied(country, wanted, why)
            return Applied(country, KeepIt(), "no_service")


# --- in the database -------------------------------------------------------------


@dataclass(frozen=True, kw_only=True)
class _SettingsRow:
    id: MerchantReturnSettingsId
    created_at: datetime


@dataclass(frozen=True, kw_only=True)
class _ChoiceRow:
    buyer_country: CountryCode | None
    choice: ReturnChoice
    name: str | None
    email: str | None
    phone_dial_code: DialCode | None
    phone_number: str | None
    line1: str | None
    line2: str | None
    city: str | None
    region: str | None
    postcode: str | None
    country: CountryCode | None


def _wanted(row: _ChoiceRow) -> Wanted:
    match row.choice:
        case ReturnChoice.KEEP_IT:
            return KeepIt()
        case ReturnChoice.RETURN_TO:
            # `merchant_return_choice_address`, a CHECK.
            assert row.name is not None
            assert row.email is not None
            assert row.phone_dial_code is not None
            assert row.phone_number is not None
            assert row.line1 is not None
            assert row.city is not None
            assert row.country is not None
            return Address(
                name=row.name,
                email=row.email,
                phone_dial_code=row.phone_dial_code,
                phone_number=row.phone_number,
                line1=row.line1,
                line2=row.line2,
                city=row.city,
                region=row.region,
                postcode=row.postcode,
                country=row.country,
            )


async def return_settings_in_force(
    conn: Connection, merchant_id: MerchantId
) -> ReturnSettings | None:
    async with conn.cursor(row_factory=class_row(_SettingsRow)) as cur:
        await cur.execute(
            """
            SELECT id, created_at FROM merchant_return_settings
            WHERE merchant_id = %(merchant)s ORDER BY number DESC LIMIT 1
            """,
            {"merchant": merchant_id},
        )
        newest = await cur.fetchone()
    if newest is None:
        return None
    rows = await fetch_all(
        conn,
        """
        SELECT buyer_country, choice, name, email, phone_dial_code, phone_number,
               line1, line2, city, region, postcode, country
        FROM merchant_return_choice WHERE settings_id = %(settings)s
        ORDER BY buyer_country NULLS FIRST
        """,
        {"settings": newest.id},
        _ChoiceRow,
    )
    default: Wanted | None = None
    countries: list[CountryChoice] = []
    for row in rows:
        if row.buyer_country is None:
            default = _wanted(row)
        else:
            countries.append(CountryChoice(row.buyer_country, _wanted(row)))
    assert default is not None, newest.id  # written with every settings
    return ReturnSettings(ReturnChoices(default, tuple(countries)), newest.created_at)


@dataclass(frozen=True)
class _ChoiceId:
    id: MerchantReturnChoiceId


async def choice_in_force(
    conn: Connection, merchant_id: MerchantId, country: CountryCode
) -> MerchantReturnChoiceId | None:
    """The merchant's choice for a buyer's country, its default where it named no such
    country: what a return copies. None: it set nothing."""
    found = await fetch_one(
        conn,
        """
        SELECT c.id
        FROM merchant_return_choice c
        WHERE c.settings_id = (SELECT s.id FROM merchant_return_settings s
                               WHERE s.merchant_id = %(merchant)s
                               ORDER BY s.number DESC LIMIT 1)
          AND (c.buyer_country = %(country)s OR c.buyer_country IS NULL)
        ORDER BY c.buyer_country NULLS LAST, c.id LIMIT 1
        """,
        {"merchant": merchant_id, "country": country},
        _ChoiceId,
    )
    return None if found is None else found.id


async def read_choice(conn: Connection, choice_id: MerchantReturnChoiceId) -> Wanted:
    """In force or not: a return names the one it went by."""
    row = await one_row(
        conn,
        """
        SELECT buyer_country, choice, name, email, phone_dial_code, phone_number,
               line1, line2, city, region, postcode, country
        FROM merchant_return_choice WHERE id = %(choice)s
        """,
        {"choice": choice_id},
        _ChoiceRow,
    )
    return _wanted(row)


async def _insert_choice(
    conn: Connection,
    settings_id: MerchantReturnSettingsId,
    buyer_country: CountryCode | None,
    wanted: Wanted,
    now: datetime,
    rng: random.Random,
) -> None:
    address: Address | None = None
    choice = ReturnChoice.KEEP_IT
    match wanted:
        case KeepIt():
            pass
        case Address():
            address = wanted
            choice = ReturnChoice.RETURN_TO
    await conn.execute(
        """
        INSERT INTO merchant_return_choice
          (id, settings_id, buyer_country, choice, name, email, phone_dial_code,
           phone_number, line1, line2, city, region, postcode, country)
        VALUES
          (%(id)s, %(settings)s, %(buyer_country)s, %(choice)s, %(name)s, %(email)s,
           %(phone_dial_code)s, %(phone_number)s, %(line1)s, %(line2)s, %(city)s,
           %(region)s, %(postcode)s, %(country)s)
        """,
        {
            "id": MerchantReturnChoiceId(new_uuid7(now, rng)),
            "settings": settings_id,
            "buyer_country": buyer_country,
            "choice": choice,
            "name": address.name if address else None,
            "email": address.email if address else None,
            "phone_dial_code": address.phone_dial_code if address else None,
            "phone_number": address.phone_number if address else None,
            "line1": address.line1 if address else None,
            "line2": address.line2 if address else None,
            "city": address.city if address else None,
            "region": address.region if address else None,
            "postcode": address.postcode if address else None,
            "country": address.country if address else None,
        },
    )


async def set_return_settings(
    conn: Connection,
    merchant_id: MerchantId,
    choices: ReturnChoices,
    actor: Actor,
    now: datetime,
    rng: random.Random,
) -> None:
    """In force from now, in place of all of the earlier ones. The same as those in
    force write nothing. The merchant's lock gives the number."""
    known = await lock_merchant(conn, merchant_id)
    assert known, "the caller read the merchant, and one is never removed"
    held = await return_settings_in_force(conn, merchant_id)
    if held is not None and held.choices == choices:
        return
    settings_id = MerchantReturnSettingsId(new_uuid7(now, rng))
    number = await one_value(
        conn,
        "SELECT coalesce(max(number), 0) + 1 FROM merchant_return_settings"
        " WHERE merchant_id = %(merchant)s",
        {"merchant": merchant_id},
        int,
    )
    await conn.execute(
        """
        INSERT INTO merchant_return_settings
          (id, merchant_id, number, created_at, actor_kind, actor_id)
        VALUES (%(id)s, %(merchant)s, %(number)s, %(now)s, %(actor_kind)s,
                %(actor_id)s)
        """,
        {
            "id": settings_id,
            "merchant": merchant_id,
            "number": number,
            "now": now,
            "actor_kind": actor.kind,
            "actor_id": actor.id,
        },
    )
    await _insert_choice(conn, settings_id, None, choices.default, now, rng)
    for choice in choices.countries:
        await _insert_choice(conn, settings_id, choice.country, choice.wanted, now, rng)

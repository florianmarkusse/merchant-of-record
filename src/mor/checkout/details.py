"""What a buyer had typed in its shop's own form before it came to our checkout
(docs/design-in-shop.md §2): kept as the shop sent it, and put into our address form as
far as it fits the country. It is never a reason to refuse. Never commits.

Personal data: never logged.
"""

from dataclasses import dataclass, field
from datetime import datetime

from postgresql_kit.rows import fetch_one

from mor.checkout import addresses
from mor.checkout.addresses import ADDRESS_RULES, AddressErrors, parse_address
from mor.db.connect import Connection
from mor.ids import CheckoutSessionId, CountryCode


@dataclass(frozen=True, kw_only=True)
class Details:
    name: str | None = field(repr=False)
    email: str | None = field(repr=False)
    phone: str | None = field(repr=False)
    line1: str | None = field(repr=False)
    line2: str | None = field(repr=False)
    city: str | None = field(repr=False)
    region: str | None = field(repr=False)
    postcode: str | None = field(repr=False)


NO_DETAILS = Details(
    name=None,
    email=None,
    phone=None,
    line1=None,
    line2=None,
    city=None,
    region=None,
    postcode=None,
)


async def store_details(
    conn: Connection, session_id: CheckoutSessionId, details: Details, now: datetime
) -> None:
    """With its checkout, once. Of a buyer who typed nothing no row is kept."""
    if details == NO_DETAILS:
        return
    await conn.execute(
        """
        INSERT INTO checkout_details
          (session_id, name, email, phone, line1, line2, city, region, postcode,
           created_at)
        VALUES (%(session)s, %(name)s, %(email)s, %(phone)s, %(line1)s, %(line2)s,
            %(city)s, %(region)s, %(postcode)s, %(now)s)
        """,
        {
            "session": session_id,
            "name": details.name,
            "email": details.email,
            "phone": details.phone,
            "line1": details.line1,
            "line2": details.line2,
            "city": details.city,
            "region": details.region,
            "postcode": details.postcode,
            "now": now,
        },
    )


async def find_details(
    conn: Connection, session_id: CheckoutSessionId
) -> Details | None:
    return await fetch_one(
        conn,
        """
        SELECT name, email, phone, line1, line2, city, region, postcode
        FROM checkout_details WHERE session_id = %(session)s
        """,
        {"session": session_id},
        Details,
    )


def details_values(details: Details) -> dict[str, str]:
    """The fields of our address form. A shop has one field for a phone: a country code
    we know at its start goes into ours."""
    dial_code, phone = "", details.phone or ""
    for rule in ADDRESS_RULES:
        if phone.startswith(rule.dial_code):
            dial_code = str(rule.dial_code)
            phone = phone.removeprefix(rule.dial_code).strip()
    return {
        addresses.NAME: details.name or "",
        addresses.EMAIL: details.email or "",
        addresses.DIAL_CODE: dial_code,
        addresses.PHONE: phone,
        addresses.LINE1: details.line1 or "",
        addresses.LINE2: details.line2 or "",
        addresses.CITY: details.city or "",
        addresses.REGION: details.region or "",
        addresses.POSTCODE: details.postcode or "",
    }


@dataclass(frozen=True)
class Fitted:
    values: dict[str, str] = field(repr=False)
    left_out: AddressErrors  # of each value that did not fit, why


def fitted(
    values: dict[str, str], country: CountryCode, countries: frozenset[CountryCode]
) -> Fitted:
    """The address form for `country`, with what was typed for another one. What does
    not fit is empty and marked; what was never given is only empty."""
    wanted = {**values, addresses.COUNTRY: str(country)}
    parsed = parse_address(wanted, countries)
    left_out: AddressErrors = {}
    if isinstance(parsed, dict):
        for name, error in parsed.items():
            if wanted.get(name):
                wanted[name] = ""
                left_out[name] = error
    return Fitted(wanted, left_out)

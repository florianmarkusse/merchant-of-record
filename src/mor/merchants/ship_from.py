"""Where a merchant's parcels leave from (docs/plan-shipments.md §4): one
row per change, append-only, the newest in force. A merchant without one
cannot open a checkout session. Never commits."""

import random
from dataclasses import dataclass
from datetime import datetime

from psycopg.rows import class_row

from mor.audit import Actor
from mor.checkout.addresses import Address
from mor.db.connect import Connection
from mor.ids import CountryCode, MerchantId, MerchantShipFromId, new_uuid7
from mor.markets.records import MarketSet
from mor.merchants.store import lock_merchant


@dataclass(frozen=True, kw_only=True)
class ShipFrom:
    id: MerchantShipFromId
    merchant_id: MerchantId
    name: str
    email: str
    phone_dial_code: str
    phone_number: str
    line1: str
    line2: str | None
    city: str
    region: str | None
    postcode: str | None
    country: CountryCode
    created_at: datetime


def ship_from_countries(market: MarketSet) -> frozenset[CountryCode]:
    """Where a parcel may leave from: the origin of a service we offer.
    A ship-from elsewhere would have no service to book."""
    origins: set[CountryCode] = set()
    for service in market.services:
        origins.add(service.origin)
    return frozenset(origins)


async def set_ship_from(
    conn: Connection,
    merchant_id: MerchantId,
    address: Address,
    actor: Actor,
    now: datetime,
    rng: random.Random,
) -> MerchantShipFromId:
    """A new address in force from now; earlier ones stay as they were. The
    next number is taken under the merchant's lock."""
    known = await lock_merchant(conn, merchant_id)
    assert known, "the caller read the merchant, and one is never removed"
    ship_from_id = MerchantShipFromId(new_uuid7(now, rng))
    await conn.execute(
        """
        INSERT INTO merchant_ship_from
          (id, merchant_id, number, name, email, phone_dial_code, phone_number,
           line1, line2, city, region, postcode, country, created_at,
           actor_kind, actor_id)
        VALUES
          (%(id)s, %(merchant)s,
           (SELECT coalesce(max(number), 0) + 1 FROM merchant_ship_from
            WHERE merchant_id = %(merchant)s),
           %(name)s, %(email)s, %(phone_dial_code)s, %(phone_number)s,
           %(line1)s, %(line2)s, %(city)s, %(region)s, %(postcode)s,
           %(country)s, %(now)s, %(actor_kind)s, %(actor_id)s)
        """,
        {
            "id": ship_from_id,
            "merchant": merchant_id,
            "name": address.name,
            "email": address.email,
            "phone_dial_code": address.phone_dial_code,
            "phone_number": address.phone_number,
            "line1": address.line1,
            "line2": address.line2,
            "city": address.city,
            "region": address.region,
            "postcode": address.postcode,
            "country": address.country,
            "now": now,
            "actor_kind": actor.kind.value,
            "actor_id": actor.id,
        },
    )
    return ship_from_id


async def ship_from_in_force(
    conn: Connection, merchant_id: MerchantId
) -> ShipFrom | None:
    async with conn.cursor(row_factory=class_row(ShipFrom)) as cur:
        await cur.execute(
            """
            SELECT id, merchant_id, name, email, phone_dial_code, phone_number,
                   line1, line2, city, region, postcode, country, created_at
            FROM merchant_ship_from
            WHERE merchant_id = %(merchant)s
            ORDER BY number DESC
            LIMIT 1
            """,
            {"merchant": merchant_id},
        )
        return await cur.fetchone()


async def read_ship_from(
    conn: Connection, ship_from_id: MerchantShipFromId
) -> ShipFrom | None:
    """One row, in force or not: a shipment names the one it was made with."""
    async with conn.cursor(row_factory=class_row(ShipFrom)) as cur:
        await cur.execute(
            """
            SELECT id, merchant_id, name, email, phone_dial_code, phone_number,
                   line1, line2, city, region, postcode, country, created_at
            FROM merchant_ship_from WHERE id = %s
            """,
            (ship_from_id,),
        )
        return await cur.fetchone()

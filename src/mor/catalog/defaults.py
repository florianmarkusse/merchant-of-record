"""A merchant's makers, and what holds for each of its products that does not say
otherwise (docs/design-storefront.md §4). Persistence functions take the connection
first and never commit."""

import random
from dataclasses import dataclass
from datetime import datetime

from postgresql_kit.rows import fetch_all

from mor.audit import Actor
from mor.catalog.records import CatalogDefaults
from mor.db.connect import Connection
from mor.ids import CountryCode, MakerId, MerchantId, new_uuid7


@dataclass(frozen=True, kw_only=True)
class MakerDetails:
    name: str  # its legal name
    line1: str
    line2: str | None
    city: str
    region: str | None
    postcode: str | None
    country: CountryCode


@dataclass(frozen=True)
class Maker:
    id: MakerId
    details: MakerDetails


async def add_maker(
    conn: Connection,
    merchant_id: MerchantId,
    maker: MakerDetails,
    actor: Actor,
    now: datetime,
    rng: random.Random,
) -> MakerId:
    """One is never changed: a correction is a new one, named by the products."""
    maker_id = MakerId(new_uuid7(now, rng))
    await conn.execute(
        """
        INSERT INTO maker
          (id, merchant_id, name, line1, line2, city, region, postcode, country,
           created_at, actor_kind, actor_id)
        VALUES
          (%(id)s, %(merchant)s, %(name)s, %(line1)s, %(line2)s, %(city)s,
           %(region)s, %(postcode)s, %(country)s, %(now)s, %(actor_kind)s,
           %(actor_id)s)
        """,
        {
            "id": maker_id,
            "merchant": merchant_id,
            "name": maker.name,
            "line1": maker.line1,
            "line2": maker.line2,
            "city": maker.city,
            "region": maker.region,
            "postcode": maker.postcode,
            "country": maker.country,
            "now": now,
            "actor_kind": actor.kind.value,
            "actor_id": actor.id,
        },
    )
    return maker_id


@dataclass(frozen=True, kw_only=True)
class _MakerRow:
    id: MakerId
    name: str
    line1: str
    line2: str | None
    city: str
    region: str | None
    postcode: str | None
    country: CountryCode


async def makers_of(conn: Connection, merchant_id: MerchantId) -> dict[MakerId, Maker]:
    rows = await fetch_all(
        conn,
        """
        SELECT id, name, line1, line2, city, region, postcode, country
        FROM maker WHERE merchant_id = %(merchant)s ORDER BY id
        """,
        {"merchant": merchant_id},
        _MakerRow,
    )
    makers: dict[MakerId, Maker] = {}
    for row in rows:
        makers[row.id] = Maker(
            row.id,
            MakerDetails(
                name=row.name,
                line1=row.line1,
                line2=row.line2,
                city=row.city,
                region=row.region,
                postcode=row.postcode,
                country=row.country,
            ),
        )
    return makers


async def set_shop_defaults(
    conn: Connection,
    merchant_id: MerchantId,
    origin_country: CountryCode | None,
    maker_id: MakerId | None,
    actor: Actor,
    now: datetime,
) -> None:
    """Both as given, over what was there."""
    await conn.execute(
        """
        INSERT INTO catalog_defaults
          (merchant_id, origin_country, maker_id, changed_at, actor_kind, actor_id)
        VALUES
          (%(merchant)s, %(origin)s, %(maker)s, %(now)s, %(actor_kind)s, %(actor_id)s)
        ON CONFLICT (merchant_id) DO UPDATE
        SET origin_country = excluded.origin_country, maker_id = excluded.maker_id,
            changed_at = excluded.changed_at, actor_kind = excluded.actor_kind,
            actor_id = excluded.actor_id
        """,
        {
            "merchant": merchant_id,
            "origin": origin_country,
            "maker": maker_id,
            "now": now,
            "actor_kind": actor.kind.value,
            "actor_id": actor.id,
        },
    )


async def set_type_weight(
    conn: Connection,
    merchant_id: MerchantId,
    product_type: str,
    weight_g: int,
    actor: Actor,
    now: datetime,
) -> None:
    """One unit's weight for each product of the type that does not say its own."""
    await conn.execute(
        """
        INSERT INTO product_type_weight
          (merchant_id, product_type, weight_g, changed_at, actor_kind, actor_id)
        VALUES
          (%(merchant)s, %(type)s, %(weight_g)s, %(now)s, %(actor_kind)s,
           %(actor_id)s)
        ON CONFLICT (merchant_id, product_type) DO UPDATE
        SET weight_g = excluded.weight_g, changed_at = excluded.changed_at,
            actor_kind = excluded.actor_kind, actor_id = excluded.actor_id
        """,
        {
            "merchant": merchant_id,
            "type": product_type,
            "weight_g": weight_g,
            "now": now,
            "actor_kind": actor.kind.value,
            "actor_id": actor.id,
        },
    )


@dataclass(frozen=True)
class _ShopRow:
    origin_country: CountryCode | None
    maker_id: MakerId | None


@dataclass(frozen=True)
class _TypeWeightRow:
    product_type: str
    weight_g: int


async def catalog_defaults(
    conn: Connection, merchant_id: MerchantId
) -> CatalogDefaults:
    """Empty ones for a merchant that set none."""
    shops = await fetch_all(
        conn,
        "SELECT origin_country, maker_id FROM catalog_defaults"
        " WHERE merchant_id = %(merchant)s",
        {"merchant": merchant_id},
        _ShopRow,
    )
    weights = await fetch_all(
        conn,
        "SELECT product_type, weight_g FROM product_type_weight"
        " WHERE merchant_id = %(merchant)s ORDER BY product_type",
        {"merchant": merchant_id},
        _TypeWeightRow,
    )
    type_weights: dict[str, int] = {}
    for weight in weights:
        type_weights[weight.product_type] = weight.weight_g
    shop = shops[0] if shops else _ShopRow(None, None)
    return CatalogDefaults(
        origin_country=shop.origin_country,
        maker_id=shop.maker_id,
        type_weights=type_weights,
    )

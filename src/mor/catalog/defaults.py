"""A merchant's makers, and what holds for each of its products that does not say
otherwise (docs/design-storefront.md §4, §9). Persistence functions take the connection
first and never commit; those that write take the entry's locks
(`mor.catalog.entering`)."""

import random
from dataclasses import dataclass
from datetime import datetime

from postgresql_kit.rows import fetch_all, has_row

from mor.audit import Actor
from mor.catalog.entering import LockedEntry
from mor.catalog.records import CatalogDefaults, ProductState
from mor.db.connect import Connection
from mor.ids import CountryCode, MakerId, MerchantId, ProductId, new_uuid7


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
    entry: LockedEntry,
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
            "merchant": entry.merchant_id,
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


@dataclass(frozen=True)
class NoSuchMaker:
    """Not the merchant's, or deleted since it was shown."""


async def _has_maker(conn: Connection, entry: LockedEntry, maker_id: MakerId) -> bool:
    return await has_row(
        conn,
        "SELECT 1 FROM maker WHERE id = %(maker)s AND merchant_id = %(merchant)s",
        {"maker": maker_id, "merchant": entry.merchant_id},
    )


async def set_shop_defaults(
    conn: Connection,
    entry: LockedEntry,
    origin_country: CountryCode | None,
    maker_id: MakerId | None,
    actor: Actor,
    now: datetime,
) -> NoSuchMaker | None:
    """Both as given, over what was there. None: they hold from now."""
    if maker_id is not None and not await _has_maker(conn, entry, maker_id):
        return NoSuchMaker()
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
            "merchant": entry.merchant_id,
            "origin": origin_country,
            "maker": maker_id,
            "now": now,
            "actor_kind": actor.kind.value,
            "actor_id": actor.id,
        },
    )


@dataclass(frozen=True)
class OwnFacts:
    """A product's own values; None goes back to the shop's default."""

    origin_country: CountryCode | None
    weight_g: int | None  # one unit's
    maker_id: MakerId | None


@dataclass(frozen=True)
class NoSuchProduct:
    """Not the merchant's, or gone since it was shown."""


async def set_own_facts(
    conn: Connection,
    entry: LockedEntry,
    product_id: ProductId,
    own: OwnFacts,
    actor: Actor,
    now: datetime,
) -> NoSuchProduct | NoSuchMaker | None:
    """All three as given, over what the product had. No sync touches them. None: they
    hold from now."""
    if own.maker_id is not None and not await _has_maker(conn, entry, own.maker_id):
        return NoSuchMaker()
    changed = await has_row(
        conn,
        """
        UPDATE product
        SET origin_country = %(origin)s, weight_g = %(weight_g)s, maker_id = %(maker)s,
            own_changed_at = %(now)s, own_actor_kind = %(actor_kind)s,
            own_actor_id = %(actor_id)s
        WHERE id = %(product)s AND merchant_id = %(merchant)s AND state <> %(removed)s
        RETURNING id
        """,
        {
            "origin": own.origin_country,
            "weight_g": own.weight_g,
            "maker": own.maker_id,
            "now": now,
            "actor_kind": actor.kind.value,
            "actor_id": actor.id,
            "product": product_id,
            "merchant": entry.merchant_id,
            "removed": ProductState.REMOVED,
        },
    )
    return None if changed else NoSuchProduct()


async def remove_type_weight(
    conn: Connection, entry: LockedEntry, product_type: str
) -> None:
    await conn.execute(
        """
        DELETE FROM product_type_weight
        WHERE merchant_id = %(merchant)s AND product_type = %(type)s
        """,
        {"merchant": entry.merchant_id, "type": product_type},
    )


async def set_type_weight(
    conn: Connection,
    entry: LockedEntry,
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
            "merchant": entry.merchant_id,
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

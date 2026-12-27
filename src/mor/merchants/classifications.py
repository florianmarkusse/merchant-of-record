"""Our HS classification of a merchant's SKUs (docs/design-shipments.md §4):
classification is the importer of record's responsibility, ours as
merchant of record, so a line is sold only under a code we set. One row
per change, append-only, the newest per SKU in force. Never commits."""

import random
import re
from dataclasses import dataclass
from datetime import datetime

from psycopg.rows import class_row

from mor.audit import Actor
from mor.db.connect import Connection
from mor.ids import (
    ActorId,
    HsCode,
    MerchantId,
    MerchantSku,
    ProductClassificationId,
    SkuClassificationId,
    new_uuid7,
)
from mor.merchants.store import lock_merchant


# At least the six digits every country shares; the database checks it too.
_OUR_CODE = re.compile(r"^[0-9]{6,10}$")


@dataclass(frozen=True, kw_only=True)
class SkuClassification:
    id: SkuClassificationId
    merchant_id: MerchantId
    merchant_sku: MerchantSku
    hs_code: HsCode
    created_at: datetime
    actor_id: ActorId  # who set it


def parse_our_code(text: str) -> HsCode | None:
    """A code as staff type it (`6109.10`), digits only, or None."""
    digits = text.replace(".", "").replace(" ", "")
    if _OUR_CODE.match(digits) is None:
        return None
    return HsCode(digits)


async def classify(
    conn: Connection,
    merchant_id: MerchantId,
    merchant_sku: MerchantSku,
    hs_code: HsCode,
    actor: Actor,
    now: datetime,
    rng: random.Random,
    decided_by: ProductClassificationId | None = None,
) -> SkuClassificationId:
    """The SKU's code from now; lines already sold keep theirs. The next
    number is taken under the merchant's lock. `decided_by` is the product's
    classification it follows from, if it was not set for the SKU alone."""
    return await _add(
        conn, merchant_id, merchant_sku, hs_code, actor, now, rng, decided_by
    )


async def withdraw(
    conn: Connection,
    merchant_id: MerchantId,
    merchant_sku: MerchantSku,
    actor: Actor,
    now: datetime,
    rng: random.Random,
) -> None:
    """The SKU has no code from now: it names other goods than its code was set for.
    Lines already sold keep theirs."""
    await _add(conn, merchant_id, merchant_sku, None, actor, now, rng, None)


async def _add(
    conn: Connection,
    merchant_id: MerchantId,
    merchant_sku: MerchantSku,
    hs_code: HsCode | None,
    actor: Actor,
    now: datetime,
    rng: random.Random,
    decided_by: ProductClassificationId | None,
) -> SkuClassificationId:
    known = await lock_merchant(conn, merchant_id)
    assert known, "the caller read the merchant, and one is never removed"
    classification_id = SkuClassificationId(new_uuid7(now, rng))
    await conn.execute(
        """
        INSERT INTO sku_classification
          (id, merchant_id, merchant_sku, number, hs_code, created_at,
           actor_kind, actor_id, product_classification_id)
        VALUES
          (%(id)s, %(merchant)s, %(sku)s,
           (SELECT coalesce(max(number), 0) + 1 FROM sku_classification
            WHERE merchant_id = %(merchant)s AND merchant_sku = %(sku)s),
           %(hs_code)s, %(now)s, %(actor_kind)s, %(actor_id)s,
           %(decided_by)s)
        """,
        {
            "id": classification_id,
            "merchant": merchant_id,
            "sku": merchant_sku,
            "hs_code": hs_code,
            "now": now,
            "actor_kind": actor.kind.value,
            "actor_id": actor.id,
            "decided_by": decided_by,
        },
    )
    return classification_id


_CLASSIFICATION_COLUMNS = """
id, merchant_id, merchant_sku, hs_code, created_at, actor_id
"""


@dataclass(frozen=True, kw_only=True)
class _NewestRow:
    id: SkuClassificationId
    merchant_id: MerchantId
    merchant_sku: MerchantSku
    hs_code: HsCode | None  # None: withdrawn
    created_at: datetime
    actor_id: ActorId


def _in_force(rows: list[_NewestRow]) -> dict[MerchantSku, SkuClassification]:
    found: dict[MerchantSku, SkuClassification] = {}
    for row in rows:
        if row.hs_code is None:
            continue
        found[row.merchant_sku] = SkuClassification(
            id=row.id,
            merchant_id=row.merchant_id,
            merchant_sku=row.merchant_sku,
            hs_code=row.hs_code,
            created_at=row.created_at,
            actor_id=row.actor_id,
        )
    return found


async def classifications_in_force(
    conn: Connection, merchant_id: MerchantId
) -> dict[MerchantSku, SkuClassification]:
    """The code in force for each SKU of the merchant we classified."""
    async with conn.cursor(row_factory=class_row(_NewestRow)) as cur:
        await cur.execute(
            f"""
            SELECT DISTINCT ON (merchant_sku)
                   {_CLASSIFICATION_COLUMNS}
            FROM sku_classification
            WHERE merchant_id = %(merchant_id)s
            ORDER BY merchant_sku, number DESC
            """,
            {"merchant_id": merchant_id},
        )
        return _in_force(await cur.fetchall())


async def classifications_of(
    conn: Connection, merchant_id: MerchantId, skus: list[MerchantSku]
) -> dict[MerchantSku, SkuClassification]:
    """The code in force for each of these SKUs we classified; a SKU we
    did not is missing from the answer."""
    async with conn.cursor(row_factory=class_row(_NewestRow)) as cur:
        await cur.execute(
            f"""
            SELECT DISTINCT ON (merchant_sku)
                   {_CLASSIFICATION_COLUMNS}
            FROM sku_classification
            WHERE merchant_id = %(merchant_id)s AND merchant_sku = ANY(%(skus)s)
            ORDER BY merchant_sku, number DESC
            """,
            {"merchant_id": merchant_id, "skus": skus},
        )
        return _in_force(await cur.fetchall())

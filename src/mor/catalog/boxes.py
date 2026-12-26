"""The boxes a merchant packs in, and which one a cart goes in
(docs/design-storefront.md §4). Each change is the boxes whole, append-only, the newest
in force. Never commits."""

import random
from dataclasses import dataclass
from datetime import datetime

from postgresql_kit.rows import fetch_all, one_value

from mor.audit import Actor
from mor.carriers.records import Parcel
from mor.db.connect import Connection
from mor.ids import MerchantBoxSetId, MerchantId, new_uuid7
from mor.merchants.store import lock_merchant


@dataclass(frozen=True, kw_only=True)
class Box:
    """Its size is the outside, packed: what a carrier measures and bills."""

    name: str  # the merchant's own
    length_mm: int
    width_mm: int
    height_mm: int
    weight_g: int  # empty
    max_goods_g: int  # the most it takes


def box_for(boxes: tuple[Box, ...], goods_g: int) -> Box | None:
    """The smallest box that takes the weight, the lighter of two as large, then the
    merchant's first. None: the goods fit none of them."""
    best: Box | None = None
    best_size = (0, 0)
    for box in boxes:
        if box.max_goods_g < goods_g:
            continue
        size = (box.length_mm * box.width_mm * box.height_mm, box.weight_g)
        if best is None or size < best_size:
            best = box
            best_size = size
    return best


def packed(box: Box, goods_g: int) -> Parcel:
    return Parcel(
        weight_g=box.weight_g + goods_g,
        length_mm=box.length_mm,
        width_mm=box.width_mm,
        height_mm=box.height_mm,
    )


async def boxes_in_force(conn: Connection, merchant_id: MerchantId) -> tuple[Box, ...]:
    """In the merchant's order; empty for one that set none."""
    boxes = await fetch_all(
        conn,
        """
        SELECT name, length_mm, width_mm, height_mm, weight_g, max_goods_g
        FROM merchant_box
        WHERE box_set_id = (
            SELECT id FROM merchant_box_set WHERE merchant_id = %(merchant)s
            ORDER BY number DESC LIMIT 1
        )
        ORDER BY box_set_id, position
        """,
        {"merchant": merchant_id},
        Box,
    )
    return tuple(boxes)


async def set_boxes(
    conn: Connection,
    merchant_id: MerchantId,
    boxes: tuple[Box, ...],
    actor: Actor,
    now: datetime,
    rng: random.Random,
) -> None:
    """In force from now, in place of all the earlier ones. The same as those in force
    write nothing. The merchant's lock gives the number."""
    known = await lock_merchant(conn, merchant_id)
    assert known, "the caller read the merchant, and one is never removed"
    if await boxes_in_force(conn, merchant_id) == boxes:
        return
    number = await one_value(
        conn,
        "SELECT coalesce(max(number), 0) + 1 FROM merchant_box_set"
        " WHERE merchant_id = %(merchant)s",
        {"merchant": merchant_id},
        int,
    )
    box_set_id = MerchantBoxSetId(new_uuid7(now, rng))
    await conn.execute(
        """
        INSERT INTO merchant_box_set
          (id, merchant_id, number, created_at, actor_kind, actor_id)
        VALUES (%(id)s, %(merchant)s, %(number)s, %(now)s, %(actor_kind)s,
                %(actor_id)s)
        """,
        {
            "id": box_set_id,
            "merchant": merchant_id,
            "number": number,
            "now": now,
            "actor_kind": actor.kind,
            "actor_id": actor.id,
        },
    )
    for position, box in enumerate(boxes):
        await conn.execute(
            """
            INSERT INTO merchant_box
              (box_set_id, position, name, length_mm, width_mm, height_mm, weight_g,
               max_goods_g)
            VALUES
              (%(box_set)s, %(position)s, %(name)s, %(length_mm)s, %(width_mm)s,
               %(height_mm)s, %(weight_g)s, %(max_goods_g)s)
            """,
            {
                "box_set": box_set_id,
                "position": position,
                "name": box.name,
                "length_mm": box.length_mm,
                "width_mm": box.width_mm,
                "height_mm": box.height_mm,
                "weight_g": box.weight_g,
                "max_goods_g": box.max_goods_g,
            },
        )

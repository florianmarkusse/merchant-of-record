"""How many of a variant our storefront sells, and what our buyers took of it
(docs/design-storefront.md §7).

    the merchant's number, if it set one ─┐
    else the shop's stock, if it counts it ┴─ less what payments took of that = left

A payment takes what it sells before it is asked for, under its merchant's lock, shared,
and then its variants' row locks. What it took counts until its attempt ends without
money for an order: that state says so by itself, so nothing gives it back and nothing
can forget to. What was taken of the shop's stock counts only while its order waits for
the merchant: that takes it off in its shop then, or its buyer has the money back. What
the merchant said it does not have is held back until its shop's stock changes. Never
commits."""

import hashlib
import random
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime

from postgresql_kit.rows import (
    all_values,
    fetch_all,
    has_row,
)

from mor.audit import Actor
from mor.catalog.entering import LockedEntry
from mor.db.connect import Connection
from mor.ids import (
    OrderId,
    PaymentAttemptId,
    ProductId,
    ShopConnectionId,
    StorefrontQuantityId,
    VariantId,
    new_uuid7,
)
from mor.payments.transitions import states_that_give_back


@dataclass(frozen=True, kw_only=True)
class Supply:
    """What there is of a variant for us, and what of that payments took."""

    variant_id: VariantId
    quantity_id: StorefrontQuantityId | None  # the merchant's number; None: its stock
    is_own: bool  # that number is the variant's, not one for each of its shop's
    there_are: int | None  # None: its shop does not count it
    taken: int
    being_paid: int  # of those taken, what is not paid for yet
    held_back: bool  # its merchant said it has none, whatever its shop says
    product_id: ProductId
    shared: bool
    installed: bool  # our app, in its shop; True for one made by hand


def left_of(supply: Supply) -> int | None:
    """Below zero where the shop sold what we had too. None: as many as wanted."""
    if supply.held_back:
        return 0
    return None if supply.there_are is None else supply.there_are - supply.taken


async def supplies_of(
    conn: Connection, variant_ids: Sequence[VariantId]
) -> dict[VariantId, Supply]:
    """Of those variants that are there. A variant's own number goes before its shop's.
    Only under the locks a payment takes does it say what may be taken."""
    rows = await fetch_all(
        conn,
        """
        SELECT v.id AS variant_id, v.product_id, q.id AS quantity_id,
               q.id IS NULL AND p.shared_stock IS NOT NULL AS shared,
               q.variant_id IS NOT NULL AS is_own,
               coalesce(q.quantity, p.shared_stock, v.stock) AS there_are,
               k.taken, k.being_paid,
               q.id IS NULL AND EXISTS (
                 SELECT 1 FROM stock_hold h
                 WHERE h.released_at IS NULL
                   AND (h.variant_id = v.id
                     OR (p.shared_stock IS NOT NULL AND h.product_id = p.id))
               ) AS held_back,
               c.state IS DISTINCT FROM 'uninstalled' AS installed
        FROM variant v JOIN product p ON p.id = v.product_id
        LEFT JOIN shop_connection c ON c.id = v.connection_id
        LEFT JOIN LATERAL (
          SELECT k.id, k.variant_id, k.quantity FROM storefront_quantity k
          WHERE k.connection_id = v.connection_id
            AND (k.variant_id = v.id OR k.variant_id IS NULL)
            AND k.quantity IS NOT NULL
            AND NOT EXISTS (
              SELECT 1 FROM storefront_quantity n
              WHERE n.connection_id = k.connection_id
                AND n.variant_id IS NOT DISTINCT FROM k.variant_id
                AND n.number > k.number
            )
          ORDER BY k.variant_id NULLS LAST, k.id LIMIT 1
        ) q ON true
        CROSS JOIN LATERAL (
          SELECT coalesce(sum(t.quantity), 0)::int AS taken,
                 coalesce(sum(t.quantity) FILTER (WHERE a.state <> 'captured'), 0)::int
                   AS being_paid
          FROM stock_taking t JOIN payment_attempt a ON a.id = t.attempt_id
          WHERE t.quantity_id IS NOT DISTINCT FROM q.id
            AND (t.variant_id = v.id OR (
              q.id IS NULL AND p.shared_stock IS NOT NULL AND t.product_id = p.id
            ))
            AND a.state <> ALL(%(given_back)s)
            AND (t.quantity_id IS NOT NULL OR NOT EXISTS (
              SELECT 1 FROM order_ o JOIN order_confirmation c ON c.order_id = o.id
              WHERE o.attempt_id = a.id AND c.state <> 'awaiting_merchant'
            ))
        ) k
        WHERE v.id = ANY(%(variants)s)
        ORDER BY v.id
        """,
        {"variants": list(variant_ids), "given_back": list(states_that_give_back())},
        Supply,
    )
    return {row.variant_id: row for row in rows}


# --- a payment -----------------------------------------------------------------------


@dataclass(frozen=True, kw_only=True)
class Taking:
    """What a payment is about to take of one variant."""

    variant_id: VariantId
    quantity: int
    quantity_id: StorefrontQuantityId | None
    product_id: ProductId
    there_were: int | None


@dataclass(frozen=True)
class SoldOut:
    """Of at least one there are not as many left, or it is not there any more."""


def available_for_line(
    supply: Supply, quantity: int, used: dict[ProductId, int]
) -> int | None:
    """Charge earlier lines in this cart to the same pool, if any."""
    left = left_of(supply)
    if supply.shared and left is not None:
        previous = used.get(supply.product_id, 0)
        used[supply.product_id] = previous + quantity
        return max(0, left - previous)
    return left


def to_take(
    supplies: Mapping[VariantId, Supply], wanted: Mapping[VariantId, int]
) -> tuple[Taking, ...] | SoldOut:
    """Pure: whether there is enough of each."""
    used: dict[ProductId, int] = {}
    takings: list[Taking] = []
    for variant_id, quantity in wanted.items():
        supply = supplies.get(variant_id)
        if supply is None or not supply.installed:
            return SoldOut()
        left = available_for_line(supply, quantity, used)
        if left is not None and left < quantity:
            return SoldOut()
        takings.append(
            Taking(
                variant_id=variant_id,
                quantity=quantity,
                quantity_id=supply.quantity_id,
                there_were=supply.there_are,
                product_id=supply.product_id,
            )
        )
    return tuple(takings)


async def hold_goods(
    conn: Connection, wanted: Mapping[VariantId, int]
) -> tuple[Taking, ...] | SoldOut:
    """Under the shared merchant lock, lock shared products then variants in id order.
    A catalog change, a new allocation or an uninstall needs the merchant lock
    exclusively, so membership cannot change between these reads."""
    await all_values(
        conn,
        """
        SELECT p.id FROM product p
        WHERE p.shared_stock IS NOT NULL AND p.id IN (
          SELECT product_id FROM variant WHERE id = ANY(%(variants)s)
        )
        ORDER BY p.id FOR NO KEY UPDATE
        """,
        {"variants": list(wanted)},
        uuid.UUID,
    )
    await all_values(
        conn,
        "SELECT id FROM variant WHERE id = ANY(%(variants)s)"
        " ORDER BY id FOR NO KEY UPDATE",
        {"variants": list(wanted)},
        uuid.UUID,
    )
    # By a statement after the locks, which sees what those before us took.
    return to_take(await supplies_of(conn, list(wanted)), wanted)


async def take(
    conn: Connection, attempt_id: PaymentAttemptId, takings: tuple[Taking, ...]
) -> None:
    """Under the locks of `hold_goods`, which numbers them too."""
    for taking in takings:
        await conn.execute(
            """
            INSERT INTO stock_taking
              (attempt_id, variant_id, number, quantity, quantity_id, there_were,
               product_id)
            VALUES (%(attempt)s, %(variant)s,
                    (SELECT coalesce(max(number), 0) + 1 FROM stock_taking
                     WHERE variant_id = %(variant)s),
                    %(quantity)s, %(quantity_id)s, %(there_were)s, %(product)s)
            """,
            {
                "attempt": attempt_id,
                "variant": taking.variant_id,
                "quantity": taking.quantity,
                "quantity_id": taking.quantity_id,
                "there_were": taking.there_were,
                "product": taking.product_id,
            },
        )


# --- what the merchant does not have --------------------------------------------------


async def hold_back(
    conn: Connection, order_id: OrderId, attempt_id: PaymentAttemptId, now: datetime
) -> None:
    """What the order sold of the shop's stock, all of it, as the merchant does not say
    which it lacks. Under the merchant's lock, as whatever writes the stock."""
    await conn.execute(
        """
        INSERT INTO stock_hold (order_id, variant_id, held_at, product_id)
        SELECT %(order)s, t.variant_id, %(now)s, t.product_id FROM stock_taking t
        WHERE t.attempt_id = %(attempt)s AND t.quantity_id IS NULL
        ORDER BY t.variant_id
        """,
        {"order": order_id, "attempt": attempt_id, "now": now},
    )


async def sell_again(
    conn: Connection, variant_id: VariantId, actor: Actor, now: datetime
) -> None:
    """Its shop's stock changed, or the merchant says that it has it. Under the
    merchant's lock."""
    await _release(conn, variant_id, None, actor, now)


async def release_pool(
    conn: Connection, product_id: ProductId, actor: Actor, now: datetime
) -> None:
    await _release(conn, None, product_id, actor, now)


async def _release(
    conn: Connection,
    variant_id: VariantId | None,
    product_id: ProductId | None,
    actor: Actor,
    now: datetime,
) -> None:
    await conn.execute(
        """
        WITH held AS (
          SELECT order_id, variant_id FROM stock_hold
          WHERE (variant_id = %(variant)s OR product_id = %(product)s OR product_id IN (
            SELECT p.id FROM product p JOIN variant v ON v.product_id = p.id
            WHERE v.id = %(variant)s AND p.shared_stock IS NOT NULL
          )) AND released_at IS NULL
          ORDER BY order_id, variant_id FOR UPDATE
        )
        UPDATE stock_hold h
        SET released_by_kind = %(actor_kind)s, released_by_id = %(actor_id)s,
            released_at = %(now)s
        FROM held
        WHERE h.order_id = held.order_id AND h.variant_id = held.variant_id
        """,
        {
            "variant": variant_id,
            "product": product_id,
            "actor_kind": actor.kind,
            "actor_id": actor.id,
            "now": now,
        },
    )


# --- the merchant's number -----------------------------------------------------------


@dataclass(frozen=True)
class _SaidRow:
    variant_id: VariantId | None
    number: int
    quantity: int | None


@dataclass(frozen=True)
class _SoldRow:
    variant_id: VariantId
    sold: int


@dataclass(frozen=True)
class ShopCounts:
    """What a merchant goes by as it sets a number: what it said last, of a variant or
    (None) of each of the shop's, and how many our buyers took, of any number. Not the
    shop's stock, which a number does not depend on."""

    said: Mapping[VariantId | None, _SaidRow]
    sold: tuple[_SoldRow, ...]


async def shop_counts(conn: Connection, connection_id: ShopConnectionId) -> ShopCounts:
    """A page reads these before what it shows beside them, so that a payment between
    the two refuses its form and is never overlooked."""
    said: dict[VariantId | None, _SaidRow] = {}
    for row in await fetch_all(
        conn,
        """
        SELECT q.variant_id, q.number, q.quantity FROM storefront_quantity q
        WHERE q.connection_id = %(shop)s
          AND NOT EXISTS (
            SELECT 1 FROM storefront_quantity n
            WHERE n.connection_id = q.connection_id
              AND n.variant_id IS NOT DISTINCT FROM q.variant_id
              AND n.number > q.number
          )
        ORDER BY q.id
        """,
        {"shop": connection_id},
        _SaidRow,
    ):
        said[row.variant_id] = row
    sold = await fetch_all(
        conn,
        """
        SELECT s.id AS variant_id, sum(t.quantity)::int AS sold
        FROM shop_variant s
        JOIN stock_taking t ON t.variant_id = s.id
        JOIN payment_attempt a ON a.id = t.attempt_id
        WHERE s.connection_id = %(shop)s AND a.state <> ALL(%(given_back)s)
        GROUP BY s.id
        ORDER BY s.id
        """,
        {"shop": connection_id, "given_back": list(states_that_give_back())},
        _SoldRow,
    )
    return ShopCounts(said, tuple(sold))


def number_for_each(counts: ShopCounts) -> int | None:
    """The number in force for each variant of the shop without one of its own."""
    said = counts.said.get(None)
    return None if said is None else said.quantity


def shown_in(counts: ShopCounts, variant_id: VariantId | None) -> str:
    """A digest of what a number for the variant, or (None) for each, goes by."""
    said = counts.said.get(variant_id)
    digest = hashlib.sha256(f"number={0 if said is None else said.number};".encode())
    for row in counts.sold:
        if variant_id is None or row.variant_id == variant_id:
            digest.update(f"{row.variant_id}={row.sold};".encode())
    return digest.hexdigest()


async def shown_quantity(
    conn: Connection, connection_id: ShopConnectionId, variant_id: VariantId | None
) -> str:
    return shown_in(await shop_counts(conn, connection_id), variant_id)


@dataclass(frozen=True)
class QuantitySet:
    """So many more are sold from now, beside what buyers took before."""


@dataclass(frozen=True)
class SoldSince:
    """A buyer took or gave back some, or the number changed, since the merchant saw it:
    it counts again."""


@dataclass(frozen=True)
class NoSuchVariant:
    """Its shop took it away since."""


async def set_storefront_quantity(
    conn: Connection,
    entry: LockedEntry,
    connection_id: ShopConnectionId,
    variant_id: VariantId | None,
    quantity: int | None,
    seen: str,
    actor: Actor,
    now: datetime,
    rng: random.Random,
) -> QuantitySet | SoldSince | NoSuchVariant:
    """`variant_id` None: for each variant of the shop that has no number of its own.
    `quantity` None: no number from now, and the shop's or the stock holds again.
    `seen` is `shown_quantity` as the form showed it. The entry's lock keeps payments
    waiting; the shop is one of the entry's merchant."""
    if variant_id is not None and not await has_row(
        conn,
        """
        SELECT 1 FROM variant v JOIN product p ON p.id = v.product_id
        WHERE v.id = %(variant)s AND v.connection_id = %(shop)s
          AND p.merchant_id = %(merchant)s
        """,
        {
            "variant": variant_id,
            "shop": connection_id,
            "merchant": entry.merchant_id,
        },
    ):
        return NoSuchVariant()
    if await shown_quantity(conn, connection_id, variant_id) != seen:
        return SoldSince()
    await conn.execute(
        """
        INSERT INTO storefront_quantity
          (id, connection_id, variant_id, number, quantity, created_at, actor_kind,
           actor_id)
        VALUES (%(id)s, %(shop)s, %(variant)s,
                (SELECT coalesce(max(number), 0) + 1 FROM storefront_quantity
                 WHERE connection_id = %(shop)s
                   AND variant_id IS NOT DISTINCT FROM %(variant)s::uuid),
                %(quantity)s, %(now)s, %(actor_kind)s, %(actor_id)s)
        """,
        {
            "id": StorefrontQuantityId(new_uuid7(now, rng)),
            "shop": connection_id,
            "variant": variant_id,
            "quantity": quantity,
            "now": now,
            "actor_kind": actor.kind,
            "actor_id": actor.id,
        },
    )
    return QuantitySet()

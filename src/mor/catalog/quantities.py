"""How many of a variant our storefront sells, and what our buyers took of it
(docs/design-storefront.md §7).

    the merchant's number, if it set one ───┐
    else its stock pool, if that is counted ┴─ less what payments took of that = left

A variant draws on one stock pool, and any number of them may draw on the same one. The
merchant's number is each variant's alone.

A payment takes what it sells before it is asked for, under its merchant's lock, shared,
and then the row locks of its variants' pools. What it took counts until its attempt
ends without money for an order: that state says so by itself, so nothing gives it back
and nothing can forget to. What was taken of a pool counts only while its order waits
for the merchant: that takes it off in its shop then, or its buyer has the money back.
Where the shop takes it off itself, for its copy of the order
(docs/design-in-shop.md §4), it counts until the pool's count is from a read that began
after the copy was made.
What the merchant said it does not have holds its pool back until the count of that
changes. Never commits."""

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
    maybe_value,
)

from mor.audit import Actor
from mor.catalog.entering import LockedEntry
from mor.db.connect import Connection
from mor.ids import (
    OrderId,
    PaymentAttemptId,
    ShopConnectionId,
    StockPoolId,
    StorefrontQuantityId,
    VariantId,
    new_uuid7,
)
from mor.payments.transitions import states_that_give_back


@dataclass(frozen=True, kw_only=True)
class Supply:
    """What there is of a variant for us, and what of that payments took."""

    variant_id: VariantId
    stock_pool_id: StockPoolId
    quantity_id: StorefrontQuantityId | None  # the merchant's number; None: its pool
    is_own: bool  # that number is the variant's, not one for each of its shop's
    there_are: int | None  # None: not counted
    taken: int
    being_paid: int  # of those taken, what is not paid for yet
    held_back: bool  # its merchant said it has none, whatever its shop says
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
    Against a pool counts what was taken from it, by a variant that is gone too, and
    what a variant that draws on it now took while it drew on another: a shop that
    counts otherwise from now frees nothing still being paid for. Only under the locks a
    payment takes does it say what may be taken."""
    rows = await fetch_all(
        conn,
        """
        SELECT v.id AS variant_id, v.stock_pool_id, q.id AS quantity_id,
               q.variant_id IS NOT NULL AS is_own,
               coalesce(q.quantity, s.quantity) AS there_are,
               k.taken, k.being_paid,
               q.id IS NULL AND EXISTS (
                 SELECT 1 FROM stock_hold h
                 WHERE h.stock_pool_id = s.id AND h.released_at IS NULL
               ) AS held_back,
               c.state IS DISTINCT FROM 'uninstalled' AS installed
        FROM variant v JOIN stock_pool s ON s.id = v.stock_pool_id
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
          WHERE a.state <> ALL(%(given_back)s)
            AND ((t.quantity_id = q.id AND t.variant_id = v.id)
              OR (q.id IS NULL AND t.stock_pool_id IS NOT NULL
                AND (t.stock_pool_id = s.id OR t.variant_id IN (
                  SELECT d.id FROM variant d WHERE d.stock_pool_id = s.id
                ))
                AND (NOT EXISTS (
                  SELECT 1 FROM order_ o JOIN order_confirmation c ON c.order_id = o.id
                  WHERE o.attempt_id = a.id AND c.state <> 'awaiting_merchant'
                ) OR EXISTS (
                  SELECT 1 FROM order_ o JOIN order_copy b ON b.order_id = o.id
                  WHERE o.attempt_id = a.id AND b.connection_id = s.connection_id
                    AND b.takes_stock
                    AND (b.made_number > s.counted_to
                      OR b.state IN ('asked', 'deduplicating', 'needs_person'))
                ))
                AND NOT EXISTS (
                  SELECT 1 FROM order_ o JOIN order_copy b ON b.order_id = o.id
                  WHERE o.attempt_id = a.id AND b.connection_id = s.connection_id
                    AND b.takes_stock AND b.made_number <= s.counted_to
                )))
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
    """What a payment is about to take of one variant: of the merchant's number or of a
    pool."""

    variant_id: VariantId
    quantity: int
    quantity_id: StorefrontQuantityId | None
    stock_pool_id: StockPoolId | None
    there_were: int | None


@dataclass(frozen=True)
class SoldOut:
    """Of at least one there are not as many left, or it is not there any more."""


def available_for_line(
    supply: Supply, quantity: int, used: dict[StockPoolId, int]
) -> int | None:
    """What is left for a line beside the earlier ones of its cart, which `used` keeps
    by the pool they draw on."""
    left = left_of(supply)
    if left is None or supply.quantity_id is not None:
        return left
    previous = used.get(supply.stock_pool_id, 0)
    used[supply.stock_pool_id] = previous + quantity
    return max(0, left - previous)


def to_take(
    supplies: Mapping[VariantId, Supply], wanted: Mapping[VariantId, int]
) -> tuple[Taking, ...] | SoldOut:
    """Pure: whether there is enough of each."""
    used: dict[StockPoolId, int] = {}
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
                stock_pool_id=(
                    supply.stock_pool_id if supply.quantity_id is None else None
                ),
                there_were=supply.there_are,
            )
        )
    return tuple(takings)


async def hold_goods(
    conn: Connection, wanted: Mapping[VariantId, int]
) -> tuple[Taking, ...] | SoldOut:
    """Under the merchant's lock, shared, locks the pools the variants draw on, in the
    order of their ids. That is a variant's lock too, for the merchant's number of it:
    it draws on one pool, and which one changes only under the merchant's lock, held
    alone, as do its number and its shop."""
    await all_values(
        conn,
        """
        SELECT s.id FROM stock_pool s
        WHERE s.id IN (
          SELECT v.stock_pool_id FROM variant v WHERE v.id = ANY(%(variants)s)
        )
        ORDER BY s.id FOR NO KEY UPDATE
        """,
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
               stock_pool_id)
            VALUES (%(attempt)s, %(variant)s,
                    (SELECT coalesce(max(number), 0) + 1 FROM stock_taking
                     WHERE stock_pool_id = %(pool)s
                       OR (quantity_id = %(quantity_id)s AND variant_id = %(variant)s)),
                    %(quantity)s, %(quantity_id)s, %(there_were)s, %(pool)s)
            """,
            {
                "attempt": attempt_id,
                "variant": taking.variant_id,
                "quantity": taking.quantity,
                "quantity_id": taking.quantity_id,
                "there_were": taking.there_were,
                "pool": taking.stock_pool_id,
            },
        )


# --- what the merchant does not have --------------------------------------------------


async def hold_back(
    conn: Connection, order_id: OrderId, attempt_id: PaymentAttemptId, now: datetime
) -> None:
    """The pools of what the order sold of the shop's stock, all of them, as the
    merchant does not say which it lacks: the one a variant draws on now, whose count is
    wrong as we hold it, or of one that is gone the one it drew on. Under the merchant's
    lock, as whatever writes the stock."""
    await conn.execute(
        """
        INSERT INTO stock_hold (order_id, variant_id, held_at, stock_pool_id)
        SELECT %(order)s, t.variant_id, %(now)s,
               coalesce(v.stock_pool_id, t.stock_pool_id)
        FROM stock_taking t LEFT JOIN variant v ON v.id = t.variant_id
        WHERE t.attempt_id = %(attempt)s AND t.stock_pool_id IS NOT NULL
        ORDER BY t.variant_id
        """,
        {"order": order_id, "attempt": attempt_id, "now": now},
    )


async def copies_changed_it(
    conn: Connection,
    connection_id: ShopConnectionId,
    stock_pool_id: StockPoolId,
    counted_to: int,
    copy_number: int,
) -> bool:
    """Whether a copy of an order of ours, and not the merchant, may be why the pool's
    count is another at `copy_number` than it was at `counted_to`: one made or cancelled
    between the two, or one the shop may be at. Then the count corrects nothing. One
    cancelled as out of stock puts nothing back, so it changes no count."""
    return await has_row(
        conn,
        """
        SELECT 1 FROM order_copy c JOIN order_ o ON o.id = c.order_id
        JOIN stock_taking t ON t.attempt_id = o.attempt_id
        WHERE c.connection_id = %(shop)s AND c.takes_stock
          AND t.stock_pool_id IS NOT NULL
          AND (t.stock_pool_id = %(pool)s OR t.variant_id IN (
            SELECT v.id FROM variant v WHERE v.stock_pool_id = %(pool)s
          ))
          AND (c.state IN ('asked', 'deduplicating', 'needs_person')
            OR (c.made_number > %(low)s AND c.made_number <= %(high)s)
            OR ((c.state = 'cancelling'
                OR (c.cancelled_number > %(low)s AND c.cancelled_number <= %(high)s))
              AND NOT EXISTS (
                SELECT 1 FROM order_confirmation d
                WHERE d.order_id = o.id AND d.state = 'out_of_stock'
              )))
        """,
        {
            "shop": connection_id,
            "pool": stock_pool_id,
            "low": min(counted_to, copy_number),
            "high": max(counted_to, copy_number),
        },
    )


async def release_pool(
    conn: Connection, stock_pool_id: StockPoolId, actor: Actor, now: datetime
) -> None:
    """Its count changed, or nothing drew on it until now. Under the merchant's lock."""
    await conn.execute(
        """
        WITH held AS (
          SELECT order_id, variant_id FROM stock_hold
          WHERE stock_pool_id = %(pool)s AND released_at IS NULL
          ORDER BY order_id, variant_id FOR UPDATE
        )
        UPDATE stock_hold h
        SET released_by_kind = %(actor_kind)s, released_by_id = %(actor_id)s,
            released_at = %(now)s
        FROM held
        WHERE h.order_id = held.order_id AND h.variant_id = held.variant_id
        """,
        {
            "pool": stock_pool_id,
            "actor_kind": actor.kind,
            "actor_id": actor.id,
            "now": now,
        },
    )


async def sell_again(
    conn: Connection, variant_id: VariantId, actor: Actor, now: datetime
) -> None:
    """The merchant says that it has it after all, and so whatever draws on the same
    pool. Under the merchant's lock."""
    pool_id = await maybe_value(
        conn,
        "SELECT stock_pool_id FROM variant WHERE id = %(variant)s",
        {"variant": variant_id},
        uuid.UUID,
    )
    if pool_id is not None:  # else its shop took it away
        await release_pool(conn, StockPoolId(pool_id), actor, now)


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

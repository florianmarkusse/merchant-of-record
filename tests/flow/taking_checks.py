"""What holds of what buyers took of a storefront's goods, whatever ran at once
(docs/design-storefront.md §7, §10). What is left is worked out here a second way, one
question at a time, and not by the code under test."""

import uuid
from dataclasses import dataclass
from datetime import datetime

from postgresql_kit.rows import all_values, fetch_all, has_row, maybe_value, one_value

from mor.catalog.quantities import left_of, supplies_of
from mor.db.connect import Connection
from mor.ids import ShopConnectionId, StockPoolId, StorefrontQuantityId, VariantId
from mor.payments.attempts import TIME_TO_PAY


async def _number_of(
    conn: Connection, shop: ShopConnectionId, variant_id: VariantId | None
) -> StorefrontQuantityId | None:
    """The newest the merchant said of the variant, or of the shop, if it holds."""
    found = await maybe_value(
        conn,
        """
        SELECT id FROM (
          SELECT id, quantity FROM storefront_quantity
          WHERE connection_id = %(shop)s
            AND variant_id IS NOT DISTINCT FROM %(variant)s::uuid
          ORDER BY number DESC LIMIT 1
        ) newest WHERE quantity IS NOT NULL
        """,
        {"shop": shop, "variant": variant_id},
        uuid.UUID,
    )
    return None if found is None else StorefrontQuantityId(found)


async def left_now(conn: Connection, variant_id: VariantId) -> int | None:
    """Of one that is there. None: its shop does not count it. In several statements, so
    only in one snapshot, under its shop's lock, or while nothing else runs: else the
    variant or its pool may go between two of them."""
    shop = ShopConnectionId(
        await one_value(
            conn,
            "SELECT connection_id FROM variant WHERE id = %(variant)s",
            {"variant": variant_id},
            uuid.UUID,
        )
    )
    number = await _number_of(conn, shop, variant_id)
    if number is None:
        number = await _number_of(conn, shop, None)
    if number is not None:
        there_are = await one_value(
            conn,
            "SELECT quantity FROM storefront_quantity WHERE id = %(number)s",
            {"number": number},
            int,
        )
        return there_are - await _taken_of_number(conn, number, variant_id)
    pool = StockPoolId(
        await one_value(
            conn,
            "SELECT stock_pool_id FROM variant WHERE id = %(variant)s",
            {"variant": variant_id},
            uuid.UUID,
        )
    )
    held_back = await has_row(
        conn,
        "SELECT 1 FROM stock_hold"
        " WHERE stock_pool_id = %(pool)s AND released_at IS NULL",
        {"pool": pool},
    )
    if held_back:
        return 0
    counted = await has_row(
        conn,
        "SELECT 1 FROM stock_pool WHERE id = %(pool)s AND quantity IS NOT NULL",
        {"pool": pool},
    )
    if not counted:
        return None
    quantity = await one_value(
        conn,
        "SELECT quantity FROM stock_pool WHERE id = %(pool)s",
        {"pool": pool},
        int,
    )
    return quantity - await taken_of_pool(conn, pool)


async def _taken_of_number(
    conn: Connection, number: StorefrontQuantityId, variant_id: VariantId
) -> int:
    return await one_value(
        conn,
        """
        SELECT coalesce(sum(t.quantity), 0)::int FROM stock_taking t
        JOIN payment_attempt a ON a.id = t.attempt_id
        WHERE t.quantity_id = %(number)s AND t.variant_id = %(variant)s
          AND a.state NOT IN ('declined', 'expired', 'cancelled', 'captured_again')
        """,
        {"number": number, "variant": variant_id},
        int,
    )


@dataclass(frozen=True, kw_only=True)
class _Taken:
    quantity: int
    decided: bool  # by its merchant, its buyer or the clock
    copy_state: str | None  # of its order's copy in the pool's shop, if any took of it
    made_number: int | None


def _counts(taken: _Taken, counted_to: int) -> bool:
    """Whether what was taken is still in the shop's number as we hold it."""
    match taken.copy_state:
        case "made" | "cancelling" | "cancelled":
            assert taken.made_number is not None, taken
            return taken.made_number > counted_to
        case "asked" | "deduplicating":
            return True
        case "needs_person":
            return taken.made_number is None or taken.made_number > counted_to
        case _:
            return not taken.decided


async def taken_of_pool(conn: Connection, pool: StockPoolId) -> int:
    """What still counts of what was taken from it, or from any pool by a variant that
    draws on it now."""
    drawing = await all_values(
        conn,
        "SELECT id FROM variant WHERE stock_pool_id = %(pool)s ORDER BY id",
        {"pool": pool},
        uuid.UUID,
    )
    counted_to = await one_value(
        conn,
        "SELECT counted_to FROM stock_pool WHERE id = %(pool)s",
        {"pool": pool},
        int,
    )
    takings = await fetch_all(
        conn,
        """
        SELECT t.quantity, coalesce(d.decided_at IS NOT NULL, false) AS decided,
               c.state::text AS copy_state, c.made_number
        FROM stock_taking t
        JOIN stock_pool s ON s.id = %(pool)s
        JOIN payment_attempt a ON a.id = t.attempt_id
        LEFT JOIN order_ o ON o.attempt_id = t.attempt_id
        LEFT JOIN order_confirmation d ON d.order_id = o.id
        LEFT JOIN order_copy c ON c.order_id = o.id AND c.takes_stock
          AND c.connection_id = s.connection_id
        WHERE t.quantity_id IS NULL
          AND (t.stock_pool_id = %(pool)s OR t.variant_id = ANY(%(drawing)s))
          AND a.state IN ('requested', 'action_required', 'authorised', 'cancelling',
                          'captured', 'needs_person')
        ORDER BY t.attempt_id, t.variant_id, s.id, a.id, o.id, d.order_id, c.id
        """,
        {"pool": pool, "drawing": list(drawing)},
        _Taken,
    )
    return sum(each.quantity for each in takings if _counts(each, counted_to))


async def check_takings(conn: Connection) -> None:
    """In any snapshot. As each payment took its goods there was enough beside those
    that count: so those before it that still count, with its own, are no more than
    there were. A payment in a storefront took each line whole, and one of the API
    nothing."""
    oversold = await one_value(
        conn,
        """
        SELECT count(*) FROM stock_taking k
        JOIN payment_attempt b ON b.id = k.attempt_id
        WHERE b.state NOT IN ('declined', 'expired', 'cancelled', 'captured_again')
          AND k.there_were < (
            SELECT sum(t.quantity) FROM stock_taking t
            JOIN payment_attempt a ON a.id = t.attempt_id
            WHERE t.number <= k.number
              AND (t.stock_pool_id = k.stock_pool_id
                OR (t.quantity_id = k.quantity_id AND t.variant_id = k.variant_id))
              AND a.state NOT IN ('declined', 'expired', 'cancelled', 'captured_again')
              -- One decided may have been so before this one: its goods are off the
              -- shop's stock by then, or were never there.
              AND (t.attempt_id = k.attempt_id OR k.quantity_id IS NOT NULL
                   OR NOT EXISTS (
                     SELECT 1 FROM order_ o
                     JOIN order_confirmation c ON c.order_id = o.id
                     WHERE o.attempt_id = t.attempt_id AND c.decided_at IS NOT NULL))
              -- And one whose shop took them off itself, for its copy.
              AND (t.attempt_id = k.attempt_id OR k.quantity_id IS NOT NULL
                   OR NOT EXISTS (
                     SELECT 1 FROM order_ o JOIN order_copy c ON c.order_id = o.id
                     WHERE o.attempt_id = t.attempt_id AND c.takes_stock
                       AND c.made_number IS NOT NULL))
          )
        """,
        {},
        int,
    )
    assert oversold == 0, "more was sold than there was for us"
    of_another_number = await one_value(
        conn,
        """
        SELECT count(*) FROM stock_taking k
        JOIN storefront_quantity q ON q.id = k.quantity_id
        WHERE q.quantity IS DISTINCT FROM k.there_were
          OR (q.variant_id IS NOT NULL AND q.variant_id <> k.variant_id)
        """,
        {},
        int,
    )
    assert of_another_number == 0, "a payment took of a number that is not its own"
    unlike_its_lines = await one_value(
        conn,
        """
        SELECT count(*) FROM payment_attempt a
        JOIN checkout_session_line l ON l.session_id = a.session_id
        LEFT JOIN stock_taking t
          ON t.attempt_id = a.id AND t.variant_id = l.variant_id
        WHERE t.quantity IS DISTINCT FROM
          CASE WHEN l.variant_id IS NULL THEN NULL ELSE l.quantity END
        """,
        {},
        int,
    )
    assert unlike_its_lines == 0, "a payment did not take what it sells"


async def check_what_is_left(conn: Connection) -> None:
    """In any snapshot: of each variant that a payment took, and is there still, the
    code finds as many left as we work out here."""
    sold = await all_values(
        conn,
        """
        SELECT v.id FROM variant v
        WHERE EXISTS (SELECT 1 FROM stock_taking t WHERE t.variant_id = v.id)
        ORDER BY v.id
        """,
        {},
        uuid.UUID,
    )
    supplies = await supplies_of(conn, [VariantId(each) for each in sold])
    for variant_id, supply in supplies.items():
        ours = await left_now(conn, variant_id)
        assert left_of(supply) == ours, f"{ours} are left: {supply}"


async def check_none_left_open(conn: Connection, now: datetime) -> None:
    """Once nothing is due: no payment waits for its buyer past its time."""
    waiting = await one_value(
        conn,
        """
        SELECT count(*) FROM payment_attempt
        WHERE state = 'action_required' AND created_at <= %(before)s
        """,
        {"before": now - TIME_TO_PAY},
        int,
    )
    assert waiting == 0, "a payment waits for a buyer who left"


async def takings_reached(conn: Connection) -> set[str]:
    reached: set[str] = set()
    if await has_row(
        conn, "SELECT 1 FROM stock_taking WHERE quantity_id IS NOT NULL", {}
    ):
        reached.add("a payment took of a number")
    if await has_row(conn, "SELECT 1 FROM stock_taking WHERE quantity_id IS NULL", {}):
        reached.add("a payment took of the shop's stock")
    if await has_row(
        conn,
        """
        SELECT 1 FROM stock_taking k
        WHERE k.there_were < (
            SELECT sum(t.quantity) FROM stock_taking t
            WHERE t.number <= k.number
              AND (t.stock_pool_id = k.stock_pool_id
                OR (t.quantity_id = k.quantity_id AND t.variant_id = k.variant_id))
          )
        """,
        {},
    ):
        reached.add("sold what a payment gave back")
    if await has_row(
        conn,
        """
        SELECT 1 FROM stock_taking k JOIN stock_taking t
          ON t.stock_pool_id = k.stock_pool_id AND t.variant_id > k.variant_id
        """,
        {},
    ):
        reached.add("two variants sold from one pool")
    if await has_row(
        conn,
        """
        SELECT 1 FROM stock_taking k
        JOIN stock_taking t ON t.stock_pool_id = k.stock_pool_id
        JOIN variant v ON v.id = k.variant_id JOIN variant w ON w.id = t.variant_id
        WHERE v.product_id <> w.product_id
        """,
        {},
    ):
        reached.add("one good sold from two listings")
    if await has_row(
        conn,
        """
        SELECT 1 FROM outbox o JOIN payment_attempt a ON a.id = o.aggregate_id
        WHERE o.message_type = 'payment_cancel_wanted' AND a.state = 'cancelled'
          AND o.actor_id = 'payments'
        """,
        {},
    ):
        reached.add("a payment left open ended")
    return reached

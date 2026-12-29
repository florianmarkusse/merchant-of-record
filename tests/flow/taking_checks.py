"""What holds of what buyers took of a storefront's goods, whatever ran at once
(docs/design-storefront.md §7, §10). What is left is worked out here a second way, one
question at a time, and not by the code under test."""

import uuid
from datetime import datetime

from postgresql_kit.rows import has_row, maybe_value, one_value

from mor.db.connect import Connection
from mor.ids import ShopConnectionId, StorefrontQuantityId, VariantId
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
    """Of one that is there. None: its shop does not count it."""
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
    pool = (
        await maybe_value(
            conn,
            """SELECT p.id FROM product p JOIN variant v ON p.id = v.product_id
        WHERE v.id = %(variant)s AND p.shared_stock IS NOT NULL""",
            {"variant": variant_id},
            uuid.UUID,
        )
        if number is None
        else None
    )
    taken = await one_value(
        conn,
        """
        SELECT coalesce(sum(t.quantity), 0)::int FROM stock_taking t
        JOIN payment_attempt a ON a.id = t.attempt_id
        WHERE (t.variant_id = %(variant)s OR t.product_id = %(pool)s)
          AND t.quantity_id IS NOT DISTINCT FROM %(number)s::uuid
          AND a.state IN ('requested', 'action_required', 'authorised', 'cancelling',
                          'captured', 'needs_person')
          AND (t.quantity_id IS NOT NULL OR NOT EXISTS (
            SELECT 1 FROM order_ o
            JOIN order_confirmation c ON c.order_id = o.id
            WHERE o.attempt_id = t.attempt_id AND c.decided_at IS NOT NULL
          ))
        """,
        {"variant": variant_id, "number": number, "pool": pool},
        int,
    )
    if number is not None:
        there_are = await one_value(
            conn,
            "SELECT quantity FROM storefront_quantity WHERE id = %(number)s",
            {"number": number},
            int,
        )
        return there_are - taken
    held_back = await has_row(
        conn,
        "SELECT 1 FROM stock_hold"
        " WHERE (variant_id = %(variant)s OR product_id = %(pool)s)"
        " AND released_at IS NULL",
        {"variant": variant_id, "pool": pool},
    )
    if held_back:
        return 0
    if pool is not None:
        return (
            await one_value(
                conn,
                "SELECT shared_stock FROM product WHERE id = %(pool)s",
                {"pool": pool},
                int,
            )
            - taken
        )
    counted = await has_row(
        conn,
        "SELECT 1 FROM variant WHERE id = %(variant)s AND stock IS NOT NULL",
        {"variant": variant_id},
    )
    if not counted:
        return None
    stock = await one_value(
        conn,
        "SELECT stock FROM variant WHERE id = %(variant)s",
        {"variant": variant_id},
        int,
    )
    return stock - taken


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
            WHERE t.variant_id = k.variant_id AND t.number <= k.number
              AND t.quantity_id IS NOT DISTINCT FROM k.quantity_id
              AND a.state NOT IN ('declined', 'expired', 'cancelled', 'captured_again')
              -- One decided may have been so before this one: its goods are off the
              -- shop's stock by then, or were never there.
              AND (t.attempt_id = k.attempt_id OR k.quantity_id IS NOT NULL
                   OR NOT EXISTS (
                     SELECT 1 FROM order_ o
                     JOIN order_confirmation c ON c.order_id = o.id
                     WHERE o.attempt_id = t.attempt_id AND c.decided_at IS NOT NULL))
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
            WHERE t.variant_id = k.variant_id AND t.number <= k.number
              AND t.quantity_id IS NOT DISTINCT FROM k.quantity_id
          )
        """,
        {},
    ):
        reached.add("sold what a payment gave back")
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

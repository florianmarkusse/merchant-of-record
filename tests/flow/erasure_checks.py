"""What holds of a buyer's details in any run (docs/design-in-shop.md §2)."""

import uuid
from datetime import timedelta

from postgresql_kit.rows import all_values, has_row

from mor.db.connect import Connection


async def check_details_go_when_due(conn: Connection) -> None:
    """A checkout that has not ended keeps all, and one that has is scheduled. Its
    details are all there until the step ran, 7 days after the end at the earliest, and
    after that only its order's address is."""
    wrong = await all_values(
        conn,
        """
        WITH ending AS (
          SELECT s.id,
            s.state IN ('expired', 'canceled', 'completed') AS ended,
            (SELECT min(o.created_at) FROM outbox o WHERE o.aggregate_id = s.id
               AND o.message_type IN ('checkout_session_expired',
                                      'checkout_session_completed')) AS ended_at,
            (SELECT count(*) FROM outbox o WHERE o.aggregate_id = s.id
               AND o.message_type = 'checkout_details_erasure_due') AS scheduled,
            EXISTS (SELECT 1 FROM outbox_delivery d WHERE d.aggregate_id = s.id
               AND d.consumer = 'checkout_details_erase'
               AND d.handled_at IS NOT NULL) AS ran
          FROM checkout_session s
        )
        SELECT e.id FROM ending e
        WHERE e.scheduled <> (CASE WHEN e.ended THEN 1 ELSE 0 END)
          OR (e.ran AND EXISTS (SELECT 1 FROM checkout_details t
                                WHERE t.session_id = e.id))
          OR EXISTS (
            SELECT 1 FROM checkout_address a
            LEFT JOIN order_ r ON r.address_id = a.id
            WHERE a.session_id = e.id
              AND ((a.erased_at IS NOT NULL) <> (e.ran AND r.id IS NULL)
                   OR a.erased_at < e.ended_at + %(kept)s))
        ORDER BY e.id
        """,
        # Written out, so that a changed constant is seen.
        {"kept": timedelta(days=7)},
        uuid.UUID,
    )
    assert wrong == [], f"details kept or erased wrongly: {wrong}"


async def any_erased(conn: Connection) -> bool:
    return await has_row(
        conn, "SELECT 1 FROM checkout_address WHERE erased_at IS NOT NULL LIMIT 1", {}
    )

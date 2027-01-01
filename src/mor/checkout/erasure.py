"""Deleting what a buyer told us, 7 days after its checkout ended
(docs/design-in-shop.md §2). Whoever ends a session schedules it in the same
transaction. Never commits."""

import random
from datetime import datetime, timedelta

from messaging_kit.outcome import Applied, ConsumerOutcome, Stale

from mor.audit import Actor, ActorKind
from mor.checkout.records import LockedSession, SessionState
from mor.db.connect import Connection
from mor.ids import ActorId
from mor.messaging.facts import CheckoutDetailsErasureDueV1
from mor.messaging.store import append_fact


DETAILS_KEPT_FOR = timedelta(days=7)
ERASURE = Actor(ActorKind.SYSTEM, ActorId("details_erasure"))


async def schedule_erasure(
    conn: Connection, session: LockedSession, now: datetime, rng: random.Random
) -> None:
    """With the change that ends the session."""
    await append_fact(
        conn,
        CheckoutDetailsErasureDueV1(checkout_session_id=session.id),
        ERASURE,
        now,
        rng,
        deliver_at=now + DETAILS_KEPT_FOR,
    )


async def erase_details(
    conn: Connection, session: LockedSession | None, now: datetime
) -> ConsumerOutcome:
    """Consumer `checkout_details_erase`, the session locked: what the shop sent, and
    each address but that of the order. The countries, goods and prices stay."""
    if session is None:
        return Stale()
    match session.state:
        case (
            SessionState.OPEN
            | SessionState.QUOTING
            | SessionState.QUOTED
            | SessionState.REFUSED
            | SessionState.PAYING
        ):
            # Not ended: a payment that is not final keeps its session `paying`. Its
            # end schedules this again.
            return Stale()
        case SessionState.EXPIRED | SessionState.CANCELED | SessionState.COMPLETED:
            pass  # never left again, so no address is added
    details = await conn.execute(
        "DELETE FROM checkout_details WHERE session_id = %(session)s",
        {"session": session.id},
    )
    addresses = await conn.execute(
        """
        WITH given AS (
          SELECT a.id FROM checkout_address a
          WHERE a.session_id = %(session)s AND a.erased_at IS NULL
            AND NOT EXISTS (SELECT 1 FROM order_ o
              WHERE o.session_id = a.session_id AND o.address_id = a.id)
          ORDER BY a.id FOR UPDATE OF a
        )
        UPDATE checkout_address c
        SET name = NULL, email = NULL, phone_dial_code = NULL, phone_number = NULL,
            line1 = NULL, line2 = NULL, city = NULL, region = NULL, postcode = NULL,
            erased_at = %(now)s
        FROM given WHERE c.id = given.id
        """,
        {"session": session.id, "now": now},
    )
    requests = await conn.execute(
        """
        UPDATE shop_checkout SET request_sha256 = NULL
        WHERE session_id = %(session)s AND request_sha256 IS NOT NULL
        """,
        {"session": session.id},
    )
    if details.rowcount + addresses.rowcount + requests.rowcount == 0:
        return Stale()
    return Applied()

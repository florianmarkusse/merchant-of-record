"""The order a capture makes (docs/design-payments.md §5).

    payment_captured ─▶ order_create (local, the session's lock): the order,
        the capture's journal entry, the session `completed`, and
        checkout_session_completed + order_paid. One that sells from its shop's own
        stock waits for its merchant (`mor.orders.confirming`). Its shops may get it
        too (`mor.order_copies`).

"One order per session" and "one per capture" are unique keys: a
redelivered fact finds the order made and changes nothing.
"""

import base64
import random
from datetime import datetime

from messaging_kit.outcome import Applied, ConsumerOutcome, Stale
from postgresql_kit.rows import has_row, one_value

from mor.audit import Actor, ActorKind
from mor.checkout.erasure import schedule_erasure
from mor.checkout.quotes import read_made_quote
from mor.checkout.records import LockedSession, SessionState
from mor.checkout.sessions import address_country, set_session_state
from mor.db.connect import Connection
from mor.ids import ActorId, CarrierCode, MarketLoadId, OrderId, ServiceCode, new_uuid7
from mor.ledger.store import record_entry
from mor.messaging.facts import (
    CheckoutSessionCompletedV1,
    OrderConfirmationDueV1,
    OrderPaidV1,
    PaymentCapturedV1,
)
from mor.messaging.store import append_fact
from mor.order_copies.store import ask_copies
from mor.orders.confirmations import (
    TIME_TO_CONFIRM,
    insert_confirmation,
    sells_from_stock,
)
from mor.orders.posting import capture_entry
from mor.orders.records import OrderState
from mor.payments.attempts import read_attempt
from mor.payments.transitions import AttemptState


ACTOR = Actor(ActorKind.SYSTEM, ActorId("order_create"))


async def service_carrier(
    conn: Connection, load_id: MarketLoadId, service: ServiceCode
) -> CarrierCode:
    carrier = await one_value(
        conn,
        "SELECT carrier FROM shipping_service"
        " WHERE load_id = %(load)s AND code = %(service)s",
        {"load": load_id, "service": service},
        str,
    )
    return CarrierCode(carrier)


def _buyer_token(rng: random.Random) -> str:
    """The order page's bearer secret: 32 random bytes."""
    return base64.urlsafe_b64encode(rng.randbytes(32)).decode().rstrip("=")


async def create_order(
    conn: Connection,
    session: LockedSession,
    captured: PaymentCapturedV1,
    now: datetime,
    rng: random.Random,
) -> ConsumerOutcome:
    """Consumer `order_create`, the session locked: one order per session
    (its unique key), for the captured attempt."""
    attempt_id = captured.payment_attempt_id
    attempt = await read_attempt(conn, attempt_id)
    assert attempt.state == AttemptState.CAPTURED
    quote = await read_made_quote(conn, attempt.quote_id)
    order_id = OrderId(new_uuid7(now, rng))
    inserted = await has_row(
        conn,
        """
        INSERT INTO order_
          (id, session_id, attempt_id, merchant_id, quote_id, option_no,
           address_id, state, paid_at, buyer_token, created_at)
        VALUES (%(id)s, %(session)s, %(attempt)s, %(merchant)s, %(quote)s,
                %(option_no)s, %(address)s, %(state)s, %(now)s, %(buyer_token)s,
                %(now)s)
        ON CONFLICT (session_id) DO NOTHING
        RETURNING id
        """,
        {
            "id": order_id,
            "session": session.id,
            "attempt": attempt.id,
            "merchant": session.merchant_id,
            "quote": quote.id,
            "option_no": attempt.option_no,
            "address": quote.address_id,
            "state": OrderState.PAID,
            "now": now,
            "buyer_token": _buyer_token(rng),
        },
    )
    if not inserted:
        return Stale()  # made already
    if await sells_from_stock(conn, attempt.id):
        expires_at = now + TIME_TO_CONFIRM
        await insert_confirmation(conn, order_id, expires_at)
        await append_fact(
            conn,
            OrderConfirmationDueV1(order_id=order_id),
            ACTOR,
            now,
            rng,
            deliver_at=expires_at,
        )
    await ask_copies(conn, order_id, attempt.id, ACTOR, now, rng)
    country = await address_country(conn, quote.address_id)
    option = quote.options[attempt.option_no]
    entry = capture_entry(
        order_id,
        attempt.id,
        quote,
        attempt.option_no,
        session.lines,
        session.merchant_id,
        attempt.psp_account_id,
        country,
        await service_carrier(conn, quote.load_id, option.service),
        now,
        ACTOR,
        now,
        rng,
    )
    await record_entry(conn, entry)
    await set_session_state(
        conn, session, SessionState.COMPLETED, session.address_id, session.quote_id
    )
    await schedule_erasure(conn, session, now, rng)
    await append_fact(
        conn,
        CheckoutSessionCompletedV1(checkout_session_id=session.id, order_id=order_id),
        ACTOR,
        now,
        rng,
    )
    await append_fact(
        conn,
        OrderPaidV1(
            order_id=order_id,
            checkout_session_id=session.id,
            merchant_id=session.merchant_id,
        ),
        ACTOR,
        now,
        rng,
    )
    return Applied()

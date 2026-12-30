"""What becomes of an order that waits for its merchant, and cancelling any order
(docs/design-storefront.md §7). Each step decides by the state under the order's row
lock, so whoever commits first wins and the other is told. An order that will not be
sent is refunded in the same transaction; it never had a shipment.

    confirm            the merchant has it: `order_confirmation_confirmed` ─▶ its label
    say_out_of_stock   the merchant does not: refunded, and not sold on until its shop's
                       stock changes
    time_out         ← order_confirmation_due (local): no answer in 2 days: refunded
    confirm_taken    ← order_copy_made (local): its shops took all of it from their own
                       stock, and its merchant wants its label then: as `confirm`
    cancel_order       the buyer or the merchant, whether it waits or has a shipment

Never commits."""

import random
from dataclasses import dataclass
from datetime import datetime

from messaging_kit.outcome import Applied, ConsumerOutcome, Stale

from mor.audit import Actor, ActorKind
from mor.catalog.entering import LockedEntry
from mor.catalog.quantities import hold_back
from mor.db.connect import Connection
from mor.ids import ActorId, OrderId
from mor.messaging.facts import OrderConfirmationConfirmedV1, OrderNotSentV1
from mor.messaging.store import append_fact
from mor.order_copies.flow import record_what_was_not_taken
from mor.order_copies.store import shops_took_it_all
from mor.orders.confirmations import (
    Confirmation,
    decide,
    read_confirmation,
    will_not_be_sent,
)
from mor.orders.records import ConfirmationState
from mor.orders.store import LockedOrder, lock_order, read_order
from mor.refunds.requests import refund_unsent
from mor.shipments.cancellations import read_cancellation
from mor.shipments.cancelling import IsAReturn, OnItsWay, ask_cancel
from mor.shipments.records import Cancellation, CancellationState
from mor.shipments.store import order_shipment


TIMER = Actor(ActorKind.SYSTEM, ActorId("order_confirmation_expire"))
SHOPS_STOCK = Actor(ActorKind.SYSTEM, ActorId("order_confirm_taken"))


@dataclass(frozen=True)
class Decided:
    pass


@dataclass(frozen=True)
class NoSuchOrder:
    """Not the merchant's, or one that never waited."""


@dataclass(frozen=True)
class DecidedBefore:
    """By the merchant itself, its buyer or the clock."""

    state: ConfirmationState


async def _waiting(
    conn: Connection, entry: LockedEntry, order_id: OrderId
) -> LockedOrder | NoSuchOrder | DecidedBefore:
    """The merchant's lock, then the order's: no step that holds an order locks a
    merchant."""
    if await read_order(conn, entry.merchant_id, order_id) is None:
        return NoSuchOrder()
    order = await lock_order(conn, order_id)
    confirmation = await read_confirmation(conn, order_id)
    if confirmation is None:
        return NoSuchOrder()
    if confirmation.state != ConfirmationState.AWAITING_MERCHANT:
        return DecidedBefore(confirmation.state)
    return order


async def confirm(
    conn: Connection,
    entry: LockedEntry,
    order_id: OrderId,
    actor: Actor,
    now: datetime,
    rng: random.Random,
) -> Decided | NoSuchOrder | DecidedBefore:
    order = await _waiting(conn, entry, order_id)
    if isinstance(order, NoSuchOrder | DecidedBefore):
        return order
    await decide(conn, order, ConfirmationState.CONFIRMED, actor, now)
    await append_fact(
        conn, OrderConfirmationConfirmedV1(order_id=order.id), actor, now, rng
    )
    await record_what_was_not_taken(conn, order, actor, now, rng)
    return Decided()


async def confirm_taken(
    conn: Connection, order: LockedOrder, now: datetime, rng: random.Random
) -> ConsumerOutcome:
    """Consumer `order_confirm_taken`, the order locked. Of an order that several shops
    sold, the last copy made confirms it."""
    confirmation = await read_confirmation(conn, order.id)
    if (
        confirmation is None
        or confirmation.state != ConfirmationState.AWAITING_MERCHANT
        or not await shops_took_it_all(conn, order)
    ):
        return Stale()
    await decide(conn, order, ConfirmationState.CONFIRMED, SHOPS_STOCK, now)
    confirmed = OrderConfirmationConfirmedV1(order_id=order.id)
    await append_fact(conn, confirmed, SHOPS_STOCK, now, rng)
    return Applied()


async def say_out_of_stock(
    conn: Connection,
    entry: LockedEntry,
    order_id: OrderId,
    actor: Actor,
    now: datetime,
    rng: random.Random,
) -> Decided | NoSuchOrder | DecidedBefore:
    """The entry's lock keeps a payment, and news of the shop's stock, from crossing
    what is held back."""
    order = await _waiting(conn, entry, order_id)
    if isinstance(order, NoSuchOrder | DecidedBefore):
        return order
    await decide(conn, order, ConfirmationState.OUT_OF_STOCK, actor, now)
    await hold_back(conn, order.id, order.attempt_id, now)
    not_sent = OrderNotSentV1(order_id=order.id)
    await append_fact(conn, not_sent, actor, now, rng)
    await refund_unsent(conn, order, actor, now, rng)
    return Decided()


async def time_out(
    conn: Connection, order: LockedOrder, now: datetime, rng: random.Random
) -> ConsumerOutcome:
    """Consumer `order_confirmation_expire`, the order locked: the time only
    starts it."""
    confirmation = await read_confirmation(conn, order.id)
    assert confirmation is not None, order.id  # made with the fact
    if confirmation.state != ConfirmationState.AWAITING_MERCHANT:
        return Stale()
    await decide(conn, order, ConfirmationState.TIMED_OUT, TIMER, now)
    not_sent = OrderNotSentV1(order_id=order.id)
    await append_fact(conn, not_sent, TIMER, now, rng)
    await refund_unsent(conn, order, TIMER, now, rng)
    return Applied()


# --- cancelling ----------------------------------------------------------------------


@dataclass(frozen=True)
class NoShipmentYet:
    """It was paid or confirmed a moment ago."""


def _ended(confirmation: Confirmation) -> Cancellation:
    """An order that is not sent, told as any cancelled one."""
    assert confirmation.decided_by_kind is not None  # a CHECK, as the next two
    assert confirmation.decided_by_id is not None
    assert confirmation.decided_at is not None
    return Cancellation(
        state=CancellationState.CANCELLED,
        asked_by=Actor(confirmation.decided_by_kind, confirmation.decided_by_id),
        asked_at=confirmation.decided_at,
        ended_at=confirmation.decided_at,
    )


async def order_cancellation(
    conn: Connection, order_id: OrderId
) -> Cancellation | None:
    """How it stands, for a page."""
    confirmation = await read_confirmation(conn, order_id)
    if confirmation is not None and will_not_be_sent(confirmation):
        return _ended(confirmation)
    shipment = await order_shipment(conn, order_id)
    return None if shipment is None else await read_cancellation(conn, shipment.id)


async def cancel_order(
    conn: Connection,
    order_id: OrderId,
    actor: Actor,
    now: datetime,
    rng: random.Random,
) -> Cancellation | OnItsWay | NoShipmentYet:
    """Asked again, by whomever, it is the same one. The order's lock, then its
    shipment's."""
    order = await lock_order(conn, order_id)
    confirmation = await read_confirmation(conn, order_id)
    if confirmation is not None:
        if confirmation.state == ConfirmationState.AWAITING_MERCHANT:
            await decide(conn, order, ConfirmationState.CANCELLED, actor, now)
            not_sent = OrderNotSentV1(order_id=order.id)
            await append_fact(conn, not_sent, actor, now, rng)
            await refund_unsent(conn, order, actor, now, rng)
            confirmation = await read_confirmation(conn, order_id)
            assert confirmation is not None, order_id
        if will_not_be_sent(confirmation):
            return _ended(confirmation)
    shipment = await order_shipment(conn, order_id)
    if shipment is None:
        return NoShipmentYet()
    asked = await ask_cancel(conn, shipment.id, actor, now, rng)
    assert not isinstance(asked, IsAReturn)  # `order_shipment` gives no return
    return asked

"""What holds of every order that waits for its merchant, or did, whatever ran at once
(docs/design-storefront.md §7, §10)."""

from dataclasses import dataclass
from datetime import datetime

from postgresql_kit.rows import fetch_all, one_value

from mor.audit import ActorKind
from mor.db.connect import Connection
from mor.ids import OrderId, StockPoolId, VariantId
from mor.orders.confirmations import TIME_TO_CONFIRM
from mor.orders.records import ConfirmationState


UNSENT = (
    ConfirmationState.OUT_OF_STOCK,
    ConfirmationState.TIMED_OUT,
    ConfirmationState.CANCELLED,
)


@dataclass(frozen=True, kw_only=True)
class _Standing:
    """An order beside all that its waiting has to agree with."""

    order_id: OrderId
    paid_at: datetime
    state: ConfirmationState | None
    expires_at: datetime | None
    decided_by_kind: ActorKind | None
    decided_at: datetime | None
    from_stock: int  # how many variants its payment took from its shop's stock
    held: int  # how many are, or were, held back for it
    shipments: int
    cancelled: bool  # its shipment
    captured: int
    refunds: int
    refunded: int
    paid_back: int  # of the refunds, those the PSP made
    for_that: int  # of the refunds, those that say why it was not sent
    disputes: int
    lost: int


async def _standings(conn: Connection) -> list[_Standing]:
    return await fetch_all(
        conn,
        """
        SELECT o.id AS order_id, o.paid_at, c.state, c.expires_at, c.decided_by_kind,
          c.decided_at, a.amount_minor AS captured,
          (SELECT count(*) FROM stock_taking t
            WHERE t.attempt_id = a.id AND t.quantity_id IS NULL) AS from_stock,
          (SELECT count(*) FROM stock_hold h WHERE h.order_id = o.id) AS held,
          (SELECT count(*) FROM shipment s WHERE s.order_id = o.id) AS shipments,
          EXISTS (SELECT 1 FROM shipment s WHERE s.order_id = o.id
                  AND s.booking_state = 'cancelled') AS cancelled,
          (SELECT count(*) FROM refund r WHERE r.order_id = o.id) AS refunds,
          (SELECT coalesce(sum(r.amount_minor), 0)::bigint FROM refund r
            WHERE r.order_id = o.id) AS refunded,
          (SELECT count(*) FROM refund r
            WHERE r.order_id = o.id AND r.state = 'succeeded') AS paid_back,
          (SELECT count(*) FROM refund r
            WHERE r.order_id = o.id AND r.reason =
              CASE WHEN c.state IN ('out_of_stock', 'timed_out')
                THEN 'out_of_stock'::refund_reason
                ELSE 'cancelled'::refund_reason END) AS for_that,
          (SELECT count(*) FROM dispute d WHERE d.attempt_id = a.id) AS disputes,
          (SELECT count(*) FROM dispute d
            WHERE d.attempt_id = a.id AND d.state = 'lost') AS lost
        FROM order_ o JOIN payment_attempt a ON a.id = o.attempt_id
        LEFT JOIN order_confirmation c ON c.order_id = o.id
        ORDER BY o.id, a.id, c.order_id
        """,
        {},
        _Standing,
    )


def _check_refunds(order: _Standing) -> None:
    """Once, whole and for the reason it was not sent, or not at all."""
    assert order.refunds <= 1, f"refunded twice: {order}"
    if order.refunds == 1:
        assert order.refunded == order.captured, f"not refunded whole: {order}"
        assert order.for_that == 1, f"refunded for another reason: {order}"


def _check_standing(order: _Standing) -> None:
    assert (order.state is not None) == (order.from_stock > 0), order
    _check_refunds(order)
    match order.state:
        case None | ConfirmationState.CONFIRMED:
            assert order.held == 0, order
            if not order.cancelled:
                assert order.refunds == 0, f"refunded though sent: {order}"
        case ConfirmationState.AWAITING_MERCHANT:
            assert order.expires_at == order.paid_at + TIME_TO_CONFIRM, order
            assert order.held == 0, order
            assert order.shipments == 0, f"a label before the answer: {order}"
            assert order.refunds == 0, f"refunded while it waits: {order}"
        case (
            ConfirmationState.OUT_OF_STOCK
            | ConfirmationState.TIMED_OUT
            | ConfirmationState.CANCELLED
        ):
            assert order.shipments == 0, f"a label though not sent: {order}"
            if order.disputes == 0:
                # In the transaction that decided it.
                assert order.refunds == 1, f"not refunded: {order}"
            is_out = order.state == ConfirmationState.OUT_OF_STOCK
            assert order.held == (order.from_stock if is_out else 0), order
    if order.state == ConfirmationState.TIMED_OUT:
        assert order.decided_by_kind == ActorKind.SYSTEM, order
        assert order.decided_at is not None and order.expires_at is not None
        assert order.decided_at >= order.expires_at, f"before its time: {order}"


@dataclass(frozen=True, kw_only=True)
class _HeldRow:
    order_id: OrderId
    variant_id: VariantId
    stock_pool_id: StockPoolId
    quantity: int | None
    copied: bool  # its shop took of it for an order of ours


@dataclass(frozen=True)
class _HeldKey:
    order_id: OrderId
    variant_id: VariantId


@dataclass(frozen=True)
class Seen:
    """What the looks before found, to which each one adds."""

    decided: dict[OrderId, _Standing]
    held: dict[_HeldKey, _HeldRow]


def nothing_seen() -> Seen:
    return Seen({}, {})


async def check_confirmations(conn: Connection, seen: Seen) -> None:
    """In any snapshot. An order is decided once and for good, and what is held back is
    so only while the count of its pool is as it was."""
    for order in await _standings(conn):
        _check_standing(order)
        before = seen.decided.get(order.order_id)
        if before is not None:
            assert (order.state, order.decided_at) == (
                before.state,
                before.decided_at,
            ), f"decided twice: {before}, {order}"
        elif order.state != ConfirmationState.AWAITING_MERCHANT:
            seen.decided[order.order_id] = order
    for held in await fetch_all(
        conn,
        """
        SELECT h.order_id, h.variant_id, s.id AS stock_pool_id, s.quantity,
               EXISTS (
                 SELECT 1 FROM order_copy c JOIN order_ o ON o.id = c.order_id
                 JOIN stock_taking t ON t.attempt_id = o.attempt_id
                 WHERE c.takes_stock AND c.connection_id = s.connection_id
                   AND (t.stock_pool_id = s.id OR t.variant_id = h.variant_id)
               ) AS copied
        FROM stock_hold h JOIN stock_pool s ON s.id = h.stock_pool_id
        WHERE h.released_at IS NULL
        ORDER BY h.order_id, h.variant_id, s.id
        """,
        {},
        _HeldRow,
    ):
        first = seen.held.setdefault(_HeldKey(held.order_id, held.variant_id), held)
        if held.copied:
            continue  # its count may change for our copy, which corrects nothing
        assert held == first, f"its shop corrected its stock: {first}, {held}"


async def check_confirmations_ended(conn: Connection) -> None:
    """Drained, past the 2 days of each, and every dispute ended: each order has its
    shipment, or its buyer has the money back, by us or by its bank."""
    for order in await _standings(conn):
        _check_standing(order)
        assert order.state != ConfirmationState.AWAITING_MERCHANT, order
        is_sent = order.state not in UNSENT
        assert order.shipments == (1 if is_sent else 0), order
        if is_sent and not order.cancelled:
            continue
        if order.lost == 0:
            assert order.refunds == 1, f"its buyer never got it back: {order}"
        if order.disputes == 0:
            assert order.paid_back == 1, f"the PSP never gave it back: {order}"


async def confirmations_reached(conn: Connection) -> set[str]:
    """What the steps themselves do not tell."""
    reached: set[str] = set()
    for order in await _standings(conn):
        if order.state == ConfirmationState.TIMED_OUT:
            reached.add("an order timed out")
        if order.state in UNSENT and order.refunds == 0:
            reached.add("a dispute took an unsent order's money")
    held_up = await one_value(
        conn,
        """
        SELECT count(*) FROM refund r
        JOIN order_confirmation c ON c.order_id = r.order_id
        WHERE r.actor_id = 'dispute_refunds_resume' AND c.state <> 'confirmed'
        """,
        {},
        int,
    )
    if held_up > 0:
        reached.add("a refund a dispute held up")
    before_the_answer = await one_value(
        conn,
        """
        SELECT count(*) FROM dispute d
        JOIN order_ o ON o.attempt_id = d.attempt_id
        JOIN order_confirmation c ON c.order_id = o.id
        WHERE d.recorded_at <= c.decided_at
        """,
        {},
        int,
    )
    if before_the_answer > 0:
        reached.add("a dispute before the answer")
    return reached

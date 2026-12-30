"""What holds of every copy of an order in its merchant's shop, whatever ran at once
(docs/design-in-shop.md §4): what we hold beside the shop's rows, in one snapshot."""

from dataclasses import dataclass

from postgresql_kit.rows import fetch_all, has_row

from mor.checkout import addresses
from mor.db.connect import Connection
from mor.ids import OrderCopyId, ShopOrderId
from mor.messaging.guard import DuplicateGuard
from mor.order_copies.records import OrderCopyState
from mor.orders.records import ConfirmationState
from tests.flow.storefront_actions import BUYERS_ADDRESS


COPY_MILESTONES = (
    "a copy made",
    "a copy cancelled",
    "a copy not wanted",
    "a copy the shop had too few for",
    "a copy that takes no stock after all",
    "a second copy cancelled",
    "a copy waited for a person",
    "a copy of an order out of stock cancelled",
    "a copy given back to the stock",
    "an answer on a copy lost",
    "confirmed as its shop took the goods",
    "waits though its merchant wants its label at once",
)
UNDER_WAY = (
    OrderCopyState.ASKED,
    OrderCopyState.DEDUPLICATING,
    OrderCopyState.CANCELLING,
)


@dataclass(frozen=True, kw_only=True)
class _Standing:
    """A copy beside the shop's orders with its reference."""

    id: OrderCopyId
    state: OrderCopyState
    guard: DuplicateGuard
    takes_stock: bool
    shop_order_id: ShopOrderId | None
    confirmation: ConfirmationState | None
    sent: bool  # its order has a shipment that nobody cancelled
    unsent: bool  # its order never leaves
    connected: bool  # its shop has our app, and we its key
    lost_goods: bool  # its shop no longer has a variant of it, so takes no such order
    sends: int
    there: int
    open_there: int
    named_open: bool  # the one we name, and not cancelled
    named_took: bool | None
    named_put_back: bool | None
    others_kept: int  # not ours to keep, and cancelled without their goods put back


async def _standings(conn: Connection) -> list[_Standing]:
    return await fetch_all(
        conn,
        """
        SELECT c.id, c.state, a.copy_guard AS guard, c.takes_stock, c.shop_order_id,
          w.state AS confirmation,
          EXISTS (SELECT 1 FROM shipment s WHERE s.order_id = c.order_id
                  AND s.sequence = 0 AND s.booking_state <> 'cancelled') AS sent,
          coalesce(w.state IN ('out_of_stock', 'timed_out', 'cancelled'), false)
            OR EXISTS (SELECT 1 FROM shipment s WHERE s.order_id = c.order_id
                       AND s.sequence = 0 AND s.booking_state = 'cancelled') AS unsent,
          n.state = 'connected' AND n.write_key IS NOT NULL AS connected,
          EXISTS (SELECT 1 FROM order_copy_line l
                  WHERE l.copy_id = c.id AND NOT EXISTS (
                    SELECT 1 FROM fake_vendor.shop_fake_variant v
                    WHERE v.shop = n.shop_domain AND v.variant = l.platform_variant_id
                  )) AS lost_goods,
          (SELECT coalesce(sum(r.sends), 0)::int FROM order_copy_request r
            WHERE r.copy_id = c.id AND r.operation = 'create') AS sends,
          (SELECT count(*) FROM fake_vendor.shop_fake_order f
            WHERE f.reference = c.id::text) AS there,
          (SELECT count(*) FROM fake_vendor.shop_fake_order f
            WHERE f.reference = c.id::text AND NOT f.cancelled) AS open_there,
          coalesce(NOT k.cancelled, false) AS named_open,
          k.took_stock AS named_took, k.put_back AS named_put_back,
          (SELECT count(*) FROM fake_vendor.shop_fake_order f
            WHERE f.reference = c.id::text AND f.cancelled AND NOT f.put_back
              AND f.id IS DISTINCT FROM c.shop_order_id) AS others_kept
        FROM order_copy c
        JOIN shop_connection n ON n.id = c.connection_id
        JOIN shop_app a ON a.id = n.app_id
        LEFT JOIN order_confirmation w ON w.order_id = c.order_id
        LEFT JOIN fake_vendor.shop_fake_order k ON k.id = c.shop_order_id
        ORDER BY c.id, n.id, a.id, w.order_id, k.id
        """,
        {},
        _Standing,
    )


def _check(copy: _Standing) -> None:
    if copy.guard != DuplicateGuard.COMPENSABLE:
        assert copy.open_there <= 1, f"two of one order in its shop: {copy}"
    assert copy.there <= copy.sends, copy
    assert copy.others_kept == 0, f"the shop lost what a second one took: {copy}"
    match copy.state:
        case OrderCopyState.MADE:
            assert copy.open_there == 1 and copy.named_open, copy
            assert copy.named_took == copy.takes_stock, copy
        case OrderCopyState.CANCELLED:
            assert copy.open_there == 0 and copy.unsent, copy
            is_out = copy.confirmation == ConfirmationState.OUT_OF_STOCK
            assert copy.named_put_back == (not is_out), copy
        case OrderCopyState.NOT_WANTED:
            assert copy.open_there == 0 and copy.unsent, copy
        case OrderCopyState.NOT_TAKEN | OrderCopyState.FAILED:
            assert copy.open_there == 0, copy
        case (
            OrderCopyState.ASKED
            | OrderCopyState.DEDUPLICATING
            | OrderCopyState.NEEDS_PERSON
        ):
            pass
        case OrderCopyState.CANCELLING:
            assert copy.unsent, copy


async def _check_confirmed_by_shops(conn: Connection) -> None:
    """In any snapshot: only an order whose every taking from stock its shops took was
    confirmed by that, and none waits on that nobody will look at again."""
    assert not await has_row(
        conn,
        """
        SELECT 1 FROM order_confirmation w
        JOIN order_ o ON o.id = w.order_id
        JOIN stock_taking t ON t.attempt_id = o.attempt_id
        LEFT JOIN shop_variant v ON v.id = t.variant_id
        LEFT JOIN order_copy c
          ON c.order_id = o.id AND c.connection_id = v.connection_id
        WHERE w.decided_by_id = 'order_confirm_taken' AND t.quantity_id IS NULL
          AND v.id IS NOT NULL
          AND (c.id IS NULL OR c.made_number IS NULL OR NOT c.takes_stock
               OR c.label_booking <> 'once_taken')
        """,
        {},
    ), "a label by goods that no shop took"
    assert not await has_row(
        conn,
        """
        SELECT 1 FROM order_confirmation w
        WHERE w.state = 'awaiting_merchant'
          AND EXISTS (SELECT 1 FROM order_copy c WHERE c.order_id = w.order_id)
          AND NOT EXISTS (
            SELECT 1 FROM order_copy c WHERE c.order_id = w.order_id
              AND (c.state <> 'made' OR NOT c.takes_stock
                   OR c.label_booking <> 'once_taken'))
          AND NOT EXISTS (
            SELECT 1 FROM order_copy c
            JOIN outbox m ON m.aggregate_id = c.id
            JOIN outbox_delivery d ON d.message_id = m.id
            WHERE c.order_id = w.order_id AND d.consumer = 'order_confirm_taken'
              AND d.handled_at IS NULL)
        """,
        {},
    ), "its shop took all of it, and it waits for its merchant"


async def check_copies(conn: Connection) -> None:
    """In any snapshot."""
    await _check_confirmed_by_shops(conn)
    for copy in await _standings(conn):
        _check(copy)
    for private in (BUYERS_ADDRESS[addresses.EMAIL], BUYERS_ADDRESS[addresses.PHONE]):
        assert not await has_row(
            conn,
            "SELECT 1 FROM fake_vendor.shop_fake_order"
            " WHERE strpos(body, %(private)s) > 0",
            {"private": private},
        ), "a shop knows the buyer's email or phone"


async def check_copies_ended(conn: Connection) -> None:
    """Drained, every order decided, and a person ended what waited for them: a shop
    that has our app has each order that is sent, once, and none that is not. What its
    orders took is in the count we hold."""
    for copy in await _standings(conn):
        _check(copy)
        assert copy.state not in UNDER_WAY, copy
        if not copy.connected:
            continue
        if copy.sent and not (copy.lost_goods and copy.state == OrderCopyState.FAILED):
            assert copy.state == OrderCopyState.MADE, f"not in its shop: {copy}"
        if copy.unsent:
            assert copy.open_there == 0, f"in its shop, and never sent: {copy}"
    assert not await has_row(
        conn,
        """
        SELECT 1 FROM order_copy c
        JOIN order_ o ON o.id = c.order_id
        JOIN stock_taking t ON t.attempt_id = o.attempt_id
        JOIN variant v ON v.id = t.variant_id AND v.connection_id = c.connection_id
        JOIN product p ON p.id = v.product_id
        JOIN stock_pool s ON s.id = v.stock_pool_id
        JOIN shop_connection n ON n.id = c.connection_id
        WHERE c.takes_stock AND t.stock_pool_id IS NOT NULL
          AND n.state = 'connected' AND p.state = 'active'
          AND (c.made_number > s.counted_to OR c.cancelled_number > s.counted_to)
        """,
        {},
    ), "what a copy took is never read off the count"


async def copies_reached(conn: Connection) -> set[str]:
    reached: set[str] = set()
    for copy in await _standings(conn):
        if copy.state == OrderCopyState.MADE:
            reached.add("a copy made")
        if copy.state == OrderCopyState.NOT_WANTED:
            reached.add("a copy not wanted")
        if copy.state == OrderCopyState.CANCELLED:
            reached.add("a copy cancelled")
            if copy.confirmation == ConfirmationState.OUT_OF_STOCK:
                reached.add("a copy of an order out of stock cancelled")
            elif copy.named_took:
                reached.add("a copy given back to the stock")
        if copy.there > 1:
            reached.add("a second copy cancelled")
    if await has_row(
        conn,
        """
        SELECT 1 FROM order_copy_request
        WHERE operation = 'create' AND state = 'refused'
        """,
        {},
    ):
        reached.add("a copy the shop had too few for")
    if await has_row(
        conn,
        """
        SELECT 1 FROM order_copy c
        WHERE NOT c.takes_stock AND c.made_number IS NOT NULL
          AND EXISTS (SELECT 1 FROM order_copy_request r WHERE r.copy_id = c.id
                      AND r.operation = 'create' AND r.state = 'refused')
        """,
        {},
    ):
        reached.add("a copy that takes no stock after all")
    if await has_row(
        conn,
        "SELECT 1 FROM order_confirmation WHERE decided_by_id = 'order_confirm_taken'",
        {},
    ):
        reached.add("confirmed as its shop took the goods")
    if await has_row(
        conn,
        """
        SELECT 1 FROM order_copy c JOIN order_confirmation w ON w.order_id = c.order_id
        WHERE c.label_booking = 'once_taken' AND c.had_too_few
          AND w.decided_at IS NOT NULL
        """,
        {},
    ):
        reached.add("waits though its merchant wants its label at once")
    if await has_row(conn, "SELECT 1 FROM order_copy_request WHERE sends > 1", {}):
        reached.add("an answer on a copy lost")
    return reached

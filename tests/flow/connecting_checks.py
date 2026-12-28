"""What holds of every shop's connection (docs/design-storefront.md §9, §10), whatever
the merchant, the platform and the worker did, in whatever order."""

from dataclasses import dataclass

from postgresql_kit.connection import transaction
from postgresql_kit.rows import fetch_all, has_row, maybe_value, one_value

from mor.db.connect import Connection
from mor.ids import MerchantId, ShopConnectionId, ShopDomain
from mor.shops.records import ConnectionState, LockedConnection
from mor.shops.store import lock_connection
from tests.flow.payment_checks import check_no_advisory_lock_is_held
from tests.helpers import KEYS


CONNECTED = ConnectionState.CONNECTED
NEEDS_RECONNECT = ConnectionState.NEEDS_RECONNECT
UNINSTALLED = ConnectionState.UNINSTALLED

# What may follow what in a connection's history. Nothing follows itself: a renewal of
# a connected shop is no change, and one that is uninstalled is not asked again.
NEXT_STATES = {
    None: (CONNECTED,),
    CONNECTED: (NEEDS_RECONNECT, UNINSTALLED),
    NEEDS_RECONNECT: (CONNECTED, UNINSTALLED),
    UNINSTALLED: (CONNECTED,),
}


@dataclass(frozen=True)
class _Id:
    id: ShopConnectionId


async def connections(conn: Connection) -> list[LockedConnection]:
    """Every connection with its tokens opened, by its shop's address."""
    found: list[LockedConnection] = []
    async with transaction(conn):
        ids = await fetch_all(
            conn,
            "SELECT id FROM shop_connection ORDER BY shop_domain, id",
            {},
            _Id,
        )
        for each in ids:
            found.append(await lock_connection(conn, KEYS, each.id))
    return found


@dataclass(frozen=True)
class _Change:
    number: int
    state: ConnectionState


async def history(
    conn: Connection, connection_id: ShopConnectionId
) -> list[ConnectionState]:
    changes = await fetch_all(
        conn,
        """
        SELECT number, state FROM shop_connection_change
        WHERE connection_id = %(connection)s ORDER BY number
        """,
        {"connection": connection_id},
        _Change,
    )
    states: list[ConnectionState] = []
    for place, change in enumerate(changes):
        assert change.number == place + 1, changes
        states.append(change.state)
    return states


async def _facts(
    conn: Connection, connection_id: ShopConnectionId, message_type: str
) -> int:
    return await one_value(
        conn,
        """
        SELECT count(*) FROM outbox
        WHERE aggregate_id = %(connection)s AND message_type::text = %(type)s
        """,
        {"connection": connection_id, "type": message_type},
        int,
    )


@dataclass(frozen=True)
class _Standing:
    """A connection without its tokens, read without a lock."""

    id: ShopConnectionId
    state: ConnectionState
    access_number: int


async def _check_connection(conn: Connection, connection: _Standing) -> None:
    states = await history(conn, connection.id)
    before: ConnectionState | None = None
    for state in states:
        assert state in NEXT_STATES[before], states
        before = state
    assert before == connection.state, (states, connection)
    connected = await _facts(conn, connection.id, "shop_connected")
    assert connected == states.count(CONNECTED), (connected, states)
    uninstalled = await _facts(conn, connection.id, "shop_uninstalled")
    assert uninstalled == states.count(UNINSTALLED), (uninstalled, states)
    # Every token given has its renewal, and the one in force still waits for it.
    due = await _facts(conn, connection.id, "shop_access_due")
    assert due == connection.access_number, (due, connection)
    if connection.state == CONNECTED:
        waits = await has_row(
            conn,
            """
            SELECT 1 FROM outbox o JOIN outbox_delivery d ON d.message_id = o.id
            WHERE o.aggregate_id = %(connection)s
              AND o.message_type = 'shop_access_due' AND d.handled_at IS NULL
              AND (o.payload ->> 'access_number')::integer = %(number)s
            """,
            {"connection": connection.id, "number": connection.access_number},
        )
        assert waits, f"nothing will renew {connection}"


async def check_every_connection(conn: Connection) -> None:
    """What holds in any snapshot, also while workers and requests are at it."""
    standing = await fetch_all(
        conn,
        "SELECT id, state, access_number FROM shop_connection ORDER BY id",
        {},
        _Standing,
    )
    for connection in standing:
        await _check_connection(conn, connection)


async def check_connections(conn: Connection) -> None:
    """And what holds while nobody is at work."""
    await check_every_connection(conn)
    # Each webhook the platform counts as taken is stored once, and no other is.
    taken = await one_value(
        conn,
        "SELECT count(*) FROM fake_vendor.shop_fake_webhook WHERE push = 'delivered'",
        {},
        int,
    )
    stored = await one_value(conn, "SELECT count(*) FROM shop_inbox", {}, int)
    assert stored == taken, (stored, taken)
    await check_no_advisory_lock_is_held(conn)


@dataclass(frozen=True)
class _Merchant:
    id: MerchantId


async def merchant_ids(conn: Connection) -> set[MerchantId]:
    found = await fetch_all(conn, "SELECT id FROM merchant ORDER BY id", {}, _Merchant)
    return {merchant.id for merchant in found}


# --- what the platform would say -----------------------------------------------------


async def token_is_of_this_install(
    conn: Connection, connection: LockedConnection
) -> bool:
    """Whether the shop, as it is now, gave out the access token we hold."""
    assert connection.access is not None
    return await has_row(
        conn,
        """
        SELECT 1 FROM fake_vendor.shop_fake_access a
        JOIN fake_vendor.shop_fake_shop s
          ON s.flavour = a.flavour AND s.app = a.app AND s.shop = a.shop
        WHERE a.token = %(token)s AND a.shop = %(shop)s AND s.installed
          AND a.install = s.install
        """,
        {"token": connection.access.token, "shop": connection.shop_domain},
    )


async def refresh_is_good(conn: Connection, connection: LockedConnection) -> bool:
    """Whether the shop would take the refresh token we hold."""
    assert connection.access is not None
    assert connection.access.refresh_token is not None
    return await has_row(
        conn,
        """
        SELECT 1 FROM fake_vendor.shop_fake_refresh r
        JOIN fake_vendor.shop_fake_shop s
          ON s.flavour = r.flavour AND s.app = r.app AND s.shop = r.shop
        WHERE r.token = %(token)s AND r.shop = %(shop)s AND NOT r.ended
          AND s.installed AND r.install = s.install
        """,
        {"token": connection.access.refresh_token, "shop": connection.shop_domain},
    )


async def last_uninstall_was_told(conn: Connection, shop: ShopDomain) -> bool:
    """Whether we have the webhook of the shop's last uninstall."""
    push = await maybe_value(
        conn,
        """
        SELECT push::text FROM fake_vendor.shop_fake_webhook
        WHERE shop = %(shop)s AND about = 'app/uninstalled'
        ORDER BY seq DESC LIMIT 1
        """,
        {"shop": shop},
        str,
    )
    return push == "delivered"


async def webhooks_waiting(conn: Connection, shop: ShopDomain) -> int:
    return await one_value(
        conn,
        """
        SELECT count(*) FROM fake_vendor.shop_fake_webhook
        WHERE shop = %(shop)s AND push <> 'delivered'
        """,
        {"shop": shop},
        int,
    )


# --- the worker ----------------------------------------------------------------------


async def unhandled_but_renewals(conn: Connection) -> int:
    """Deliveries left beside the renewals, the next night's comparison, and the ends of
    checkouts and carts, which always wait for their moment."""
    return await one_value(
        conn,
        """
        SELECT count(*) FROM outbox_delivery d JOIN outbox o ON o.id = d.message_id
        WHERE d.handled_at IS NULL
          AND o.message_type NOT IN (
            'shop_access_due', 'catalog_run_due', 'checkout_session_expiry_due',
            'cart_expiry_due', 'payment_abandon_due', 'order_confirmation_due'
          )
        """,
        {},
        int,
    )

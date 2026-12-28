"""What holds of every storefront and cart, whatever ran at once
(docs/design-storefront.md §6, §10)."""

import random
from dataclasses import dataclass
from datetime import datetime, timedelta

from messaging_kit.outcome import Failed
from postgresql_kit.connection import transaction
from postgresql_kit.rows import fetch_all, one_value

from mor.db.connect import Connection
from mor.ids import CartId, MerchantId, StorefrontId, StorefrontSlug, VariantId
from mor.messaging.routing import ConsumerName
from mor.messaging.worker import find_candidates, run_one
from mor.storefront.carts import lock_cart, set_quantity
from mor.storefront.records import CART_LIFETIME, StorefrontState
from tests.flow.payment_checks import crash_in_a_local_step
from tests.helpers import ENV, KEYS, Wired


# From each state, the ones that may follow.
FOLLOWS: dict[StorefrontState | None, frozenset[StorefrontState]] = {
    None: frozenset({StorefrontState.PREVIEW}),
    StorefrontState.PREVIEW: frozenset({StorefrontState.LIVE, StorefrontState.CLOSED}),
    StorefrontState.LIVE: frozenset({StorefrontState.PAUSED, StorefrontState.CLOSED}),
    StorefrontState.PAUSED: frozenset({StorefrontState.LIVE, StorefrontState.CLOSED}),
    StorefrontState.CLOSED: frozenset({StorefrontState.PREVIEW}),
}


@dataclass(frozen=True, kw_only=True)
class _Standing:
    merchant_id: MerchantId
    storefront_id: StorefrontId | None
    state: StorefrontState | None
    installed: int


@dataclass(frozen=True)
class _Change:
    storefront_id: StorefrontId
    number: int
    state: StorefrontState


async def check_storefronts(conn: Connection) -> None:
    """In any snapshot, which each statement here is one of: every merchant with a shop
    has one, which is closed exactly while none of its shops has our app."""
    standings = await fetch_all(
        conn,
        """
        SELECT m.id AS merchant_id, s.id AS storefront_id, s.state,
               (SELECT count(*) FROM shop_connection c
                WHERE c.merchant_id = m.id AND c.state <> 'uninstalled') AS installed
        FROM merchant m LEFT JOIN storefront s ON s.merchant_id = m.id
        WHERE EXISTS (SELECT 1 FROM shop_connection c WHERE c.merchant_id = m.id)
        ORDER BY m.id, s.id
        """,
        {},
        _Standing,
    )
    for standing in standings:
        assert standing.state is not None, standing
        is_closed = standing.state == StorefrontState.CLOSED
        assert is_closed == (standing.installed == 0), standing
    changes = await fetch_all(
        conn,
        """
        SELECT storefront_id, number, state FROM storefront_change
        ORDER BY storefront_id, number
        """,
        {},
        _Change,
    )
    last: _Change | None = None
    for change in changes:
        if last is None or last.storefront_id != change.storefront_id:
            last = None
        assert change.number == (1 if last is None else last.number + 1), change
        assert change.state in FOLLOWS[None if last is None else last.state], change
        last = change
    unlike_its_last = await one_value(
        conn,
        """
        SELECT count(*) FROM storefront s WHERE s.state <> (
          SELECT c.state FROM storefront_change c WHERE c.storefront_id = s.id
          ORDER BY c.number DESC LIMIT 1
        )
        """,
        {},
        int,
    )
    assert unlike_its_last == 0, "a storefront without its last change"
    not_kept = await one_value(
        conn,
        """
        SELECT count(*) FROM storefront s
        JOIN storefront_slug k ON k.slug = s.slug
        WHERE CASE WHEN s.state IN ('live', 'paused') THEN k.live_at IS NULL
          ELSE k.live_at IS NOT NULL AND NOT EXISTS (
            SELECT 1 FROM storefront_change c
            WHERE c.storefront_id = s.id AND c.state = 'live'
          ) END
        """,
        {},
        int,
    )
    assert not_kept == 0, "a slug that was live is not kept, or one that was not is"


@dataclass(frozen=True)
class _KeptSlug:
    slug: StorefrontSlug
    storefront_id: StorefrontId


async def check_kept_slugs(
    conn: Connection, kept: dict[StorefrontSlug, StorefrontId]
) -> None:
    """A slug that buyers could find a storefront at stays its own. `kept`: those of
    the looks before, to which this one adds."""
    found = await fetch_all(
        conn,
        """
        SELECT slug, storefront_id FROM storefront_slug
        WHERE live_at IS NOT NULL ORDER BY slug
        """,
        {},
        _KeptSlug,
    )
    now = {each.slug: each.storefront_id for each in found}
    for slug, storefront_id in kept.items():
        assert now.get(slug) == storefront_id, f"{slug} is not kept"
    kept.update(now)


async def storefronts_reached(conn: Connection) -> set[str]:
    reached: set[str] = set()
    closed = await one_value(
        conn, "SELECT count(*) FROM storefront_change WHERE state = 'closed'", {}, int
    )
    if closed > 0:
        reached.add("a storefront closed")
    again = await one_value(
        conn,
        "SELECT count(*) FROM storefront_change WHERE state = 'preview' AND number > 1",
        {},
        int,
    )
    if again > 0:
        reached.add("a closed storefront opened again")
    outlived = await one_value(
        conn,
        """
        SELECT count(*) FROM maker k
        WHERE EXISTS (SELECT 1 FROM checkout_session_line l WHERE l.maker_id = k.id)
          AND NOT EXISTS (
            SELECT 1 FROM shop_connection c
            WHERE c.merchant_id = k.merchant_id AND c.forgotten_at IS NULL
          )
        """,
        {},
        int,
    )
    if outlived > 0:
        reached.add("a sold maker outlived its shop")
    return reached


async def _end_what_is_due(
    conn: Connection, wired: Wired, now: datetime, rng: random.Random
) -> None:
    """Each cart's worker dies at it once."""
    for candidate in await find_candidates(conn, now, 1000):
        if candidate.consumer == ConsumerName.CART_EXPIRE:
            await crash_in_a_local_step(candidate, now, rng)
            result = await run_one(conn, wired.http, ENV, KEYS, candidate, now, rng)
            assert not isinstance(result, Failed), result


@dataclass(frozen=True)
class _CartRow:
    id: CartId


async def _carts(conn: Connection) -> list[CartId]:
    found = await fetch_all(conn, "SELECT id FROM cart ORDER BY id", {}, _CartRow)
    return [each.id for each in found]


# A run's drain moves the clock by less: the ends of 2 days to answer, and a night.
DRAINED_IN = timedelta(days=5)


async def check_carts_end(
    conn: Connection, wired: Wired, clock: list[datetime], rng: random.Random
) -> set[str]:
    """At a run's end, as it moves the clock by two months: every other cart changes
    a few days before its time is over, and stays for as long again."""
    clock[0] += CART_LIFETIME - DRAINED_IN
    changed: list[CartId] = []
    for number, cart_id in enumerate(await _carts(conn)):
        async with transaction(conn):
            cart = await lock_cart(conn, cart_id, clock[0])
            if cart is not None and number % 2 == 0:
                variant_id = VariantId(cart_id)  # of no product, which a cart may name
                await set_quantity(conn, cart, variant_id, 1, clock[0])
                changed.append(cart_id)
    clock[0] += DRAINED_IN
    await _end_what_is_due(conn, wired, clock[0], rng)
    assert await _carts(conn) == changed, "a cart went before its time, or stayed"
    clock[0] += CART_LIFETIME
    await _end_what_is_due(conn, wired, clock[0], rng)
    assert await _carts(conn) == [], "carts past their time"
    return {"a cart ended"} if changed else set()

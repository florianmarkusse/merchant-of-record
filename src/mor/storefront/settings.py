"""What a merchant decides about its storefront (docs/design-storefront.md §6), under
its row lock (`LockedEntry`). Never commits."""

from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from postgresql_kit.rows import has_row

from mor.audit import Actor
from mor.catalog.entering import LockedEntry
from mor.config import Environment
from mor.db.connect import Connection
from mor.merchants.records import KybState
from mor.merchants.store import read_merchant
from mor.storefront.records import StorefrontState
from mor.storefront.store import move, storefront_of


@dataclass(frozen=True)
class Moved:
    """It has the state asked for, now or already."""


@dataclass(frozen=True)
class NotMoved:
    reason: Literal[
        "no_storefront", "closed", "not_approved", "not_live", "not_yet", "example"
    ]


async def go_live(
    conn: Connection,
    entry: LockedEntry,
    environment: Environment,
    actor: Actor,
    now: datetime,
) -> Moved | NotMoved:
    """The merchant's own step, from preview or pause."""
    storefront = await storefront_of(conn, entry.merchant_id)
    if storefront is None:
        return NotMoved("no_storefront")
    match storefront.state:
        case StorefrontState.LIVE:
            return Moved()
        case StorefrontState.CLOSED:
            return NotMoved("closed")
        case StorefrontState.PREVIEW | StorefrontState.PAUSED:
            pass
    if storefront.example:
        return NotMoved("example")
    # Until a storefront's order waits for its merchant's confirmation
    # (docs/design-storefront.md §7): it would book its label at once.
    if environment == Environment.PROD:
        return NotMoved("not_yet")
    seller = await read_merchant(conn, entry.merchant_id)
    assert seller is not None, "the entry holds its lock"
    if seller.kyb_state != KybState.APPROVED:
        return NotMoved("not_approved")
    await move(conn, storefront, StorefrontState.LIVE, actor, now)
    return Moved()


async def pause(
    conn: Connection, entry: LockedEntry, actor: Actor, now: datetime
) -> Moved | NotMoved:
    """No checkout starts from now. One that is open can be paid until it expires."""
    storefront = await storefront_of(conn, entry.merchant_id)
    if storefront is None:
        return NotMoved("no_storefront")
    match storefront.state:
        case StorefrontState.PAUSED:
            return Moved()
        case StorefrontState.PREVIEW | StorefrontState.CLOSED:
            return NotMoved("not_live")
        case StorefrontState.LIVE:
            await move(conn, storefront, StorefrontState.PAUSED, actor, now)
            return Moved()


async def list_on_marketplace(
    conn: Connection, entry: LockedEntry, *, listed: bool
) -> Moved | NotMoved:
    """Whether what it sells may also be shown on our shared marketplace."""
    changed = await has_row(
        conn,
        "UPDATE storefront SET marketplace_listed = %(listed)s"
        " WHERE merchant_id = %(merchant)s RETURNING id",
        {"listed": listed, "merchant": entry.merchant_id},
    )
    return Moved() if changed else NotMoved("no_storefront")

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
from mor.merchants.records import KybState, Merchant
from mor.merchants.store import read_merchant, set_names, was_approved
from mor.storefront.records import Storefront, StorefrontState
from mor.storefront.store import move, storefront_of


@dataclass(frozen=True)
class Moved:
    """It has the state asked for, now or already."""


type LiveBlocker = Literal["closed", "example", "no_emails", "not_approved"]


@dataclass(frozen=True)
class NotMoved:
    reason: LiveBlocker | Literal["no_storefront", "not_live"]


def live_blocker(
    storefront: Storefront, seller: Merchant, environment: Environment
) -> LiveBlocker | None:
    """Why it cannot go live now, for the page and the step alike."""
    if storefront.state == StorefrontState.CLOSED:
        return "closed"
    if storefront.example:
        return "example"
    # Until a merchant is emailed about an order that waits for it (the notify slice,
    # docs/README.md): one it misses is refunded after 2 days, and costs it our fees.
    if environment == Environment.PROD:
        return "no_emails"
    if seller.kyb_state != KybState.APPROVED:
        return "not_approved"
    return None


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
    if storefront.state == StorefrontState.LIVE:
        return Moved()
    seller = await read_merchant(conn, entry.merchant_id)
    assert seller is not None, "the entry holds its lock"
    blocker = live_blocker(storefront, seller, environment)
    if blocker is not None:
        return NotMoved(blocker)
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


@dataclass(frozen=True)
class NameSet:
    """Buyers see it from now."""


@dataclass(frozen=True)
class NameSettled:
    """We approved the merchant under the name it has: only staff change it."""


async def set_name(
    conn: Connection, entry: LockedEntry, name: str, actor: Actor, now: datetime
) -> NameSet | NameSettled:
    """The name buyers see. Nobody is approved and then takes a brand's name."""
    if await was_approved(conn, entry.merchant_id):
        return NameSettled()
    seller = await read_merchant(conn, entry.merchant_id)
    assert seller is not None, "the entry holds its lock"
    await set_names(conn, seller.id, seller.legal_name, name, actor, now)
    return NameSet()

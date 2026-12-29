"""What we decide of a merchant (docs/design-storefront.md §6): whether it is approved,
its names and its storefront's address, in one step under its row lock. The staff page
and `python -m mor.merchants kyb` both come here. Never commits."""

import random
from dataclasses import dataclass
from datetime import datetime

from mor.audit import Actor
from mor.db.connect import Connection
from mor.ids import MerchantId, StorefrontSlug
from mor.merchants.records import KybState
from mor.merchants.store import (
    find_merchant,
    lock_merchant,
    read_merchant,
    set_kyb_state,
    set_names,
)
from mor.storefront.store import change_slug, storefront_of


@dataclass(frozen=True)
class Names:
    legal_name: str
    display_name: str
    slug: StorefrontSlug | None  # None: it has no storefront


@dataclass(frozen=True)
class Naming:
    """`seen` is what the person decided on, as the merchant may change its name until
    it is approved."""

    seen: Names
    wanted: Names


@dataclass(frozen=True)
class Settled:
    """It is as asked, now or already."""


@dataclass(frozen=True)
class NoSuchMerchant:
    pass


@dataclass(frozen=True)
class ChangedSince:
    """Its names or address are not those the person saw."""


@dataclass(frozen=True)
class AddressTaken:
    """Another storefront has it, or was live there."""


async def settle_merchant(
    conn: Connection,
    merchant_id: MerchantId,
    state: KybState | None,
    naming: Naming | None,
    actor: Actor,
    now: datetime,
    rng: random.Random,
) -> Settled | NoSuchMerchant | ChangedSince | AddressTaken:
    """None leaves what it is of as it stands. A refusal wrote nothing."""
    if await find_merchant(conn, merchant_id) is None:
        return NoSuchMerchant()
    await lock_merchant(conn, merchant_id)
    seller = await read_merchant(conn, merchant_id)
    if naming is not None:
        storefront = await storefront_of(conn, merchant_id)
        slug = None if storefront is None else storefront.slug
        wanted = naming.wanted
        if naming.seen != Names(seller.legal_name, seller.display_name, slug):
            return ChangedSince()
        if storefront is not None and wanted.slug is not None:
            if not await change_slug(conn, storefront, wanted.slug, now):
                return AddressTaken()
        if wanted != naming.seen:
            await set_names(
                conn, merchant_id, wanted.legal_name, wanted.display_name, actor, now
            )
    if state is not None and state != seller.kyb_state:
        await set_kyb_state(conn, merchant_id, state, actor, now, rng)
    return Settled()

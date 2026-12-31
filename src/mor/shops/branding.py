"""How a shop looks, read for its merchant's storefront (docs/design-storefront.md §6):

    catalog_page_due (a run's first page) ─▶ shop_brand_read (effect)

So it is read with each comparison: as the shop connects, every night, and when a person
asks. It is a step of its own, as a shop's products never wait for its logo."""

import random
import uuid
from dataclasses import dataclass
from datetime import datetime

import httpx2
from messaging_kit.outcome import Applied, Done, NoCall, RetryLater, Stale, StepResult
from postgresql_kit.rows import has_row, one_value

from mor.audit import Actor, ActorKind
from mor.config import Environment
from mor.db.connect import Connection
from mor.ids import ActorId, CatalogRunId, ShopConnectionId
from mor.messaging.facts import CatalogPageDueV1
from mor.sealed import SecretKeys
from mor.shops import registry
from mor.shops.port import AccessRefused, BrandResult, RateLimited, ShopBrand
from mor.shops.records import ConnectionState
from mor.shops.store import lock_connection, lock_state
from mor.shops.syncing import HeldShop, held_shop, no_answer
from mor.storefront.brands import record_brand
from mor.vendor_failures import OutcomeUnknown, Unavailable, UndecodableBody


READER = Actor(ActorKind.SYSTEM, ActorId("shop_brand_read"))


@dataclass(frozen=True)
class BrandWanted:
    """With which run, and what opens the shop's token."""

    due: CatalogPageDueV1
    secret_keys: SecretKeys


async def _has_newer_run(conn: Connection, run_id: CatalogRunId) -> bool:
    """Which reads it again, and later than this one. Under the connection's row lock,
    which numbers the runs."""
    return await has_row(
        conn,
        """
        SELECT 1 FROM catalog_run r
        WHERE r.id = %(run)s AND EXISTS (
          SELECT 1 FROM catalog_run n
          WHERE n.connection_id = r.connection_id AND n.number > r.number
        )
        """,
        {"run": run_id},
    )


async def prepare_brand(
    conn: Connection, wanted: BrandWanted, now: datetime, rng: random.Random
) -> NoCall | HeldShop:
    run_id = wanted.due.catalog_run_id
    if wanted.due.page != 1:
        return NoCall(Stale())
    connection_id = ShopConnectionId(
        await one_value(
            conn,
            "SELECT connection_id FROM catalog_run WHERE id = %(run)s",
            {"run": run_id},
            uuid.UUID,
        )
    )
    connection = await lock_connection(conn, wanted.secret_keys, connection_id)
    shop = await held_shop(conn, wanted.secret_keys, connection, now, rng)
    if shop is None or await _has_newer_run(conn, run_id):
        return NoCall(Stale())  # connecting it again starts a run
    return shop


async def ask_brand(
    http: httpx2.AsyncClient, environment: Environment, shop: HeldShop
) -> BrandResult:
    return await registry.read_brand(
        http,
        environment,
        shop.app,
        shop.shop_domain,
        shop.token,
        shop.now,
        shop.rng,
    )


async def complete_brand(
    conn: Connection,
    wanted: BrandWanted,
    shop: HeldShop,
    result: BrandResult,
    now: datetime,
    rng: random.Random,
) -> StepResult:
    match result:
        case Unavailable() | OutcomeUnknown() | UndecodableBody() | AccessRefused():
            return await no_answer(
                conn, wanted.secret_keys, shop, result, READER, now, rng
            )
        case RateLimited():
            return RetryLater("asked too often")
        case ShopBrand():
            pass
    # So that nothing is written of a shop that left, whose data may be deleted.
    if await lock_state(conn, shop.connection_id) != ConnectionState.CONNECTED:
        return Done(Stale())
    if await _has_newer_run(conn, wanted.due.catalog_run_id):
        return Done(Stale())
    await record_brand(conn, shop.connection_id, result)
    return Done(Applied())

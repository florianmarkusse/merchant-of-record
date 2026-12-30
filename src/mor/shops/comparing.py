"""A shop's whole catalog compared with ours (docs/design-storefront.md §5), for what a
lost webhook left out:

    shop_connected ────────────────────┐
    catalog_run_due (the next night) ──┤
    a person asks ─────────────────────┴▶ a run ▶ catalog_page_due ▶ catalog_page_read
                                                     ▲                 (effect)
                                                     └── more pages ──────┤
      after the last: products the shop did not list are doubted ◀────────┘
      and the next night's run is due

    running ─┬─ its last page read ─────────────▶ finished
             ├─ the shop is lost ───────────────▶ stopped
             └─ the shop connected again ───────▶ replaced, as it may have read pages
                                                  before what changed meanwhile

A run writes no product. One that the shop lists otherwise than we read it, or does not
list, is doubted, and `mor.shops.syncing` reads it by its id. So a page that is old by
the time we have it does no harm, and a product made while a run was under way is never
taken off sale. Runs are numbered per connection, under its row lock."""

import random
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime, time, timedelta

import httpx2
from messaging_kit.outcome import (
    Applied,
    ConsumerOutcome,
    Done,
    NoCall,
    RetryLater,
    Stale,
    StepResult,
)
from postgresql_kit.rows import (
    all_values,
    fetch_all,
    fetch_one,
    has_row,
    one_row,
    one_value,
)

from mor.audit import Actor, ActorKind
from mor.catalog.shop_prices import record_tax_setting
from mor.catalog.synced import are_counted_so
from mor.config import Environment
from mor.db.connect import Connection
from mor.ids import (
    ActorId,
    CatalogRunId,
    MerchantId,
    ProductId,
    ShopConnectionId,
    ShopDomain,
    new_uuid7,
)
from mor.messaging.facts import CatalogPageDueV1, CatalogRunDueV1, ShopConnectedV1
from mor.messaging.store import append_fact
from mor.sealed import SecretKeys
from mor.shops import registry
from mor.shops.apps import read_app
from mor.shops.port import (
    AccessRefused,
    CatalogPage,
    PageResult,
    RateLimited,
    ShopProduct,
)
from mor.shops.records import CatalogRunState, ConnectionState, ShopApp, SyncMode
from mor.shops.store import lock_connection, lock_state, record_media_origin
from mor.shops.syncing import (
    digest_of,
    doubt_product,
    doubt_refused_access,
    name_product,
)
from mor.vendor_failures import OutcomeUnknown, Unavailable, UndecodableBody


COMPARER = Actor(ActorKind.SYSTEM, ActorId("catalog_page_read"))
STARTER = Actor(ActorKind.SYSTEM, ActorId("catalog_run_start"))
# One in the morning in Hanoi and Bangkok, two in Singapore and Manila.
NIGHT = time(18, 0, tzinfo=UTC)
# Platforms without webhooks (Magento, WooCommerce, …) poll hourly so stock stays fresh.
POLL_INTERVAL = timedelta(hours=1)


def next_night(now: datetime) -> datetime:
    night = datetime.combine(now.date(), NIGHT)
    return night if night > now else night + timedelta(days=1)


def next_run_at(sync_mode: SyncMode, now: datetime) -> datetime:
    match sync_mode:
        case SyncMode.WEBHOOKS:
            return next_night(now)
        case SyncMode.POLLING:
            return now + POLL_INTERVAL


# --- starting one --------------------------------------------------------------------


@dataclass(frozen=True)
class RunStarted:
    run_id: CatalogRunId


@dataclass(frozen=True)
class AlreadyRunning:
    """A person asked while one was under way: it goes on."""


@dataclass(frozen=True)
class NotConnected:
    """Nothing is read of a shop we hold no token for."""


async def _newest_number(conn: Connection, connection_id: ShopConnectionId) -> int:
    return await one_value(
        conn,
        """
        SELECT coalesce(max(number), 0) AS number FROM catalog_run
        WHERE connection_id = %(connection)s
        """,
        {"connection": connection_id},
        int,
    )


async def _start(
    conn: Connection,
    connection_id: ShopConnectionId,
    actor: Actor,
    now: datetime,
    rng: random.Random,
) -> RunStarted:
    """Under the connection's row lock, which numbers the runs. One that is
    under way is replaced."""
    await conn.execute(
        """
        UPDATE catalog_run SET state = %(replaced)s, ended_at = %(now)s
        WHERE connection_id = %(connection)s AND state = 'running'
        """,
        {
            "replaced": CatalogRunState.REPLACED,
            "now": now,
            "connection": connection_id,
        },
    )
    run_id = CatalogRunId(new_uuid7(now, rng))
    await conn.execute(
        """
        INSERT INTO catalog_run
          (id, connection_id, number, state, pages, listed, differing, missing,
           started_at, actor_kind, actor_id)
        VALUES (%(id)s, %(connection)s, %(number)s, %(state)s, 0, 0, 0, 0, %(now)s,
            %(actor_kind)s, %(actor_id)s)
        """,
        {
            "id": run_id,
            "connection": connection_id,
            "number": await _newest_number(conn, connection_id) + 1,
            "state": CatalogRunState.RUNNING,
            "now": now,
            "actor_kind": actor.kind.value,
            "actor_id": actor.id,
        },
    )
    await append_fact(
        conn, CatalogPageDueV1(catalog_run_id=run_id, page=1), actor, now, rng
    )
    return RunStarted(run_id)


async def start_wanted_run(
    conn: Connection,
    fact: ShopConnectedV1 | CatalogRunDueV1,
    now: datetime,
    rng: random.Random,
) -> ConsumerOutcome:
    """Consumer `catalog_run_start`."""
    connection_id = fact.shop_connection_id
    if await lock_state(conn, connection_id) != ConnectionState.CONNECTED:
        return Stale()  # connecting it again starts one
    match fact:
        case ShopConnectedV1():
            pass
        case CatalogRunDueV1(run_number=run_number):
            if await _newest_number(conn, connection_id) != run_number:
                return Stale()  # the newer one makes its own next night due
    await _start(conn, connection_id, STARTER, now, rng)
    return Applied()


async def ask_for_run(
    conn: Connection,
    connection_id: ShopConnectionId,
    actor: Actor,
    now: datetime,
    rng: random.Random,
) -> RunStarted | AlreadyRunning | NotConnected:
    """A person asks. The caller knows that there is such a connection."""
    if await lock_state(conn, connection_id) != ConnectionState.CONNECTED:
        return NotConnected()
    running = await has_row(
        conn,
        """
        SELECT 1 FROM catalog_run
        WHERE connection_id = %(connection)s AND state = 'running'
        """,
        {"connection": connection_id},
    )
    if running:
        return AlreadyRunning()
    return await _start(conn, connection_id, actor, now, rng)


@dataclass(frozen=True, kw_only=True)
class ComparedShop:
    """A merchant's shop and its newest run, whose fields are None before the first."""

    connection_id: ShopConnectionId
    shop_domain: ShopDomain
    state: ConnectionState
    run_state: CatalogRunState | None
    started_at: datetime | None
    ended_at: datetime | None
    listed: int | None
    differing: int | None
    missing: int | None


async def compared_shops(
    conn: Connection, merchant_id: MerchantId
) -> list[ComparedShop]:
    return await fetch_all(
        conn,
        """
        SELECT DISTINCT ON (c.shop_domain, c.id)
               c.id AS connection_id, c.shop_domain, c.state, r.state AS run_state,
               r.started_at, r.ended_at, r.listed, r.differing, r.missing
        FROM shop_connection c LEFT JOIN catalog_run r ON r.connection_id = c.id
        WHERE c.merchant_id = %(merchant)s
        ORDER BY c.shop_domain, c.id, r.number DESC
        """,
        {"merchant": merchant_id},
        ComparedShop,
    )


async def connection_known(conn: Connection, connection_id: ShopConnectionId) -> bool:
    return await has_row(
        conn,
        "SELECT 1 FROM shop_connection WHERE id = %(connection)s",
        {"connection": connection_id},
    )


# --- reading a page ------------------------------------------------------------------


@dataclass(frozen=True)
class PageWanted:
    """Which page of which run, and what opens the shop's token."""

    due: CatalogPageDueV1
    secret_keys: SecretKeys


@dataclass(frozen=True, kw_only=True)
class PageCall:
    app: ShopApp
    connection_id: ShopConnectionId
    shop_domain: ShopDomain
    access_number: int
    token: str = field(repr=False)
    page: str | None
    now: datetime
    rng: random.Random


@dataclass(frozen=True, kw_only=True)
class LockedRun:
    """Read under the run's row lock (`lock_run`)."""

    id: CatalogRunId
    connection_id: ShopConnectionId
    number: int
    state: CatalogRunState
    pages: int
    next_page: str | None


async def lock_run(conn: Connection, run_id: CatalogRunId) -> LockedRun:
    """After the connection's row lock, where a step takes both."""
    return await one_row(
        conn,
        """
        SELECT id, connection_id, number, state, pages, next_page FROM catalog_run
        WHERE id = %(run)s FOR UPDATE
        """,
        {"run": run_id},
        LockedRun,
    )


def _still_due(run: LockedRun, due: CatalogPageDueV1) -> bool:
    return run.state == CatalogRunState.RUNNING and run.pages + 1 == due.page


async def _end(
    conn: Connection, run: LockedRun, ended: CatalogRunState, now: datetime
) -> None:
    assert ended != CatalogRunState.RUNNING
    await conn.execute(
        """
        UPDATE catalog_run SET state = %(state)s, ended_at = %(now)s, next_page = NULL
        WHERE id = %(run)s
        """,
        {"state": ended, "now": now, "run": run.id},
    )


async def prepare_page(
    conn: Connection, wanted: PageWanted, now: datetime, rng: random.Random
) -> NoCall | PageCall:
    connection_id = ShopConnectionId(
        await one_value(
            conn,
            "SELECT connection_id FROM catalog_run WHERE id = %(run)s",
            {"run": wanted.due.catalog_run_id},
            uuid.UUID,
        )
    )
    connection = await lock_connection(conn, wanted.secret_keys, connection_id)
    run = await lock_run(conn, wanted.due.catalog_run_id)
    if not _still_due(run, wanted.due):
        return NoCall(Stale())
    if connection.access is None:
        await _end(conn, run, CatalogRunState.STOPPED, now)
        return NoCall(Applied())
    app = await read_app(conn, wanted.secret_keys, connection.app_id)
    return PageCall(
        app=app,
        connection_id=connection_id,
        shop_domain=connection.shop_domain,
        access_number=connection.access_number,
        token=connection.access.token,
        page=run.next_page,
        now=now,
        rng=rng,
    )


async def ask_page(
    http: httpx2.AsyncClient, environment: Environment, call: PageCall
) -> PageResult:
    return await registry.read_page(
        http,
        environment,
        call.app,
        call.shop_domain,
        call.token,
        call.page,
        call.now,
        call.rng,
    )


@dataclass(frozen=True)
class _SeenRow:
    read_digest: str | None


async def _differs(
    conn: Connection, run: LockedRun, product_id: ProductId, listed: ShopProduct | None
) -> bool:
    """Marks the product as seen by this run. `listed`: None where we cannot read what
    the page says of it; reading it alone then says why."""
    seen = await fetch_one(
        conn,
        """
        UPDATE shop_product SET seen_in = %(run)s WHERE id = %(product)s
        RETURNING read_digest
        """,
        {"run": run.id, "product": product_id},
        _SeenRow,
    )
    assert seen is not None, "named just before"
    if listed is None or seen.read_digest != digest_of(listed):
        return True
    return not await are_counted_so(conn, run.connection_id, listed.pools)


async def _doubt_missing(
    conn: Connection, run: LockedRun, now: datetime, rng: random.Random
) -> int:
    """What we hold and no page of the run listed."""
    missing = await all_values(
        conn,
        """
        SELECT id FROM shop_product
        WHERE connection_id = %(connection)s AND read_digest IS NOT NULL
          AND seen_in IS DISTINCT FROM %(run)s
        ORDER BY platform_product_id, id
        """,
        {"connection": run.connection_id, "run": run.id},
        uuid.UUID,
    )
    for product in missing:
        await doubt_product(conn, ProductId(product), COMPARER, now, rng)
    return len(missing)


async def complete_page(
    conn: Connection,
    wanted: PageWanted,
    call: PageCall,
    result: PageResult,
    now: datetime,
    rng: random.Random,
) -> StepResult:
    due = wanted.due
    match result:
        case Unavailable(detail=detail) | OutcomeUnknown(detail=detail):
            return RetryLater(detail)
        case UndecodableBody(detail=detail):
            return RetryLater(f"undecodable: {detail}")
        case RateLimited(retry_after=retry_after):
            await append_fact(
                conn, due, COMPARER, now, rng, deliver_at=now + retry_after
            )
            return Done(Applied())
        case AccessRefused():
            await doubt_refused_access(
                conn,
                wanted.secret_keys,
                call.connection_id,
                call.access_number,
                COMPARER,
                now,
                rng,
            )
            return RetryLater("the shop refused our token")
        case CatalogPage():
            pass
    # So that the shop is not deleted while its products are named here.
    state = await lock_state(conn, call.connection_id)
    run = await lock_run(conn, due.catalog_run_id)
    if not _still_due(run, due):
        return Done(Stale())  # replaced while we asked
    if state != ConnectionState.CONNECTED:
        await _end(conn, run, CatalogRunState.STOPPED, now)
        return Done(Applied())
    await record_tax_setting(conn, call.connection_id, result.prices_include_tax)
    await record_media_origin(conn, call.connection_id, result.media_origin)
    differing = 0
    # In the order of their ids, as another run's page locks them too.
    for listed in sorted(result.products, key=lambda each: each.platform_product_id):
        product_id = await name_product(
            conn, run.connection_id, listed.platform_product_id, now, rng
        )
        if await _differs(conn, run, product_id, listed.product):
            differing += 1
            await doubt_product(conn, product_id, COMPARER, now, rng)
    missing = 0
    if result.next_page is None:
        missing = await _doubt_missing(conn, run, now, rng)
    await conn.execute(
        """
        UPDATE catalog_run
        SET pages = %(page)s, next_page = %(next_page)s,
            listed = listed + %(listed)s, differing = differing + %(differing)s,
            missing = %(missing)s
        WHERE id = %(run)s
        """,
        {
            "page": due.page,
            "next_page": result.next_page,
            "listed": len(result.products),
            "differing": differing,
            "missing": missing,
            "run": run.id,
        },
    )
    if result.next_page is not None:
        following = CatalogPageDueV1(catalog_run_id=run.id, page=due.page + 1)
        await append_fact(conn, following, COMPARER, now, rng)
        return Done(Applied())
    await _end(conn, run, CatalogRunState.FINISHED, now)
    await append_fact(
        conn,
        CatalogRunDueV1(shop_connection_id=run.connection_id, run_number=run.number),
        COMPARER,
        now,
        rng,
        deliver_at=next_run_at(call.app.sync_mode, now),
    )
    return Done(Applied())

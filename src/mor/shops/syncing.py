"""A shop's products, read one at a time (docs/design-storefront.md §5):

    a webhook names a product ─────────────┐
    a comparison finds it otherwise ───────┤
    a webhook names an item's stock ────┬──┴▶ product_doubted ▶ shop_product_read
        (kept while no variant we know  │        (effect): the product as it is now
        has it: shop_stock_unmatched)   │        ├─ given ─▶ written over ours
    product_variants_added ─────────────┘        ├─ gone ──▶ taken off sale
        ▶ shop_stock_match                       ├─ refused ▶ the token is doubted,
                                                 │            and it is read again
                                                 └─ asked too often ▶ again when the
                                                              platform says

Nothing a webhook says is believed: they come late, twice and in any order. The worker
holds the product's advisory lock from the read to the write, so an older answer never
overwrites a newer one, and a change during the read brings its own webhook, which reads
after it. Several products may draw on one stock pool, each read by itself: the news of
its stock reads them all, so the last of those reads is of after the change. Reading
changes nothing at the shop, so it has no duplicate guard.

A shop that is not connected is not read: connecting it starts a comparison."""

import hashlib
import random
import uuid
from dataclasses import dataclass, field
from datetime import datetime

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
    fetch_one,
    has_row,
    maybe_value,
    one_value,
)

from mor.audit import Actor, ActorKind
from mor.catalog.synced import are_counted_so, remove_product, write_product
from mor.config import Environment
from mor.db.connect import Connection
from mor.ids import (
    ActorId,
    ProductId,
    ShopConnectionId,
    ShopDomain,
    ShopItemId,
    ShopProductId,
    new_uuid7,
)
from mor.messaging.facts import (
    ProductDoubtedV1,
    ProductVariantsAddedV1,
    ShopAccessDoubtedV1,
    ShopStockUnmatchedV2,
)
from mor.messaging.store import append_fact
from mor.sealed import SecretKeys
from mor.shops import registry
from mor.shops.apps import read_app
from mor.shops.port import (
    AccessRefused,
    ProductGone,
    ProductResult,
    RateLimited,
    ShopProduct,
)
from mor.shops.records import ConnectionState, LockedConnection, ShopApp
from mor.shops.store import lock_connection, share_connection
from mor.vendor_failures import (
    CallFailure,
    OutcomeUnknown,
    Unavailable,
    UndecodableBody,
)


READER = Actor(ActorKind.SYSTEM, ActorId("shop_product_read"))
STOCK_MATCHER = Actor(ActorKind.SYSTEM, ActorId("shop_stock_match"))
# How a product is read into our tables: a change to it is a new version, so that the
# next comparison finds every product otherwise and reads it anew.
READING_VERSION = 3


def digest_of(product: ShopProduct) -> str:
    """The same for the same product, whichever call brought it."""
    return hashlib.sha256(f"{READING_VERSION}:{product!r}".encode()).hexdigest()


async def name_product(
    conn: Connection,
    connection_id: ShopConnectionId,
    platform_product_id: ShopProductId,
    now: datetime,
    rng: random.Random,
) -> ProductId:
    """Our id for a product of the shop, given when it is first named."""
    given = await maybe_value(
        conn,
        """
        INSERT INTO shop_product (id, connection_id, platform_product_id, named_at)
        VALUES (%(id)s, %(connection)s, %(platform_id)s, %(now)s)
        ON CONFLICT (connection_id, platform_product_id) DO NOTHING
        RETURNING id
        """,
        {
            "id": new_uuid7(now, rng),
            "connection": connection_id,
            "platform_id": platform_product_id,
            "now": now,
        },
        uuid.UUID,
    )
    if given is None:
        given = await one_value(
            conn,
            """
            SELECT id FROM shop_product
            WHERE connection_id = %(connection)s
              AND platform_product_id = %(platform_id)s
            """,
            {"connection": connection_id, "platform_id": platform_product_id},
            uuid.UUID,
        )
    return ProductId(given)


async def doubt_product(
    conn: Connection,
    product_id: ProductId,
    actor: Actor,
    now: datetime,
    rng: random.Random,
) -> None:
    await append_fact(conn, ProductDoubtedV1(product_id=product_id), actor, now, rng)


# --- a shop we may ask ---------------------------------------------------------------


@dataclass(frozen=True, kw_only=True)
class HeldShop:
    """One we hold a token for, and what every call to it takes."""

    app: ShopApp
    connection_id: ShopConnectionId
    shop_domain: ShopDomain
    access_number: int
    token: str = field(repr=False)
    now: datetime
    rng: random.Random


async def held_shop(
    conn: Connection,
    secret_keys: SecretKeys,
    connection: LockedConnection,
    now: datetime,
    rng: random.Random,
) -> HeldShop | None:
    """None: we hold no token, as the shop is not connected."""
    if connection.access is None:
        return None
    return HeldShop(
        app=await read_app(conn, secret_keys, connection.app_id),
        connection_id=connection.id,
        shop_domain=connection.shop_domain,
        access_number=connection.access_number,
        token=connection.access.token,
        now=now,
        rng=rng,
    )


async def no_answer(
    conn: Connection,
    secret_keys: SecretKeys,
    shop: HeldShop,
    failed: CallFailure | AccessRefused,
    actor: Actor,
    now: datetime,
    rng: random.Random,
) -> RetryLater:
    """A read that brought nothing is asked again. Of a refused token, only the one in
    force is doubted: a newer one may be good."""
    match failed:
        case Unavailable(detail=detail) | OutcomeUnknown(detail=detail):
            return RetryLater(detail)
        case UndecodableBody(detail=detail):
            return RetryLater(f"undecodable: {detail}")
        case AccessRefused():
            pass
    connection = await lock_connection(conn, secret_keys, shop.connection_id)
    if (
        connection.state == ConnectionState.CONNECTED
        and connection.access_number == shop.access_number
    ):
        doubted = ShopAccessDoubtedV1(shop_connection_id=shop.connection_id)
        await append_fact(conn, doubted, actor, now, rng)
    return RetryLater("the shop refused our token")


# --- reading one ---------------------------------------------------------------------


@dataclass(frozen=True)
class Reading:
    """Which product is read, and what opens the shop's token."""

    product_id: ProductId
    secret_keys: SecretKeys


@dataclass(frozen=True)
class ReadCall:
    shop: HeldShop
    platform_product_id: ShopProductId
    copy_number: int  # the shop's as the read began


@dataclass(frozen=True)
class _NamedRow:
    connection_id: ShopConnectionId
    platform_product_id: ShopProductId


async def prepare_read(
    conn: Connection, reading: Reading, now: datetime, rng: random.Random
) -> NoCall | ReadCall:
    named = await fetch_one(
        conn,
        """
        SELECT connection_id, platform_product_id FROM shop_product
        WHERE id = %(product)s
        """,
        {"product": reading.product_id},
        _NamedRow,
    )
    if named is None:
        return NoCall(Stale())  # deleted with its shop
    connection = await lock_connection(conn, reading.secret_keys, named.connection_id)
    shop = await held_shop(conn, reading.secret_keys, connection, now, rng)
    if shop is None:
        return NoCall(Stale())  # connecting again compares the whole catalog
    return ReadCall(shop, named.platform_product_id, connection.copy_number)


async def ask_product(
    http: httpx2.AsyncClient, environment: Environment, call: ReadCall
) -> ProductResult:
    shop = call.shop
    return await registry.read_product(
        http,
        environment,
        shop.app,
        shop.shop_domain,
        shop.token,
        call.platform_product_id,
        shop.now,
        shop.rng,
    )


@dataclass(frozen=True)
class _DigestRow:
    read_digest: str | None  # None: never read, or gone from the shop


async def complete_read(
    conn: Connection,
    reading: Reading,
    call: ReadCall,
    result: ProductResult,
    now: datetime,
    rng: random.Random,
) -> StepResult:
    """Takes the connection's lock, then the merchant's, then the product's."""
    product_id = reading.product_id
    match result:
        case Unavailable() | OutcomeUnknown() | UndecodableBody() | AccessRefused():
            return await no_answer(
                conn, reading.secret_keys, call.shop, result, READER, now, rng
            )
        case RateLimited(retry_after=retry_after):
            await append_fact(
                conn,
                ProductDoubtedV1(product_id=product_id),
                READER,
                now,
                rng,
                deliver_at=now + retry_after,
            )
            return Done(Applied())
        case ProductGone() | ShopProduct():
            pass
    # Shared, so that the shop is not deleted while its product is written here.
    connection_id = call.shop.connection_id
    merchant_id = (await share_connection(conn, connection_id)).merchant_id
    held = await fetch_one(
        conn,
        "SELECT read_digest FROM shop_product WHERE id = %(product)s",
        {"product": product_id},
        _DigestRow,
    )
    if held is None:
        return Done(Stale())  # its shop was deleted while we asked
    match result:
        case ProductGone():
            removed = await remove_product(
                conn, merchant_id, product_id, READER, now, rng
            )
            await _record_read(conn, product_id, None)
            return Done(Applied() if removed else Stale())
        case ShopProduct():
            pass
    digest = digest_of(result)
    if held.read_digest == digest and await are_counted_so(
        conn, connection_id, result.pools
    ):
        return Done(Stale())  # only we write it, and we hold the product's lock
    written = await write_product(
        conn,
        merchant_id,
        connection_id,
        product_id,
        result,
        call.copy_number,
        READER,
        now,
        rng,
    )
    await _record_read(conn, product_id, digest)
    if written.added_variants:
        await append_fact(
            conn, ProductVariantsAddedV1(product_id=product_id), READER, now, rng
        )
    if written.counted_otherwise:
        await doubt_product(conn, product_id, READER, now, rng)
    return Done(Applied())


async def _record_read(
    conn: Connection, product_id: ProductId, digest: str | None
) -> None:
    await conn.execute(
        "UPDATE shop_product SET read_digest = %(digest)s WHERE id = %(product)s",
        {"digest": digest, "product": product_id},
    )


# --- the stock of an item ------------------------------------------------------------


async def products_with_item(
    conn: Connection,
    connection_id: ShopConnectionId,
    platform_item_id: ShopItemId,
) -> list[ProductId]:
    """Those with a variant that draws on it: several where a shop lists one good
    several times (Magento)."""
    found = await all_values(
        conn,
        """
        SELECT DISTINCT v.product_id
        FROM stock_pool s JOIN variant v ON v.stock_pool_id = s.id
        WHERE s.connection_id = %(connection)s AND s.platform_item_id = %(item)s
        ORDER BY v.product_id
        """,
        {"connection": connection_id, "item": platform_item_id},
        uuid.UUID,
    )
    return [ProductId(each) for each in found]


async def _has_kept_news(conn: Connection, product_id: ProductId) -> bool:
    return await has_row(
        conn,
        """
        SELECT 1 FROM shop_stock_unmatched u
        JOIN stock_pool s ON s.connection_id = u.connection_id
          AND s.platform_item_id = u.platform_item_id
        JOIN variant v ON v.stock_pool_id = s.id
        WHERE v.product_id = %(product)s
        """,
        {"product": product_id},
    )


async def match_stock(
    conn: Connection,
    fact: ShopStockUnmatchedV2 | ProductVariantsAddedV1,
    now: datetime,
    rng: random.Random,
) -> ConsumerOutcome:
    """Consumer `shop_stock_match`. News of the stock of an item we did not know, and
    its variant, are each committed with the fact that runs this, so whichever commits
    second sees both. Locks nothing: a doubt too many costs one more read."""
    match fact:
        case ShopStockUnmatchedV2(
            shop_connection_id=connection_id, platform_item_id=platform_item_id
        ):
            product_ids = await products_with_item(
                conn, connection_id, platform_item_id
            )
            if not product_ids:
                return Stale()  # its product, once read, runs the match
        case ProductVariantsAddedV1(product_id=product_id):
            if not await _has_kept_news(conn, product_id):
                return Stale()
            product_ids = [product_id]
    for doubted in product_ids:
        await doubt_product(conn, doubted, STOCK_MATCHER, now, rng)
    return Applied()

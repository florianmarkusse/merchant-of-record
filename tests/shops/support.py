"""A merchant's shop at the fake platform, with our app there, for the tests of
connecting (docs/design-storefront.md §9). Every shop and person is made up."""

import asyncio
import random
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import httpx2
from messaging_kit.outcome import Failed, RunResult
from postgresql_kit.connection import Connect, transaction
from postgresql_kit.rows import fetch_all, one_row

from mor.audit import Actor, ActorKind
from mor.db.connect import connect
from mor.db.locks import advisory_lock
from mor.dev_vendors.shop import Flavour
from mor.ids import (
    ActorId,
    CountryCode,
    MerchantId,
    ShopAppId,
    ShopClientId,
    ShopConnectionId,
    ShopDomain,
    new_uuid7,
)
from mor.merchants.records import DEFAULT_DAILY_VENDOR_ASKS
from mor.merchants.store import create_merchant
from mor.messaging.worker import drain_once
from mor.provider_accounts import ProviderAccountKind
from mor.shops import registry
from mor.shops.apps import create_app, lock_app
from mor.shops.comparing import RunStarted, ask_for_run
from mor.shops.port import AccessGranted, AccessRefused, ShopBrand, ShopProfile
from mor.shops.records import (
    ConnectionState,
    LockedConnection,
    OrderCopies,
    ShopApp,
    ShopPlatform,
    SigningKey,
    SyncMode,
    TokenMode,
)
from mor.shops.redactions import redacted_since, redactions_asked
from mor.shops.signing_keys import public_pem
from mor.shops.store import (
    Linked,
    ShopHasMerchant,
    connect_shop,
    connection_lock,
    connection_of_shop,
    link_shop,
    linked_merchant,
    lock_connection,
    opening_lock,
    record_media_origin,
    store_access,
)
from tests.helpers import ENV, KEYS, VENDOR_TIMEOUT, Wired, wire
from tests.shops.signing_key import made_up_key


NOW = datetime(2027, 1, 5, 9, 0, tzinfo=UTC)
EMBEDDED_FLAVOURS: tuple[Flavour, ...] = ("signed", "rotating", "strict")
SHOP = ShopDomain("linen.example")
SHOP_NAME = "Linen & Co"
PERSON = "person-1"
STAFF = Actor(ActorKind.STAFF, ActorId("test"))
SIGNING_KEY = made_up_key()


@dataclass(frozen=True, kw_only=True)
class Shops:
    url: str
    wired: Wired
    app: ShopApp
    clock: list[datetime]
    rng: random.Random


def _signing_key(flavour: Flavour) -> SigningKey | None:
    match flavour:
        case "signed":
            return SIGNING_KEY
        case "rotating" | "strict" | "static":
            return None


def _token_mode(flavour: Flavour) -> TokenMode:
    match flavour:
        case "signed":
            return TokenMode.SIGNED_KEY
        case "rotating" | "strict":
            return TokenMode.REFRESH_TOKEN
        case "static":
            return TokenMode.STATIC_CREDENTIAL


def _sync_mode(flavour: Flavour) -> SyncMode:
    match flavour:
        case "signed" | "rotating" | "strict":
            return SyncMode.WEBHOOKS
        case "static":
            return SyncMode.POLLING


async def make_app(
    url: str,
    flavour: Flavour,
    now: datetime,
    rng: random.Random,
    copies: OrderCopies | None = None,
) -> ShopApp:
    key = _signing_key(flavour)
    mode = _token_mode(flavour)
    is_static = mode == TokenMode.STATIC_CREDENTIAL
    app = ShopApp(
        id=ShopAppId(new_uuid7(now, rng)),
        platform=ShopPlatform.FAKE,
        kind=ProviderAccountKind.FAKE,
        name=f"test-{flavour}",
        base_url=f"http://mor/_fake/shop/{flavour}/acct",
        timeout=VENDOR_TIMEOUT,
        token_mode=mode,
        sync_mode=_sync_mode(flavour),
        client_id=None if is_static else ShopClientId("client-1"),
        client_secret=(
            None if is_static else "client-secret-of-a-fake-at-least-32-bytes"
        ),
        signing_key=key,
        copies=copies,
    )
    async with await connect(url) as conn, transaction(conn):
        await create_app(conn, KEYS, app, now, rng)
    return app


async def with_shops(
    url: str,
    flavour: Flavour,
    body: Callable[[Shops], Awaitable[None]],
    rng: random.Random,
    copies: OrderCopies | None = None,
) -> None:
    """Our app is registered at the platform; no shop has it yet."""
    clock = [NOW]
    wired = wire(url, lambda: clock[0], lambda: rng)
    async with wired.http, wired.control:
        await body(await register_app(url, flavour, wired, clock, rng, copies))


def run_shops(
    database_url: str,
    body: Callable[[Shops], Awaitable[None]],
    rng: random.Random,
    copies: OrderCopies | None = None,
) -> None:
    asyncio.run(with_shops(database_url, "signed", body, rng, copies))


async def register_app(
    url: str,
    flavour: Flavour,
    wired: Wired,
    clock: list[datetime],
    rng: random.Random,
    copies: OrderCopies | None = None,
) -> Shops:
    """Our app, known to us and to the platform. `copies`: what its shops do with an
    order of ours."""
    app = await make_app(url, flavour, clock[0], rng, copies)
    shops = Shops(url=url, wired=wired, app=app, clock=clock, rng=rng)
    await at_the_platform(
        shops,
        f"{app.base_url}/setup",
        {
            "client": "" if app.client_id is None else str(app.client_id),
            "client_secret": app.client_secret or "",
            "public_key": (
                None if app.signing_key is None else public_pem(app.signing_key)
            ),
            "webhook_url": f"http://mor/webhooks/shop/{app.id}",
            "app_url": f"http://mor/shops/{app.id}",
        },
    )
    return shops


async def at_the_platform(shops: Shops, url: str, body: object) -> httpx2.Response:
    """What the merchant or its shop does there."""
    answer = await shops.wired.control.post(url, json=body)
    assert answer.status_code in (200, 204), answer.text
    return answer


async def install(
    shops: Shops, shop: ShopDomain = SHOP, *, media_origin: str | None = None
) -> str | None:
    body: dict[str, object] = {"name": SHOP_NAME, "country": "VN"}
    if media_origin is not None:
        body["media_origin"] = media_origin
    answer = await at_the_platform(
        shops,
        f"{shops.app.base_url}/{shop}/install",
        body,
    )
    if answer.status_code == 200:
        return str(answer.json()["access_token"])
    return None


async def connect_static(
    shops: Shops,
    shop: ShopDomain,
    token: str,
    *,
    open_connection: Connect | None = None,
) -> int:
    """Connect or reconnect a `static_credential` shop, mirroring
    `connect_static_shop`."""
    granted = AccessGranted(token=token, lasts=None, refresh_token=None)
    app = shops.app
    now = shops.clock[0]
    rng = shops.rng
    opened = (
        await connect(shops.url)
        if open_connection is None
        else await connect(shops.url, open_connection=open_connection)
    )
    async with opened as conn:
        async with advisory_lock(conn, opening_lock(app.id, shop)):
            standing = await connection_of_shop(conn, app.id, shop)
            if standing is None:
                redactions = await redactions_asked(conn, app.id, shop)
                profile = await registry.read_shop(
                    shops.wired.http, ENV, app, shop, token, now, rng
                )
                if isinstance(profile, AccessRefused):
                    return 409
                if not isinstance(profile, ShopProfile):
                    return 503
                merchant_id = await linked_merchant(conn, app.id, shop)
                async with transaction(conn):
                    await lock_app(conn, app.id)
                    if await redacted_since(conn, app.id, shop, redactions):
                        return 503
                    if merchant_id is None:
                        seller = await create_merchant(
                            conn,
                            profile.name,
                            profile.name,
                            profile.country,
                            DEFAULT_DAILY_VENDOR_ASKS,
                            STAFF,
                            now,
                            rng,
                        )
                        merchant_id = seller.id
                    await connect_shop(
                        conn,
                        KEYS,
                        app.id,
                        merchant_id,
                        shop,
                        granted,
                        profile.prices_include_tax,
                        STAFF,
                        now,
                        rng,
                        media_origin=profile.media_origin,
                    )
                return 200
            async with advisory_lock(conn, connection_lock(standing.id)):
                redactions = await redactions_asked(conn, app.id, shop)
                profile = await registry.read_shop(
                    shops.wired.http, ENV, app, shop, token, now, rng
                )
                if isinstance(profile, AccessRefused):
                    return 409
                if not isinstance(profile, ShopProfile):
                    return 503
                async with transaction(conn):
                    connection = await lock_connection(conn, KEYS, standing.id)
                    if (
                        connection.state == ConnectionState.UNINSTALLED
                        and await redacted_since(conn, app.id, shop, redactions)
                    ):
                        return 503
                    await store_access(
                        conn, KEYS, connection, granted, redactions, STAFF, now, rng
                    )
                    await record_media_origin(conn, standing.id, profile.media_origin)
                return 200


async def uninstall(shops: Shops, push: str = "once", shop: ShopDomain = SHOP) -> None:
    url = f"{shops.app.base_url}/{shop}/uninstall"
    await at_the_platform(shops, url, {"push": push})


async def set_taxes(shops: Shops, *, included: bool, shop: ShopDomain = SHOP) -> None:
    """Whether the shop's prices include tax, which no webhook tells."""
    url = f"{shops.app.base_url}/{shop}/taxes"
    await at_the_platform(shops, url, {"included": included})


async def set_brand(shops: Shops, brand: ShopBrand, shop: ShopDomain = SHOP) -> None:
    """How the shop looks, which no webhook tells."""
    url = f"{shops.app.base_url}/{shop}/brand"
    await at_the_platform(
        shops, url, {"logo_url": brand.logo_url, "color": brand.brand_color}
    )


async def compare_now(shops: Shops) -> None:
    """A person asks for the only shop's comparison, and the worker makes it."""
    connection = await the_connection(shops)
    async with await connect(shops.url) as conn, transaction(conn):
        asked = await ask_for_run(conn, connection.id, STAFF, shops.clock[0], shops.rng)
        assert isinstance(asked, RunStarted), asked
    await work(shops)


async def release_webhooks(shops: Shops) -> int:
    url = f"{shops.app.base_url}/webhooks/release"
    return (await at_the_platform(shops, url, {})).json()["delivered"]


async def fault(shops: Shops, operation: str, kind: str) -> None:
    await at_the_platform(
        shops,
        "http://mor/_fake/shop/faults",
        {"operation": operation, "fault": kind},
    )


async def session_token(shops: Shops, shop: ShopDomain = SHOP) -> str:
    """The merchant clicks on our app in its shop."""
    url = f"{shops.app.base_url}/{shop}/open"
    answer = await at_the_platform(shops, url, {"person": PERSON})
    return answer.json()["session_token"]


async def open_with(shops: Shops, token: str) -> httpx2.Response:
    return await shops.wired.control.post(
        f"http://mor/shops/{shops.app.id}/open",
        headers={"authorization": f"Bearer {token}"},
    )


async def open_app(shops: Shops, shop: ShopDomain = SHOP) -> httpx2.Response:
    return await open_with(shops, await session_token(shops, shop))


async def work(shops: Shops) -> list[RunResult]:
    """The worker, until nothing is due at this moment."""
    ran: list[RunResult] = []
    async with await connect(shops.url) as worker:
        while results := await drain_once(
            worker, shops.wired.http, ENV, KEYS, shops.clock[0], shops.rng
        ):
            for result in results:
                assert not isinstance(result, Failed), result
            ran.extend(results)
    return ran


async def work_after(shops: Shops, wait: timedelta) -> list[RunResult]:
    shops.clock[0] += wait
    return await work(shops)


@dataclass(frozen=True)
class _Id:
    id: ShopConnectionId


async def the_connection(shops: Shops) -> LockedConnection:
    """The only one there is, with its tokens opened."""
    async with await connect(shops.url) as conn, transaction(conn):
        found = await one_row(
            conn, "SELECT id FROM shop_connection ORDER BY id", {}, _Id
        )
        return await lock_connection(conn, KEYS, found.id)


async def token_works(shops: Shops, connection: LockedConnection) -> bool:
    """Whether the shop takes the token we hold."""
    assert connection.access is not None
    answer = await shops.wired.control.get(
        f"{shops.app.base_url}/{connection.shop_domain}/shop",
        headers={"Shop-Access-Token": connection.access.token},
    )
    return answer.status_code == 200


@dataclass(frozen=True)
class _Change:
    number: int
    state: ConnectionState


async def states(shops: Shops) -> list[ConnectionState]:
    """Every state the connection was in, in order."""
    async with await connect(shops.url) as conn:
        changes = await fetch_all(
            conn,
            "SELECT number, state FROM shop_connection_change ORDER BY number"
            ", connection_id",
            {},
            _Change,
        )
    found: list[ConnectionState] = []
    for change in changes:
        found.append(change.state)
    return found


@dataclass(frozen=True, kw_only=True)
class Seller:
    id: MerchantId
    legal_name: str
    display_name: str
    country: str
    kyb_state: str
    actor_kind: str
    actor_id: ActorId


async def sellers(shops: Shops) -> list[Seller]:
    async with await connect(shops.url) as conn:
        return await fetch_all(
            conn,
            """
            SELECT id, legal_name, display_name, country, kyb_state::text AS kyb_state,
                   actor_kind::text AS actor_kind, actor_id
            FROM merchant ORDER BY id
            """,
            {},
            Seller,
        )


async def new_merchant(shops: Shops) -> MerchantId:
    async with await connect(shops.url) as conn, transaction(conn):
        seller = await create_merchant(
            conn,
            "Linen Trading Co., Ltd.",
            "Linen",
            CountryCode("VN"),
            100,
            STAFF,
            shops.clock[0],
            shops.rng,
        )
    return seller.id


async def link(
    shops: Shops, merchant_id: MerchantId, shop: ShopDomain = SHOP
) -> Linked | ShopHasMerchant:
    """As `python -m mor.merchants shop-link` does."""
    async with (
        await connect(shops.url) as conn,
        advisory_lock(conn, opening_lock(shops.app.id, shop)),
        transaction(conn),
    ):
        return await link_shop(
            conn, shops.app.id, shop, merchant_id, STAFF, shops.clock[0]
        )


async def ask_redaction(
    shops: Shops, push: str = "once", shop: ShopDomain = SHOP
) -> None:
    """As the platform does, two days after the shop removed our app."""
    url = f"{shops.app.base_url}/{shop}/redact"
    await at_the_platform(shops, url, {"push": push})


async def tell_of_a_customer(shops: Shops, about: str, push: str = "once") -> None:
    await at_the_platform(
        shops,
        f"{shops.app.base_url}/{SHOP}/customers",
        {
            "about": about,
            "email": "made.up@customer.example",
            "phone": "+6500000000",
            "push": push,
        },
    )

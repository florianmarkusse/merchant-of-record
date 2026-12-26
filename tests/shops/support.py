"""A merchant's shop at the fake platform, with our app there, for the tests of
connecting (docs/design-storefront.md §9). Every shop and person is made up."""

import random
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import httpx2
from messaging_kit.outcome import Failed, RunResult
from postgresql_kit.connection import transaction
from postgresql_kit.rows import fetch_all, one_row

from mor.db.connect import connect
from mor.dev_vendors.shop import Flavour
from mor.ids import ActorId, MerchantId, ShopClientId, ShopConnectionId, ShopDomain
from mor.messaging.worker import drain_once
from mor.provider_accounts import ProviderAccountKind
from mor.seed import new_signing_key, public_pem
from mor.shops.apps import NewApp, create_app, read_app
from mor.shops.records import (
    ConnectionState,
    LockedConnection,
    ShopApp,
    ShopPlatform,
    SigningKey,
    TokenMode,
)
from mor.shops.store import lock_connection
from tests.helpers import ENV, KEYS, VENDOR_TIMEOUT, Wired, wire


NOW = datetime(2027, 1, 5, 9, 0, tzinfo=UTC)
SHOP = ShopDomain("linen.example")
SHOP_NAME = "Linen & Co"
PERSON = "person-1"
# Made once: a key takes a while, and which one it is changes no outcome.
SIGNING_KEY = new_signing_key()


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
        case "rotating" | "strict":
            return None


async def make_app(url: str, flavour: Flavour, rng: random.Random) -> ShopApp:
    key = _signing_key(flavour)
    async with await connect(url) as conn, transaction(conn):
        app_id = await create_app(
            conn,
            KEYS,
            NewApp(
                platform=ShopPlatform.FAKE,
                kind=ProviderAccountKind.FAKE,
                name=f"test-{flavour}",
                base_url=f"http://mor/_fake/shop/{flavour}/acct",
                timeout=VENDOR_TIMEOUT,
                token_mode=(
                    TokenMode.REFRESH_TOKEN if key is None else TokenMode.SIGNED_KEY
                ),
                client_id=ShopClientId("client-1"),
                client_secret="client-secret-of-a-fake-at-least-32-bytes",
                signing_key=key,
            ),
            NOW,
            rng,
        )
        app = await read_app(conn, KEYS, app_id)
    assert app is not None
    return app


async def with_shops(
    url: str, flavour: Flavour, body: Callable[[Shops], Awaitable[None]]
) -> None:
    """Our app is registered at the platform; no shop has it yet."""
    rng = random.Random(1)
    clock = [NOW]
    wired = wire(url, lambda: clock[0], lambda: rng)
    async with wired.http, wired.control:
        app = await make_app(url, flavour, rng)
        shops = Shops(url=url, wired=wired, app=app, clock=clock, rng=rng)
        await at_the_platform(
            shops,
            f"{app.base_url}/setup",
            {
                "client": app.client_id,
                "client_secret": app.client_secret,
                "public_key": (
                    None if app.signing_key is None else public_pem(app.signing_key)
                ),
                "webhook_url": f"http://mor/webhooks/shop/{app.id}",
            },
        )
        await body(shops)


async def at_the_platform(shops: Shops, url: str, body: object) -> httpx2.Response:
    """What the merchant or its shop does there."""
    answer = await shops.wired.control.post(url, json=body)
    assert answer.status_code in (200, 204), answer.text
    return answer


async def install(shops: Shops) -> None:
    await at_the_platform(
        shops,
        f"{shops.app.base_url}/{SHOP}/install",
        {"name": SHOP_NAME, "country": "VN"},
    )


async def uninstall(shops: Shops, push: str = "once") -> None:
    url = f"{shops.app.base_url}/{SHOP}/uninstall"
    await at_the_platform(shops, url, {"push": push})


async def release_webhooks(shops: Shops) -> int:
    url = f"{shops.app.base_url}/webhooks/release"
    return (await at_the_platform(shops, url, {})).json()["delivered"]


async def fault(shops: Shops, operation: str, kind: str) -> None:
    await at_the_platform(
        shops,
        "http://mor/_fake/shop/faults",
        {"operation": operation, "fault": kind},
    )


async def session_token(shops: Shops) -> str:
    """The merchant clicks on our app in its shop."""
    url = f"{shops.app.base_url}/{SHOP}/open"
    answer = await at_the_platform(shops, url, {"person": PERSON})
    return answer.json()["session_token"]


async def open_with(shops: Shops, token: str) -> httpx2.Response:
    return await shops.wired.control.post(
        f"http://mor/shops/{shops.app.id}/open",
        headers={"authorization": f"Bearer {token}"},
    )


async def open_app(shops: Shops) -> httpx2.Response:
    return await open_with(shops, await session_token(shops))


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
        found = await one_row(conn, "SELECT id FROM shop_connection", {}, _Id)
        return await lock_connection(conn, KEYS, found.id)


async def token_works(shops: Shops, connection: LockedConnection) -> bool:
    """Whether the shop takes the token we hold."""
    assert connection.access is not None
    answer = await shops.wired.control.get(
        f"{shops.app.base_url}/{SHOP}/shop",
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

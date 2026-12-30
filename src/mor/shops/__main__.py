"""Our app at a real shop platform, from the command line
(docs/design-storefront.md §9, §12). The fakes' apps come from the seed.

    uv run python -m mor.shops add-shopify "app name" <client id> [--mode ...]
    uv run python -m mor.shops add-bigcommerce "app name"
    uv run python -m mor.shops connect-bigcommerce "app name" <merchant id> <store hash>
    uv run python -m mor.shops add-magento "app name"
    uv run python -m mor.shops connect-magento "app name" <merchant id> <shop domain>
    uv run python -m mor.shops add-woocommerce "app name"
    uv run python -m mor.shops connect-woocommerce "app name" <merchant id> <domain>
    uv run python -m mor.shops copies "app name" <shop domain> \
        ours_alone|once_confirmed|once_taken
    uv run python -m mor.shops copy <order id>
    uv run python -m mor.shops copy <order id> look|make
    uv run python -m mor.shops show "app name"

`add-shopify` reads the app's client secret from `SHOPIFY_CLIENT_SECRET`, and makes our
signing key when `signed_key` is chosen; both are sealed in the database. Custom apps
for a merchant's store use `refresh_token` (token exchange with expiring offline tokens,
the default); `signed_key` is for stores in our own organization or a public app.
`add-magento` registers the Magento platform app (`static_credential`, `polling`), and
`connect-magento` reads `MAGENTO_CONSUMER_KEY`, `MAGENTO_CONSUMER_SECRET`,
`MAGENTO_ACCESS_TOKEN` and `MAGENTO_ACCESS_TOKEN_SECRET`, verifies them against the
store, and connects (or reconnects) the shop. `add-woocommerce` and
`connect-woocommerce` do the same with a Read key that a shop manager made, in
`WOOCOMMERCE_CONSUMER_KEY` and `WOOCOMMERCE_CONSUMER_SECRET`. Each command prints what
the platform has to be told: our addresses there, the addresses we call from
(`EGRESS_IPS`), and the public key if any. In `test` the app is a sandbox one, in `prod`
a live one; `dev` has fakes only.

`copies` chooses for a merchant what its page does (docs/design-in-shop.md §4): whether
each new order of ours is in that shop too, and whether its label is booked once the
merchant confirmed it or once the shop took its goods. The key that writes there is
`SHOP_WRITE_KEY`, or the one we hold where that is not set. `copy` shows how an order's
copies stand; `look` asks its shops once more about one left open, and `make` makes one
anew, once you saw that the shop has none.
"""

import argparse
import asyncio
import os
import random
import sys
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Literal

import httpx2
import msgspec
from postgresql_kit.connection import transaction

from mor.audit import Actor, ActorKind
from mor.config import Environment, Settings, load_settings
from mor.db.connect import Connection, connect
from mor.db.locks import advisory_lock
from mor.ids import (
    ActorId,
    MerchantId,
    ShopClientId,
    ShopConnectionId,
    ShopDomain,
    ShopSigningKeyId,
)
from mor.merchants.store import find_merchant
from mor.order_copies.flow import AskedAgain, NothingToAsk, Retry, ask_again
from mor.order_copies.records import Keeping
from mor.order_copies.settings import KeepingBlocker, KeepingSet, choose_keeping
from mor.order_copies.store import copies_of
from mor.provider_accounts import ProviderAccountKind
from mor.public_ids import parse_merchant_id, parse_order_id
from mor.shops import magento, registry, shopify, woocommerce
from mor.shops.apps import NewApp, app_named, create_app, lock_app, read_app
from mor.shops.port import (
    AccessGranted,
    AccessRefused,
    ShopProfile,
    parse_shop_domain,
)
from mor.shops.records import (
    ShopApp,
    ShopPlatform,
    SyncMode,
    TokenMode,
)
from mor.shops.redactions import redacted_since, redactions_asked
from mor.shops.signing_keys import new_signing_key, public_jwk
from mor.shops.store import (
    connect_shop,
    connection_lock,
    connection_of_shop,
    lock_connection,
    opening_lock,
    record_media_origin,
    store_access,
)
from mor.vendor_failures import (
    CallFailure,
    OutcomeUnknown,
    Unavailable,
    UndecodableBody,
)


SECRET_NAME = "SHOPIFY_CLIENT_SECRET"
WRITE_KEY_NAME = "SHOP_WRITE_KEY"
MAGENTO_ENV_NAMES = (
    "MAGENTO_CONSUMER_KEY",
    "MAGENTO_CONSUMER_SECRET",
    "MAGENTO_ACCESS_TOKEN",
    "MAGENTO_ACCESS_TOKEN_SECRET",
)
BIGCOMMERCE_ENV_NAMES = ("BIGCOMMERCE_ACCESS_TOKEN",)
WOOCOMMERCE_ENV_NAMES = ("WOOCOMMERCE_CONSUMER_KEY", "WOOCOMMERCE_CONSUMER_SECRET")
CLI_ACTOR = Actor(ActorKind.STAFF, ActorId("shops_cli"))
FIRST_KEY = ShopSigningKeyId("mor-1")
TIMEOUT = timedelta(seconds=10)


@dataclass(frozen=True)
class NameTaken:
    """An app is never registered twice: its shops hang on the row."""


@dataclass(frozen=True)
class NoRealApps:
    """This environment has fakes only."""


@dataclass(frozen=True)
class StaticConnected:
    connection_id: ShopConnectionId


@dataclass(frozen=True)
class WrongPlatform:
    """The named app is for a different platform."""


@dataclass(frozen=True)
class RedactedMeanwhile:
    """The shop asked for its data to be deleted while we checked its credentials."""


def _kind(environment: Environment) -> ProviderAccountKind | NoRealApps:
    match environment:
        case Environment.DEV:
            return NoRealApps()
        case Environment.TEST:
            return ProviderAccountKind.SANDBOX
        case Environment.PROD:
            return ProviderAccountKind.LIVE


async def add_shopify_app(
    conn: Connection,
    settings: Settings,
    name: str,
    client_id: ShopClientId,
    client_secret: str,
    token_mode: TokenMode,
    now: datetime,
    rng: random.Random,
) -> ShopApp | NameTaken | NoRealApps:
    """With a signing key of its own in `signed_key`. Never commits."""
    kind = _kind(settings.environment)
    if isinstance(kind, NoRealApps):
        return kind
    if await app_named(conn, name) is not None:
        return NameTaken()
    match token_mode:
        case TokenMode.SIGNED_KEY:
            signing_key = new_signing_key(FIRST_KEY)
        case TokenMode.REFRESH_TOKEN:
            signing_key = None
        case TokenMode.STATIC_CREDENTIAL:
            raise AssertionError(token_mode)
    app_id = await create_app(
        conn,
        settings.secret_keys,
        NewApp(
            platform=ShopPlatform.SHOPIFY,
            kind=kind,
            name=name,
            base_url=shopify.ADMIN,
            timeout=TIMEOUT,
            token_mode=token_mode,
            sync_mode=SyncMode.WEBHOOKS,
            client_id=client_id,
            client_secret=client_secret,
            signing_key=signing_key,
        ),
        now,
        rng,
    )
    return await read_app(conn, settings.secret_keys, app_id)


async def add_static_app(
    conn: Connection,
    settings: Settings,
    platform: ShopPlatform,
    name: str,
    now: datetime,
    rng: random.Random,
) -> ShopApp | NameTaken | NoRealApps:
    """Register a polling app (`static_credential`, `polling`). Never
    commits."""
    kind = _kind(settings.environment)
    if isinstance(kind, NoRealApps):
        return kind
    if await app_named(conn, name) is not None:
        return NameTaken()
    app_id = await create_app(
        conn,
        settings.secret_keys,
        NewApp(
            platform=platform,
            kind=kind,
            name=name,
            base_url="",
            timeout=TIMEOUT,
            token_mode=TokenMode.STATIC_CREDENTIAL,
            sync_mode=SyncMode.POLLING,
        ),
        now,
        rng,
    )
    return await read_app(conn, settings.secret_keys, app_id)


# What a shop's credentials are, by its platform: BigCommerce's is one token.
type StaticCredentials = (
    magento.MagentoCredentials | woocommerce.WooCommerceCredentials | str
)


@dataclass(frozen=True)
class _Sealable:
    platform: ShopPlatform
    text: str = field(repr=False)


def _sealable(credentials: StaticCredentials) -> _Sealable:
    match credentials:
        case magento.MagentoCredentials():
            return _Sealable(
                ShopPlatform.MAGENTO, magento.encode_credentials(credentials)
            )
        case woocommerce.WooCommerceCredentials():
            return _Sealable(
                ShopPlatform.WOOCOMMERCE, woocommerce.encode_credentials(credentials)
            )
        case str():
            return _Sealable(ShopPlatform.BIGCOMMERCE, credentials)


async def connect_static_shop(
    conn: Connection,
    http: httpx2.AsyncClient,
    settings: Settings,
    app: ShopApp,
    merchant_id: MerchantId,
    shop_domain: ShopDomain,
    credentials: StaticCredentials,
    now: datetime,
    rng: random.Random,
) -> StaticConnected | WrongPlatform | AccessRefused | RedactedMeanwhile | CallFailure:
    """Verify credentials against the store and connect (or
    reconnect) it under the shop's advisory locks. Commits its own transaction."""
    sealable = _sealable(credentials)
    if app.platform != sealable.platform:
        return WrongPlatform()
    encoded = sealable.text
    granted = AccessGranted(token=encoded, lasts=None, refresh_token=None)
    async with advisory_lock(conn, opening_lock(app.id, shop_domain)):
        standing = await connection_of_shop(conn, app.id, shop_domain)
        if standing is None:
            redactions = await redactions_asked(conn, app.id, shop_domain)
            profile = await registry.read_shop(
                http, settings.environment, app, shop_domain, encoded, now, rng
            )
            if not isinstance(profile, ShopProfile):
                return profile
            async with transaction(conn):
                await lock_app(conn, app.id)
                if await redacted_since(conn, app.id, shop_domain, redactions):
                    return RedactedMeanwhile()
                connection_id = await connect_shop(
                    conn,
                    settings.secret_keys,
                    app.id,
                    merchant_id,
                    shop_domain,
                    granted,
                    profile.prices_include_tax,
                    CLI_ACTOR,
                    now,
                    rng,
                    media_origin=profile.media_origin,
                )
            return StaticConnected(connection_id)
        async with advisory_lock(conn, connection_lock(standing.id)):
            redactions = await redactions_asked(conn, app.id, shop_domain)
            profile = await registry.read_shop(
                http, settings.environment, app, shop_domain, encoded, now, rng
            )
            if not isinstance(profile, ShopProfile):
                return profile
            async with transaction(conn):
                connection = await lock_connection(
                    conn, settings.secret_keys, standing.id
                )
                await store_access(
                    conn,
                    settings.secret_keys,
                    connection,
                    granted,
                    redactions,
                    CLI_ACTOR,
                    now,
                    rng,
                )
                await record_media_origin(conn, standing.id, profile.media_origin)
            return StaticConnected(standing.id)


type Switched = Literal[
    "switched",
    "no such shop",
    "its platform takes no orders from us",
    "its platform takes no stock for our orders",
    "the shop does not have our app",
    "SHOP_WRITE_KEY is not set, and we hold no key",
]


async def switch_copies(
    conn: Connection,
    settings: Settings,
    app_name: str,
    shop: str,
    keeping: Keeping,
    write_key: str,
    now: datetime,
    rng: random.Random,
) -> Switched:
    """What the shop's merchant would choose on its page. An empty key leaves the one we
    hold. Never commits."""
    app_id = await app_named(conn, app_name)
    shop_domain = parse_shop_domain(shop)
    if app_id is None or shop_domain is None:
        return "no such shop"
    standing = await connection_of_shop(conn, app_id, shop_domain)
    if standing is None:
        return "no such shop"
    chosen = await choose_keeping(
        conn,
        settings.secret_keys,
        await read_app(conn, settings.secret_keys, app_id),
        await lock_connection(conn, settings.secret_keys, standing.id),
        keeping,
        write_key or None,
        CLI_ACTOR,
        now,
        rng,
    )
    match chosen:
        case KeepingSet():
            return "switched"
        case KeepingBlocker.TAKES_NO_ORDERS:
            return "its platform takes no orders from us"
        case KeepingBlocker.TAKES_NO_STOCK:
            return "its platform takes no stock for our orders"
        case KeepingBlocker.NOT_INSTALLED:
            return "the shop does not have our app"
        case KeepingBlocker.NO_KEY:
            return "SHOP_WRITE_KEY is not set, and we hold no key"


async def _copies_told(
    conn: Connection,
    order: str,
    how: Retry | None,
    now: datetime,
    rng: random.Random,
) -> str | None:
    order_id = parse_order_id(order)
    if order_id is None:
        return None
    copies = await copies_of(conn, order_id)
    lines: list[str] = []
    for copy in copies:
        told = f"{copy.state} {copy.shop_order_id or ''} {copy.detail or ''}".rstrip()
        if how is not None:
            match await ask_again(conn, copy.id, how, CLI_ACTOR, now, rng):
                case AskedAgain():
                    told += ": asked again"
                case NothingToAsk(state=state):
                    told += f": nothing to ask, it is {state}"
                case None:
                    raise AssertionError(copy.id)
        lines.append(told)
    return "\n".join(lines) if lines else "no copies"


def told_to_platform(app: ShopApp, egress_ips: tuple[str, ...] = ()) -> str:
    """Without any secret."""
    lines: list[str] = []
    if app.token_mode != TokenMode.STATIC_CREDENTIAL:
        lines.append(f"app address       /shops/{app.id}")
    if app.sync_mode == SyncMode.WEBHOOKS:
        lines.append(f"webhooks go to    /webhooks/shop/{app.id}")
    lines.append(f"token mode        {app.token_mode}")
    lines.append(f"sync mode         {app.sync_mode}")
    if app.signing_key is not None:
        jwk = msgspec.json.encode(public_jwk(app.signing_key)).decode()
        lines.append(f"public key        {jwk}")
    if egress_ips:
        lines.append(f"call from         {', '.join(egress_ips)}")
    else:
        lines.append(
            "call from         not set (set EGRESS_IPS for the platform's IP allowlist)"
        )
    return "\n".join(lines)


async def _connect_static_cli(
    args: argparse.Namespace,
    env: Mapping[str, str],
    settings: Settings,
    now: datetime,
    rng: random.Random,
) -> int:
    values: list[str] = []
    match args.command:
        case "connect-magento":
            names = MAGENTO_ENV_NAMES
        case "connect-bigcommerce":
            names = BIGCOMMERCE_ENV_NAMES
        case "connect-woocommerce":
            names = WOOCOMMERCE_ENV_NAMES
        case _:
            raise AssertionError(args.command)
    for var in names:
        val = env.get(var, "")
        if val == "":
            print(f"{var} is not set", file=sys.stderr)
            return 1
        values.append(val)
    merchant_id = parse_merchant_id(args.merchant_id)
    if merchant_id is None:
        print(f"invalid merchant id {args.merchant_id}", file=sys.stderr)
        return 1
    shop_domain = parse_shop_domain(args.shop_domain)
    if shop_domain is None:
        print(f"invalid shop domain {args.shop_domain}", file=sys.stderr)
        return 1
    creds: StaticCredentials = values[0]
    if args.command == "connect-magento":
        creds = magento.MagentoCredentials(
            consumer_key=values[0],
            consumer_secret=values[1],
            access_token=values[2],
            access_token_secret=values[3],
        )
    elif args.command == "connect-woocommerce":
        creds = woocommerce.WooCommerceCredentials(
            consumer_key=values[0], consumer_secret=values[1]
        )
    async with (
        await connect(settings.database_url) as conn,
        httpx2.AsyncClient() as http,
    ):
        app_id = await app_named(conn, args.app_name)
        if app_id is None:
            print(f"no shop app {args.app_name}", file=sys.stderr)
            return 1
        app = await read_app(conn, settings.secret_keys, app_id)
        if await find_merchant(conn, merchant_id) is None:
            print(f"no merchant {args.merchant_id}", file=sys.stderr)
            return 1
        outcome = await connect_static_shop(
            conn, http, settings, app, merchant_id, shop_domain, creds, now, rng
        )
        match outcome:
            case StaticConnected(connection_id=connection_id):
                print(f"connected {shop_domain} ({connection_id})")
                return 0
            case WrongPlatform():
                print(f"{args.app_name} is for a different platform", file=sys.stderr)
                return 1
            case RedactedMeanwhile():
                print("shop requested deletion; try again", file=sys.stderr)
                return 1
            case AccessRefused(detail=detail):
                print(f"credentials refused: {detail}", file=sys.stderr)
                return 1
            case Unavailable() | OutcomeUnknown() | UndecodableBody():
                print(f"store unreachable: {outcome}", file=sys.stderr)
                return 1


async def _main(argv: list[str], env: Mapping[str, str]) -> int:
    parser = argparse.ArgumentParser(prog="python -m mor.shops")
    commands = parser.add_subparsers(dest="command", required=True)
    add = commands.add_parser("add-shopify", help="register our app at Shopify")
    add.add_argument("name", help="our own name for it, in shop_app")
    add.add_argument("client_id")
    add.add_argument(
        "--mode",
        choices=[TokenMode.REFRESH_TOKEN.value, TokenMode.SIGNED_KEY.value],
        default=TokenMode.REFRESH_TOKEN.value,
        help="how it gets tokens (default: refresh_token, for a custom app)",
    )
    for platform in (
        ShopPlatform.MAGENTO,
        ShopPlatform.BIGCOMMERCE,
        ShopPlatform.WOOCOMMERCE,
    ):
        add = commands.add_parser(
            f"add-{platform}", help=f"register our {platform} app"
        )
        add.add_argument("name")
        link = commands.add_parser(
            f"connect-{platform}", help=f"connect a {platform} store"
        )
        link.add_argument("app_name")
        link.add_argument("merchant_id")
        link.add_argument(
            "shop_domain",
            help="store hash"
            if platform == ShopPlatform.BIGCOMMERCE
            else "store hostname",
        )
    copies = commands.add_parser("copies", help="keep our orders in a shop too")
    copies.add_argument("app_name")
    copies.add_argument("shop_domain")
    copies.add_argument("keeping", choices=[each.value for each in Keeping])
    copy = commands.add_parser("copy", help="an order's copies, or one asked again")
    copy.add_argument("order_id")
    copy.add_argument("how", nargs="?", choices=("look", "make"))
    show = commands.add_parser("show", help="what the platform has to be told")
    show.add_argument("name")
    args = parser.parse_args(argv)
    settings = load_settings(env)
    now = datetime.now(UTC)
    rng = random.SystemRandom()
    if args.command in (
        "connect-magento",
        "connect-bigcommerce",
        "connect-woocommerce",
    ):
        return await _connect_static_cli(args, env, settings, now, rng)
    async with await connect(settings.database_url) as conn, transaction(conn):
        match args.command:
            case "add-shopify":
                client_secret = env.get(SECRET_NAME, "")
                if client_secret == "":
                    print(f"{SECRET_NAME} is not set", file=sys.stderr)
                    return 1
                added = await add_shopify_app(
                    conn,
                    settings,
                    args.name,
                    ShopClientId(args.client_id),
                    client_secret,
                    TokenMode(args.mode),
                    now,
                    rng,
                )
                match added:
                    case NameTaken():
                        print(f"there is an app {args.name} already", file=sys.stderr)
                        return 1
                    case NoRealApps():
                        print("dev has fake shops only", file=sys.stderr)
                        return 1
                    case ShopApp():
                        print(told_to_platform(added, settings.egress_ips))
            case "add-magento" | "add-bigcommerce" | "add-woocommerce":
                chosen = ShopPlatform(args.command.removeprefix("add-"))
                added = await add_static_app(
                    conn, settings, chosen, args.name, now, rng
                )
                match added:
                    case NameTaken():
                        print(f"there is an app {args.name} already", file=sys.stderr)
                        return 1
                    case NoRealApps():
                        print("dev has fake shops only", file=sys.stderr)
                        return 1
                    case ShopApp():
                        print(told_to_platform(added, settings.egress_ips))
            case "copies":
                switched = await switch_copies(
                    conn,
                    settings,
                    args.app_name,
                    args.shop_domain,
                    Keeping(args.keeping),
                    env.get(WRITE_KEY_NAME, ""),
                    now,
                    rng,
                )
                if switched != "switched":
                    print(switched, file=sys.stderr)
                    return 1
                print(f"its orders from now: {args.keeping}")
            case "copy":
                told = await _copies_told(conn, args.order_id, args.how, now, rng)
                if told is None:
                    print(f"no order {args.order_id}", file=sys.stderr)
                    return 1
                print(told)
            case "show":
                app_id = await app_named(conn, args.name)
                if app_id is None:
                    print(f"no shop app {args.name}", file=sys.stderr)
                    return 1
                app = await read_app(conn, settings.secret_keys, app_id)
                print(told_to_platform(app, settings.egress_ips))
            case _:
                raise AssertionError(args.command)
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(_main(sys.argv[1:], os.environ)))

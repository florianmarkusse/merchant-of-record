"""Our app at a real shop platform, from the command line
(docs/design-storefront.md §9, §12). The fakes' apps come from the seed.

    uv run python -m mor.shops add-shopify "app name" <client id> [--mode ...]
    uv run python -m mor.shops show "app name"

`add-shopify` reads the app's client secret from `SHOPIFY_CLIENT_SECRET`, and makes our
signing key when `signed_key` is chosen; both are sealed in the database. Custom apps
for a merchant's store use `refresh_token` (token exchange with expiring offline tokens,
the default); `signed_key` is for stores in our own organization or a public app. Each
command prints what the platform has to be told: our addresses there, the addresses we
call from (`EGRESS_IPS`, for Shopify's IP allowlist), and the public key if any. In
`test` the app is a sandbox one, in `prod` a live one; `dev` has fakes only.
"""

import argparse
import asyncio
import os
import random
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import msgspec
from postgresql_kit.connection import transaction

from mor.config import Environment, Settings, load_settings
from mor.db.connect import Connection, connect
from mor.ids import ShopClientId, ShopSigningKeyId
from mor.provider_accounts import ProviderAccountKind
from mor.shops import shopify
from mor.shops.apps import NewApp, app_named, create_app, read_app
from mor.shops.records import ShopApp, ShopPlatform, TokenMode
from mor.shops.signing_keys import new_signing_key, public_jwk


SECRET_NAME = "SHOPIFY_CLIENT_SECRET"
FIRST_KEY = ShopSigningKeyId("mor-1")
TIMEOUT = timedelta(seconds=10)


@dataclass(frozen=True)
class NameTaken:
    """An app is never registered twice: its shops hang on the row."""


@dataclass(frozen=True)
class NoRealApps:
    """This environment has fakes only."""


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
            client_id=client_id,
            client_secret=client_secret,
            signing_key=signing_key,
        ),
        now,
        rng,
    )
    return await read_app(conn, settings.secret_keys, app_id)


def told_to_platform(app: ShopApp, egress_ips: tuple[str, ...] = ()) -> str:
    """Without any secret."""
    lines = [
        f"app address       /shops/{app.id}",
        f"webhooks go to    /webhooks/shop/{app.id}",
        f"token mode        {app.token_mode}",
    ]
    if app.signing_key is not None:
        jwk = msgspec.json.encode(public_jwk(app.signing_key)).decode()
        lines.append(f"public key        {jwk}")
    if egress_ips:
        lines.append(f"call from         {', '.join(egress_ips)}")
    else:
        lines.append(
            "call from         not set (set EGRESS_IPS for Shopify's IP allowlist)"
        )
    return "\n".join(lines)


async def _main(argv: list[str], env: Mapping[str, str]) -> int:
    parser = argparse.ArgumentParser(prog="python -m mor.shops")
    commands = parser.add_subparsers(dest="command", required=True)
    add = commands.add_parser("add-shopify", help="register our app at Shopify")
    add.add_argument("name", help="our own name for it, in shop_app")
    add.add_argument("client_id")
    add.add_argument(
        "--mode",
        choices=[mode.value for mode in TokenMode],
        default=TokenMode.REFRESH_TOKEN.value,
        help="how it gets tokens (default: refresh_token, for a custom app)",
    )
    show = commands.add_parser("show", help="what the platform has to be told")
    show.add_argument("name")
    args = parser.parse_args(argv)
    settings = load_settings(env)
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
                    datetime.now(UTC),
                    random.SystemRandom(),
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

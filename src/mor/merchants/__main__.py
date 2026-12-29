"""Merchants, API keys and KYB from the command line, until there is a
dashboard and staff sign-in (docs/design-quote.md §5, 4d-1;
docs/design-payments.md §6).

    uv run python -m mor.merchants create "Legal Name Co., Ltd." "Shop Name"
    uv run python -m mor.merchants list
    uv run python -m mor.merchants key mer_…        # prints the key, once
    uv run python -m mor.merchants revoke <key id>
    uv run python -m mor.merchants kyb mer_… approved   # pending, suspended
    uv run python -m mor.merchants ship-from mer_… "Name" email phone \
        "street" "city" --region "Province" [--line2 …] [--postcode …]
    uv run python -m mor.merchants shop-link mer_… "app name" shop-address

`kyb` leaves the merchant's names and its storefront's address as they are; the staff
page `/staff/merchants` sets them in the same step.

`shop-link` says whose a shop is before it installs our app there, which would
otherwise make it a new merchant (docs/design-storefront.md §9).

Keys are for the environment the command runs in (`ENVIRONMENT`), and
work only there.
"""

import argparse
import asyncio
import os
import random
import sys
from datetime import UTC, datetime

from postgresql_kit.connection import transaction

from mor.audit import Actor, ActorKind
from mor.checkout import addresses
from mor.checkout.addresses import Address, parse_address
from mor.config import load_settings
from mor.db.connect import Connection, connect
from mor.db.locks import advisory_lock
from mor.ids import ActorId, ApiKeyId, ShopAppId
from mor.markets.store import market_in_force
from mor.merchants.records import DEFAULT_DAILY_VENDOR_ASKS, KybState
from mor.merchants.ship_from import set_ship_from, ship_from_countries
from mor.merchants.store import (
    create_api_key,
    create_merchant,
    find_merchant,
    key_env,
    merchants,
    revoke_api_key,
)
from mor.public_ids import merchant_public_id, parse_merchant_id
from mor.shops.apps import app_named
from mor.shops.port import parse_shop_domain
from mor.shops.store import Linked, ShopHasMerchant, link_shop, opening_lock
from mor.storefront.approving import Settled, settle_merchant


OPERATOR = Actor(ActorKind.STAFF, ActorId("cli"))


async def _link(
    conn: Connection, app_id: ShopAppId, shop: str, wanted: str, now: datetime
) -> int:
    shop_domain = parse_shop_domain(shop)
    if shop_domain is None:
        print(f"not a shop's address: {shop}", file=sys.stderr)
        return 1
    merchant_id = parse_merchant_id(wanted)
    async with (
        advisory_lock(conn, opening_lock(app_id, shop_domain)),
        transaction(conn),
    ):
        if merchant_id is None or await find_merchant(conn, merchant_id) is None:
            print(f"no merchant {wanted}", file=sys.stderr)
            return 1
        linked = await link_shop(conn, app_id, shop_domain, merchant_id, OPERATOR, now)
    match linked:
        case ShopHasMerchant(merchant_id=owner):
            print(
                f"{shop_domain} installed our app already, as"
                f" {merchant_public_id(owner)}",
                file=sys.stderr,
            )
            return 1
        case Linked():
            print(f"{shop_domain} is {wanted} once it installs our app")
            return 0


async def _main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="python -m mor.merchants")
    commands = parser.add_subparsers(dest="command", required=True)
    create = commands.add_parser("create", help="create a merchant")
    create.add_argument("legal_name")
    create.add_argument("display_name")
    create.add_argument("--country", default="VN")
    create.add_argument(
        "--daily-vendor-asks", type=int, default=DEFAULT_DAILY_VENDOR_ASKS
    )
    commands.add_parser("list", help="list merchants")
    key = commands.add_parser("key", help="create an API key, shown once")
    key.add_argument("merchant")
    revoke = commands.add_parser("revoke", help="revoke an API key")
    revoke.add_argument("key_id")
    kyb = commands.add_parser("kyb", help="set a merchant's KYB state")
    kyb.add_argument("merchant")
    kyb.add_argument("state", choices=[state.value for state in KybState])
    ship_from = commands.add_parser(
        "ship-from", help="set where a merchant's parcels leave from"
    )
    ship_from.add_argument("merchant")
    ship_from.add_argument("name")
    ship_from.add_argument("email")
    ship_from.add_argument("phone")
    ship_from.add_argument("line1")
    ship_from.add_argument("city")
    ship_from.add_argument("--line2", default="")
    ship_from.add_argument("--region", default="")
    ship_from.add_argument("--postcode", default="")
    ship_from.add_argument("--country", default="VN")
    shop_link = commands.add_parser(
        "shop-link", help="set whose a shop is, before it installs our app"
    )
    shop_link.add_argument("merchant")
    shop_link.add_argument("app", help="our app there, by its name in shop_app")
    shop_link.add_argument("shop", help="the shop's permanent address there")
    args = parser.parse_args(argv)
    settings = load_settings(os.environ)
    now = datetime.now(UTC)
    rng = random.SystemRandom()
    async with await connect(settings.database_url) as conn:
        match args.command:
            case "create":
                async with transaction(conn):
                    seller = await create_merchant(
                        conn,
                        args.legal_name,
                        args.display_name,
                        args.country,
                        args.daily_vendor_asks,
                        OPERATOR,
                        now,
                        rng,
                    )
                print(merchant_public_id(seller.id))
            case "list":
                for seller in await merchants(conn):
                    print(
                        merchant_public_id(seller.id),
                        seller.display_name,
                        f"({seller.legal_name})",
                        f"kyb {seller.kyb_state}",
                    )
            case "key":
                merchant_id = parse_merchant_id(args.merchant)
                async with transaction(conn):
                    if (
                        merchant_id is None
                        or await find_merchant(conn, merchant_id) is None
                    ):
                        print(f"no merchant {args.merchant}", file=sys.stderr)
                        return 1
                    new = await create_api_key(
                        conn, merchant_id, key_env(settings.environment), now, rng
                    )
                print(new.text)
                print(f"key id {new.id}: shown once, store it now", file=sys.stderr)
            case "revoke":
                async with transaction(conn):
                    revoked = await revoke_api_key(conn, ApiKeyId(args.key_id), now)
                if not revoked:
                    print(f"no active key {args.key_id}", file=sys.stderr)
                    return 1
                print(f"revoked {args.key_id}")
            case "kyb":
                merchant_id = parse_merchant_id(args.merchant)
                state = KybState(args.state)
                known = False
                if merchant_id is not None:
                    async with transaction(conn):
                        settled = await settle_merchant(
                            conn, merchant_id, state, None, OPERATOR, now, rng
                        )
                        known = isinstance(settled, Settled)
                if not known:
                    print(f"no merchant {args.merchant}", file=sys.stderr)
                    return 1
                print(f"{args.merchant} kyb {state}")
            case "ship-from":
                merchant_id = parse_merchant_id(args.merchant)
                async with transaction(conn):
                    if (
                        merchant_id is None
                        or await find_merchant(conn, merchant_id) is None
                    ):
                        print(f"no merchant {args.merchant}", file=sys.stderr)
                        return 1
                    market = await market_in_force(conn)
                    if market is None:
                        print("no market data loaded", file=sys.stderr)
                        return 1
                    parsed = parse_address(
                        {
                            addresses.NAME: args.name,
                            addresses.EMAIL: args.email,
                            addresses.PHONE: args.phone,
                            addresses.LINE1: args.line1,
                            addresses.LINE2: args.line2,
                            addresses.CITY: args.city,
                            addresses.REGION: args.region,
                            addresses.POSTCODE: args.postcode,
                            addresses.COUNTRY: args.country,
                        },
                        ship_from_countries(market),
                    )
                    if not isinstance(parsed, Address):
                        for field, problem in sorted(parsed.items()):
                            print(f"{field}: {problem}", file=sys.stderr)
                        return 1
                    await set_ship_from(conn, merchant_id, parsed, OPERATOR, now, rng)
                print(f"{args.merchant} ships from {parsed.city}, {parsed.country}")
            case "shop-link":
                app_id = await app_named(conn, args.app)
                if app_id is None:
                    print(f"no shop app {args.app}", file=sys.stderr)
                    return 1
                return await _link(conn, app_id, args.shop, args.merchant, now)
            case _:
                raise AssertionError(args.command)
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(_main(sys.argv[1:])))

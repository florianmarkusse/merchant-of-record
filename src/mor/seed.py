"""Seed the test setup with synthetic accounts (docs/design-test-setup.md §3).

    ENVIRONMENT=test DATABASE_URL=postgresql:///mor_sandbox \\
        uv run --env-file .env.sandbox python -m mor.seed

The server must be running: the fakes are set up over HTTP, their webhooks
under SELF_URL included. Refused in prod. Running it again creates nothing and
sets the fakes up again, which they treat as an update.

Every duty vendor the market data in force names (`zonos`) gets an account
pointing at the fake duty vendor, which is given a few rates
(FAKE_DUTY_RATES), one of them differing from our own rows so the staff
page shows a disagreement.

Every carrier a live route names (`carrier_api` in shipping_routes.csv)
gets an account pointing at the fake carrier, its prices used for
PRICE_VALID_FOR under the `carrier_first` rule (decided 19-Nov-2026). The
fake answers its own default prices.

One fake PSP account per wiring (how news arrives, how it captures, its
duplicate guard), each set up at the fake PSP as a merchant would on its
dashboard, and a default route to the push / sale / keyed one
(docs/design-payments.md §2). Another wiring is tried by adding a route row.
Each reads its settlement, keyed accounts by report file and the others
through the API (§7.1). A keyed account's refund waits until the sandbox page ends
it; the others' are paid at once (docs/design-refunds.md §10).

One fake bank account per currency, each read for its transactions, and
every fake PSP account paying out each currency into it, on both sides
(docs/design-payments.md §7, the bank statement).

A synthetic merchant, "Sandbox Shop", with an API key for this
environment: the key is printed when it is created, and only then
(docs/design-quote.md §5, 4d-1); a made-up ship-from address in VN and
our codes for its SKUs SANDBOX-TEE and SANDBOX-SHIRT
(docs/design-shipments.md §4). Its catalog holds the T-shirt, ready to be sold,
and a dress that waits for our code, with the merchant's own as a suggestion, and
two boxes to pack them in
(docs/design-storefront.md §4).

Our app at the fake shop platform, one per way a platform gives tokens, each with a
shop that has it installed, linked to the Sandbox Shop. Nobody has opened the app there
yet (docs/design-storefront.md §9).
"""

import asyncio
import os
import random
import sys
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import httpx2
from postgresql_kit.connection import transaction
from postgresql_kit.rows import has_row

from mor.audit import Actor, ActorKind
from mor.bank.accounts import (
    bank_account_by_name,
    create_bank_account,
    set_payout_destination,
    set_rail_bank_account,
)
from mor.bank.fetch import start_reading
from mor.bank.port import BankAccount, BankProvider
from mor.carriers.accounts import (
    carrier_account,
    create_carrier_account,
    read_carrier_account,
)
from mor.carriers.records import (
    CarrierAccount,
    CarrierCancelMode,
    CarrierProvider,
    CarrierTrackingMode,
    PriceExpiry,
)
from mor.catalog.boxes import Box, boxes_in_force, set_boxes
from mor.catalog.defaults import (
    MakerDetails,
    add_maker,
    set_shop_defaults,
    set_type_weight,
)
from mor.catalog.entering import lock_entry_by_hand
from mor.catalog.records import (
    ENGLISH,
    HandmadeVariant,
    ProductDetails,
    ProductState,
    ProductText,
    VariantDetails,
)
from mor.catalog.store import create_product, products_of
from mor.catalog.suggestions import suggest_merchant_code
from mor.checkout.addresses import Address
from mor.config import Environment, Settings, load_settings
from mor.db.connect import Connection, connect
from mor.disputes.polling import start_dispute_listing
from mor.duties.lookups import create_vendor_account, vendor_account
from mor.duties.port import DutyProvider
from mor.ids import (
    ActorId,
    CarrierCode,
    CountryCode,
    DialCode,
    DutyVendorName,
    HsCode,
    MerchantId,
    MerchantSku,
    ShopClientId,
    ShopDomain,
    ShopSigningKeyId,
    StorefrontSlug,
)
from mor.markets.store import latest_load, read_market
from mor.merchants.classifications import classifications_in_force, classify
from mor.merchants.records import DEFAULT_DAILY_VENDOR_ASKS, KybState, NewKey
from mor.merchants.ship_from import set_ship_from, ship_from_in_force
from mor.merchants.store import (
    create_api_key,
    create_merchant,
    key_env,
    merchant_has_key,
    merchants,
    set_kyb_state,
)
from mor.messaging.guard import DuplicateGuard
from mor.money.amount import Money
from mor.money.currency import Currency
from mor.payouts.records import PayoutCurrency, PayoutMethod, PayoutRail
from mor.payouts.settings import (
    payout_currencies,
    payout_rail,
    set_payout_currency,
)
from mor.provider_accounts import ProviderAccountKind
from mor.psp.accounts import add_route, create_psp_account, psp_account_by_name
from mor.psp.port import (
    CaptureMode,
    PaymentMethod,
    PspAccount,
    PspProvider,
    SettlementMode,
    StatusMode,
)
from mor.rails.accounts import create_rail_account, rail_account_by_name
from mor.rails.port import RailAccount, RailProvider, RailStatusMode
from mor.settlement.fetch import start_settlement_reading
from mor.shops.apps import NewApp, app_named, create_app, read_app
from mor.shops.records import (
    CopyStock,
    OrderCopies,
    ShopApp,
    ShopPlatform,
    SigningKey,
    SyncMode,
    TokenMode,
)
from mor.shops.signing_keys import new_signing_key, public_pem
from mor.shops.store import link_shop, linked_merchant
from mor.storefront.addresses import storefront_origin
from mor.storefront.store import make_example


SEEDER = Actor(ActorKind.SYSTEM, ActorId("seed"))
TIMEOUT = timedelta(seconds=5)
POLL_INTERVAL = timedelta(minutes=1)
PRICE_VALID_FOR = timedelta(hours=24)
# One seed at a time: a second waits for the first to commit, then finds
# its accounts. Released with the transaction.
SEED_LOCK = "seed:accounts"

# (destination, HS prefix, duty, tax) as the fake writes them. TH 6109
# duty differs from our hs_rates.csv on purpose.
FAKE_DUTY_RATES = (
    ("TH", "6109", "25%", "7%"),
    ("SG", "61", "0%", "9%"),
    ("SG", "62", "0%", "9%"),
)


@dataclass(frozen=True)
class SeedInProd:
    """The seed was started against prod: an operator mistake."""


@dataclass(frozen=True)
class FakeUnreachable:
    """The fake did not take a subscription; most likely the server is not
    running at SELF_URL."""

    detail: str


async def lock_seed(conn: Connection, settings: Settings) -> SeedInProd | None:
    """The first step of a seed, in the caller's transaction: one runs at a
    time, and never in prod. Never commits."""
    if settings.environment == Environment.PROD:
        return SeedInProd()
    await conn.execute(
        "SELECT pg_advisory_xact_lock(hashtextextended(%(seed_lock)s, 0))",
        {"seed_lock": SEED_LOCK},
    )
    return None


async def seed_duty_vendors(
    conn: Connection, settings: Settings, now: datetime, rng: random.Random
) -> list[DutyVendorName] | SeedInProd:
    """An account at the fake for every vendor the market data in force
    names and this database lacks; the names created. Never commits."""
    if settings.environment == Environment.PROD:
        return SeedInProd()
    load = await latest_load(conn)
    if load is None:
        return []
    market = await read_market(conn, load.id)
    created: list[DutyVendorName] = []
    for source in market.duty_sources:
        name = source.vendor
        if name is None or name in created:
            continue
        if await vendor_account(conn, name) is not None:
            continue
        url = f"{settings.self_url}/_fake/duty/sandbox-{name}"
        await create_vendor_account(
            conn,
            name,
            DutyProvider.FAKE,
            ProviderAccountKind.FAKE,
            url,
            TIMEOUT,
            now,
            rng,
        )
        created.append(name)
    return created


# Every booking guard and tracking mode the fake carrier offers, spread
# over the seeded carriers in turn (docs/design-shipments.md §2), so the test
# setup exercises each.
CARRIER_WIRINGS = (
    (DuplicateGuard.VENDOR_CONSTRAINT, CarrierTrackingMode.PUSH_FAT),
    (DuplicateGuard.COMPENSABLE, CarrierTrackingMode.POLL),
    (DuplicateGuard.NONE, CarrierTrackingMode.PUSH_THIN),
    (DuplicateGuard.VENDOR_CONSTRAINT, CarrierTrackingMode.POLL),
    (DuplicateGuard.COMPENSABLE, CarrierTrackingMode.PUSH_THIN),
    (DuplicateGuard.NONE, CarrierTrackingMode.PUSH_FAT),
    (DuplicateGuard.VENDOR_CONSTRAINT, CarrierTrackingMode.PUSH_THIN),
    (DuplicateGuard.COMPENSABLE, CarrierTrackingMode.PUSH_FAT),
    (DuplicateGuard.NONE, CarrierTrackingMode.POLL),
)
CARRIER_WEBHOOK_SECRET = "whsec-carrier-sandbox"


def carrier_flavour(guard: DuplicateGuard) -> str:
    """The fake carrier's flavour that keeps the guard's promise
    (`mor.dev_vendors.carrier`)."""
    match guard:
        case DuplicateGuard.VENDOR_CONSTRAINT:
            return "keyed"
        case DuplicateGuard.COMPENSABLE:
            return "cancellable"
        case DuplicateGuard.NONE:
            return "plain"


def carrier_cancel_mode(guard: DuplicateGuard) -> CarrierCancelMode:
    """How that flavour cancels a label: `plain` has no call for it."""
    match guard:
        case DuplicateGuard.VENDOR_CONSTRAINT | DuplicateGuard.COMPENSABLE:
            return CarrierCancelMode.API
        case DuplicateGuard.NONE:
            return CarrierCancelMode.BY_HAND


@dataclass(frozen=True, kw_only=True)
class SeededCarrier:
    account: CarrierAccount
    created: bool


async def seed_carriers(
    conn: Connection, settings: Settings, now: datetime, rng: random.Random
) -> list[SeededCarrier] | SeedInProd:
    """An account at the fake carrier for every carrier a route in the
    market data in force names, made if missing; the wirings go round
    `CARRIER_WIRINGS` in carrier order. Never commits."""
    if settings.environment == Environment.PROD:
        return SeedInProd()
    load = await latest_load(conn)
    if load is None:
        return []
    market = await read_market(conn, load.id)
    routed: set[CarrierCode] = set()
    for route in market.routes:
        for service in market.services:
            if service.code == route.service:
                routed.add(service.carrier)
    seeded: list[SeededCarrier] = []
    for number, carrier in enumerate(sorted(routed)):
        existing = await carrier_account(conn, carrier)
        if existing is not None:
            seeded.append(SeededCarrier(account=existing, created=False))
            continue
        guard, mode = CARRIER_WIRINGS[number % len(CARRIER_WIRINGS)]
        account_id = await create_carrier_account(
            conn,
            carrier,
            CarrierProvider.FAKE,
            ProviderAccountKind.FAKE,
            f"{settings.self_url}/_fake/carrier/{carrier_flavour(guard)}"
            f"/sandbox-{carrier}",
            TIMEOUT,
            PRICE_VALID_FOR,
            PriceExpiry.CARRIER_FIRST,
            now,
            rng,
            book_guard=guard,
            cancel_mode=carrier_cancel_mode(guard),
            tracking_mode=mode,
            poll_interval=POLL_INTERVAL,
            webhook_secret=CARRIER_WEBHOOK_SECRET,
        )
        new_account = await read_carrier_account(conn, account_id)
        seeded.append(SeededCarrier(account=new_account, created=True))
    return seeded


async def subscribe_carrier_webhooks(
    http: httpx2.AsyncClient, settings: Settings, seeded: list[SeededCarrier]
) -> FakeUnreachable | None:
    """The carrier side: each pushing account's webhook registered at the
    fake carrier, as on a carrier's dashboard (docs/design-shipments.md §3).
    Subscribing again replaces it."""
    for seeded_carrier in seeded:
        account = seeded_carrier.account
        match account.tracking_mode:
            case CarrierTrackingMode.PUSH_FAT:
                payload = "fat"
            case CarrierTrackingMode.PUSH_THIN:
                payload = "thin"
            case CarrierTrackingMode.POLL:
                continue
        try:
            response = await http.post(
                f"{account.base_url}/webhooks",
                json={
                    "url": f"{settings.self_url}/webhooks/carrier/{account.id}",
                    "secret": account.webhook_secret,
                    "payload": payload,
                },
            )
        except httpx2.TransportError as error:
            return FakeUnreachable(repr(error))
        if response.status_code != 204:
            return FakeUnreachable(f"status {response.status_code}")
    return None


PSP_GUARDS = (DuplicateGuard.VENDOR_CONSTRAINT, DuplicateGuard.NONE)
DEFAULT_PSP = "sandbox-push_fat-sale-vendor_constraint"


# Short on the test setup, so a settlement cut on the sandbox page shows up
# soon (docs/design-payments.md §7).
SETTLEMENT_INTERVAL = timedelta(minutes=1)


def settlement_mode_for(guard: DuplicateGuard) -> SettlementMode:
    """Both settlement modes on the test setup without doubling the
    accounts: keyed accounts read reports, the others the API. The fuzzer
    draws the two apart."""
    if guard == DuplicateGuard.VENDOR_CONSTRAINT:
        return SettlementMode.FILE
    return SettlementMode.API


def refunds_for(guard: DuplicateGuard) -> str:
    """How the fake answers a refund (`mor.dev_vendors.psp`): the default route's
    account waits, so that a person sees both steps."""
    if guard == DuplicateGuard.VENDOR_CONSTRAINT:
        return "pending"
    return "at_once"


def psp_name(mode: StatusMode, capture: CaptureMode, guard: DuplicateGuard) -> str:
    return f"sandbox-{mode.value}-{capture.value}-{guard.value}"


async def seed_psp_accounts(
    conn: Connection, settings: Settings, now: datetime, rng: random.Random
) -> list[PspAccount] | SeedInProd:
    """Every wiring's account, made if missing, and the default route if
    there is none. Never commits."""
    if settings.environment == Environment.PROD:
        return SeedInProd()
    seeded: list[PspAccount] = []
    for mode in StatusMode:
        for capture in CaptureMode:
            for guard in PSP_GUARDS:
                name = psp_name(mode, capture, guard)
                account = await psp_account_by_name(conn, name)
                if account is None:
                    account = await create_psp_account(
                        conn,
                        name,
                        PspProvider.FAKE,
                        ProviderAccountKind.FAKE,
                        f"{settings.self_url}/_fake/psp/{name}",
                        TIMEOUT,
                        mode,
                        capture,
                        guard,
                        (PaymentMethod.CARD, PaymentMethod.QR),
                        rng.randbytes(16).hex(),
                        settlement_mode_for(guard),
                        now,
                        rng,
                        POLL_INTERVAL,
                        SETTLEMENT_INTERVAL,
                    )
                # Every account reads its settlement; the cursor's insert
                # keeps a second seed run from starting a second reader.
                await start_settlement_reading(conn, account.id, SEEDER, now, rng)
                await start_dispute_listing(conn, account.id, SEEDER, now, rng)
                seeded.append(account)
    if not await has_row(conn, "SELECT 1 FROM psp_route LIMIT 1", {}):
        default = await psp_account_by_name(conn, DEFAULT_PSP)
        assert default is not None
        await add_route(conn, default.id, None, None, now, SEEDER, now, rng)
    return seeded


def bank_name(currency: Currency) -> str:
    return f"sandbox-bank-{currency.value.lower()}"


@dataclass(frozen=True, kw_only=True)
class _SeededRail:
    """One rail per currency, so the test setup has both ways of hearing and both guards
    (docs/design-payouts.md §7)."""

    pays: PayoutCurrency
    status_mode: RailStatusMode
    guard: DuplicateGuard
    most_per_transfer: Money | None


SEEDED_RAILS = (
    _SeededRail(
        pays=PayoutCurrency(
            PayoutMethod.LOCAL_TRANSFER,
            minimum=Money(1_300_000, Currency.VND),
            transfer_fee=Money(10_000, Currency.VND),
        ),
        status_mode=RailStatusMode.PUSH,
        guard=DuplicateGuard.VENDOR_CONSTRAINT,
        most_per_transfer=Money(499_999_999, Currency.VND),
    ),
    _SeededRail(
        pays=PayoutCurrency(
            PayoutMethod.SWIFT,
            minimum=Money(50_000, Currency.USD),
            transfer_fee=Money(2_500, Currency.USD),
        ),
        status_mode=RailStatusMode.POLL,
        guard=DuplicateGuard.NONE,
        most_per_transfer=None,
    ),
)


async def seed_payout_currencies(
    conn: Connection, settings: Settings, now: datetime, rng: random.Random
) -> list[RailAccount] | SeedInProd:
    """What paying a merchant in VND and in USD takes, made if missing: the contract's
    minimums, made-up transfer fees, and a fake rail that sends it. A currency set up
    before there were rails gets one. Never commits."""
    if settings.environment == Environment.PROD:
        return SeedInProd()
    seeded: list[RailAccount] = []
    for wanted in SEEDED_RAILS:
        currency = wanted.pays.minimum.currency
        name = f"sandbox-rail-{currency.value.lower()}"
        account = await rail_account_by_name(conn, name)
        if account is None:
            account = await create_rail_account(
                conn,
                name,
                RailProvider.FAKE,
                ProviderAccountKind.FAKE,
                f"{settings.self_url}/_fake/rail/{name}",
                TIMEOUT,
                wanted.status_mode,
                wanted.guard,
                wanted.guard,
                rng.randbytes(16).hex(),
                now,
                rng,
                POLL_INTERVAL,
            )
        seeded.append(account)
        if await payout_rail(conn, currency) is None:
            known = await payout_currencies(conn)
            await set_payout_currency(
                conn,
                known.get(currency, wanted.pays),
                PayoutRail(account.id, wanted.most_per_transfer),
                SEEDER,
                now,
            )
    return seeded


async def set_up_fake_rails(
    http: httpx2.AsyncClient,
    settings: Settings,
    rails: list[RailAccount],
    banks: list[BankAccount],
) -> FakeUnreachable | None:
    """The rail's side: each account as set on its dashboard, and the bank accounts that
    show what it does."""
    for account in rails:
        pushes = account.status_mode == RailStatusMode.PUSH
        webhook_url = f"{settings.self_url}/webhooks/rail/{account.id}"
        try:
            response = await http.post(
                f"{account.base_url}/setup",
                json={
                    "keyed": account.transfer_guard == DuplicateGuard.VENDOR_CONSTRAINT,
                    "settles_later": not pushes,
                    "webhook_url": webhook_url if pushes else None,
                    "webhook_secret": account.webhook_secret,
                },
            )
            if response.status_code != 204:
                return FakeUnreachable(f"status {response.status_code}")
            for bank in banks:
                response = await http.post(
                    f"{account.base_url}/banks",
                    json={"currency": bank.currency.value, "bank_account": bank.name},
                )
                if response.status_code != 204:
                    return FakeUnreachable(f"status {response.status_code}")
        except httpx2.TransportError as error:
            return FakeUnreachable(repr(error))
    return None


async def seed_bank_accounts(
    conn: Connection,
    settings: Settings,
    psps: list[PspAccount],
    rails: list[RailAccount],
    now: datetime,
    rng: random.Random,
) -> list[BankAccount] | SeedInProd:
    """A bank account per currency, made if missing, read from now on, with
    every PSP account paying out that currency into it and every rail paying it out of
    it. Never commits."""
    if settings.environment == Environment.PROD:
        return SeedInProd()
    seeded: list[BankAccount] = []
    for currency in Currency:
        name = bank_name(currency)
        account = await bank_account_by_name(conn, name)
        if account is None:
            account = await create_bank_account(
                conn,
                name,
                BankProvider.FAKE,
                ProviderAccountKind.FAKE,
                f"{settings.self_url}/_fake/bank/{name}",
                f"FAKE-{currency.value}-0001",
                currency,
                now,
                rng,
                TIMEOUT,
                SETTLEMENT_INTERVAL,
            )
        await start_reading(conn, account.id, SEEDER, now, rng)
        for psp in psps:
            await set_payout_destination(conn, psp.id, account, now)
        for rail in rails:
            await set_rail_bank_account(conn, rail.id, account, now)
        seeded.append(account)
    return seeded


async def set_up_fake_bank(
    http: httpx2.AsyncClient, banks: list[BankAccount], psps: list[PspAccount]
) -> FakeUnreachable | None:
    """The bank side: each account opened, and each PSP account's payouts
    in its currency pointed at it, as on the PSP's dashboard."""
    for bank in banks:
        try:
            response = await http.post(
                f"{bank.base_url}/setup", json={"currency": bank.currency.value}
            )
            if response.status_code != 204:
                return FakeUnreachable(f"status {response.status_code}")
            for psp in psps:
                response = await http.post(
                    f"{bank.base_url}/destinations", json={"psp_account": psp.name}
                )
                if response.status_code != 204:
                    return FakeUnreachable(f"status {response.status_code}")
        except httpx2.TransportError as error:
            return FakeUnreachable(repr(error))
    return None


async def set_up_fake_psp(
    http: httpx2.AsyncClient, settings: Settings, accounts: list[PspAccount]
) -> FakeUnreachable | None:
    """The PSP side: each account as set on the PSP's dashboard."""
    for account in accounts:
        pushes = account.status_mode != StatusMode.POLL
        payload: str | None = None
        if account.status_mode == StatusMode.PUSH_FAT:
            payload = "full"
        elif account.status_mode == StatusMode.PUSH_THIN:
            payload = "thin"
        try:
            response = await http.post(
                f"{account.base_url}/setup",
                json={
                    "capture": account.capture_mode.value,
                    "keyed": account.create_guard == DuplicateGuard.VENDOR_CONSTRAINT,
                    "webhook_url": (
                        f"{settings.self_url}/webhooks/psp/{account.id}"
                        if pushes
                        else None
                    ),
                    "webhook_secret": account.webhook_secret if pushes else None,
                    "webhook_payload": payload,
                    "refunds": refunds_for(account.refund_guard),
                },
            )
        except httpx2.TransportError as error:
            return FakeUnreachable(repr(error))
        if response.status_code != 204:
            return FakeUnreachable(f"status {response.status_code}")
    return None


async def set_fake_duty_rates(
    http: httpx2.AsyncClient, settings: Settings
) -> FakeUnreachable | None:
    """The vendor side: the fake's rates, as the vendor holds them."""
    for destination, hs_prefix, duty, tax in FAKE_DUTY_RATES:
        try:
            response = await http.post(
                f"{settings.self_url}/_fake/duty/rates",
                json={
                    "destination": destination,
                    "hs_prefix": hs_prefix,
                    "duty": duty,
                    "tax": tax,
                },
            )
        except httpx2.TransportError as error:
            return FakeUnreachable(repr(error))
        if response.status_code != 204:
            return FakeUnreachable(f"status {response.status_code}")
    return None


# Our app at the fake shop platform, by the fake's flavour, and what its shops do with
# an order of ours: a kind per app, and one takes none, as Shopify.
SHOP_FLAVOURS = (
    ("signed", TokenMode.SIGNED_KEY, SyncMode.WEBHOOKS, None),
    (
        "rotating",
        TokenMode.REFRESH_TOKEN,
        SyncMode.WEBHOOKS,
        OrderCopies(CopyStock.TAKES_STOCK, DuplicateGuard.VENDOR_CONSTRAINT),
    ),
    (
        "strict",
        TokenMode.REFRESH_TOKEN,
        SyncMode.WEBHOOKS,
        OrderCopies(CopyStock.RECORDS_ONLY, DuplicateGuard.COMPENSABLE),
    ),
    (
        "static",
        TokenMode.STATIC_CREDENTIAL,
        SyncMode.POLLING,
        OrderCopies(CopyStock.TAKES_STOCK, DuplicateGuard.NONE),
    ),
)
SANDBOX_SHOP = ShopDomain("sandbox-shop.example")


async def seed_shop_apps(
    conn: Connection, settings: Settings, now: datetime, rng: random.Random
) -> list[ShopApp] | SeedInProd:
    """Our app per flavour, made if missing, and the Sandbox Shop's shop linked to it.
    After `seed_merchant`. Never commits."""
    if settings.environment == Environment.PROD:
        return SeedInProd()
    seller_id: MerchantId | None = None
    for seller in await merchants(conn):
        if seller.legal_name == SANDBOX_MERCHANT[0]:
            seller_id = seller.id
    assert seller_id is not None, "seed_merchant runs first"
    seeded: list[ShopApp] = []
    for flavour, token_mode, sync_mode, copies in SHOP_FLAVOURS:
        name = f"sandbox-{flavour}"
        app_id = await app_named(conn, name)
        if app_id is None:
            signing_key: SigningKey | None = None
            client_id: ShopClientId | None = None
            client_secret: str | None = None
            match token_mode:
                case TokenMode.SIGNED_KEY:
                    signing_key = new_signing_key(ShopSigningKeyId("sandbox-key"))
                    client_id = ShopClientId(f"client-{flavour}")
                    client_secret = rng.randbytes(32).hex()
                case TokenMode.REFRESH_TOKEN:
                    client_id = ShopClientId(f"client-{flavour}")
                    client_secret = rng.randbytes(32).hex()
                case TokenMode.STATIC_CREDENTIAL:
                    pass
            app_id = await create_app(
                conn,
                settings.secret_keys,
                NewApp(
                    platform=ShopPlatform.FAKE,
                    kind=ProviderAccountKind.FAKE,
                    name=name,
                    base_url=f"{settings.self_url}/_fake/shop/{flavour}/{name}",
                    timeout=TIMEOUT,
                    token_mode=token_mode,
                    sync_mode=sync_mode,
                    client_id=client_id,
                    client_secret=client_secret,
                    signing_key=signing_key,
                    copies=copies,
                ),
                now,
                rng,
            )
        if await linked_merchant(conn, app_id, SANDBOX_SHOP) is None:
            await link_shop(conn, app_id, SANDBOX_SHOP, seller_id, SEEDER, now)
        app = await read_app(conn, settings.secret_keys, app_id)
        seeded.append(app)
    return seeded


async def set_up_fake_shops(
    http: httpx2.AsyncClient, settings: Settings, apps: list[ShopApp]
) -> FakeUnreachable | None:
    """The platform's side: our app as registered there, and a shop that has it."""
    for app in apps:
        key = app.signing_key
        steps = (
            (
                f"{app.base_url}/setup",
                {
                    "client": "" if app.client_id is None else str(app.client_id),
                    "client_secret": app.client_secret or "",
                    "public_key": None if key is None else public_pem(key),
                    "webhook_url": f"{settings.self_url}/webhooks/shop/{app.id}",
                    "app_url": f"{settings.self_url}/shops/{app.id}",
                },
            ),
            (
                f"{app.base_url}/{SANDBOX_SHOP}/install",
                {"name": SANDBOX_MERCHANT[1], "country": "VN"},
            ),
        )
        for url, body in steps:
            try:
                response = await http.post(url, json=body)
            except httpx2.TransportError as error:
                return FakeUnreachable(repr(error))
            if response.status_code not in (200, 204):
                return FakeUnreachable(f"status {response.status_code}")
    return None


async def _main() -> int:
    settings = load_settings(os.environ)
    now = datetime.now(UTC)
    rng = random.SystemRandom()
    async with await connect(settings.database_url) as conn, transaction(conn):
        if await lock_seed(conn, settings) is not None:
            print("refused: the seed never runs in prod")
            return 1
        vendors = await seed_duty_vendors(conn, settings, now, rng)
        assert not isinstance(vendors, SeedInProd)
        carriers = await seed_carriers(conn, settings, now, rng)
        assert not isinstance(carriers, SeedInProd)
        key = await seed_merchant(conn, settings, now, rng)
        assert not isinstance(key, SeedInProd)
        example = await seed_example(conn, settings, now, rng)
        assert not isinstance(example, SeedInProd)
        shop_apps = await seed_shop_apps(conn, settings, now, rng)
        assert not isinstance(shop_apps, SeedInProd)
        psps = await seed_psp_accounts(conn, settings, now, rng)
        assert not isinstance(psps, SeedInProd)
        rails = await seed_payout_currencies(conn, settings, now, rng)
        assert not isinstance(rails, SeedInProd)
        banks = await seed_bank_accounts(conn, settings, psps, rails, now, rng)
        assert not isinstance(banks, SeedInProd)
    async with httpx2.AsyncClient() as http:
        unreachable = await subscribe_carrier_webhooks(http, settings, carriers)
        if unreachable is None:
            unreachable = await set_fake_duty_rates(http, settings)
        if unreachable is None:
            unreachable = await set_up_fake_psp(http, settings, psps)
        if unreachable is None:
            unreachable = await set_up_fake_bank(http, banks, psps)
        if unreachable is None:
            unreachable = await set_up_fake_rails(http, settings, rails, banks)
        if unreachable is None:
            unreachable = await set_up_fake_shops(http, settings, shop_apps)
    if unreachable is not None:
        print(f"accounts seeded, the fakes not set up: {unreachable.detail}")
        print(f"is the server running at {settings.self_url}? Then seed again.")
        return 1
    print(f"duty vendor accounts created: {', '.join(vendors) or 'none'}")
    for seeded_carrier in carriers:
        made = "new" if seeded_carrier.created else "kept"
        account = seeded_carrier.account
        print(
            f"carrier {account.carrier}: books under {account.book_guard},"
            f" cancels {account.cancel_mode}, tracks by {account.tracking_mode}"
            f" ({made})"
        )
    print(f"{len(psps)} fake PSP accounts set up; default route: {DEFAULT_PSP}")
    print(f"{len(banks)} fake bank accounts, one per currency")
    print(f"{len(rails)} fake payout rails, one per currency we pay in")
    print(f"{len(shop_apps)} fake shop apps, each installed in {SANDBOX_SHOP}")
    example_url = storefront_origin(settings, StorefrontSlug("example"))
    print(f"our example storefront: {example_url}")
    if key is not None:
        print(f"Sandbox Shop API key (shown once): {key.text}")
    return 0


SANDBOX_MERCHANT = ("Sandbox Shop Co., Ltd.", "Sandbox Shop")
# Made up: where the Sandbox Shop ships from, and its SKUs as we classify
# them (docs/design-shipments.md §4).
SANDBOX_SHIP_FROM = Address(
    name="Sandbox Shop Warehouse",
    email="warehouse@sandbox-shop.example",
    phone_dial_code=DialCode("+84"),
    phone_number="281234567",
    line1="1 Example Street",
    line2=None,
    city="Thu Duc",
    region="Ho Chi Minh City",
    postcode="700000",
    country=CountryCode("VN"),
)
SANDBOX_SKUS = (
    (MerchantSku("SANDBOX-TEE"), HsCode("610910")),  # cotton T-shirt, knitted
    (MerchantSku("SANDBOX-SHIRT"), HsCode("620520")),  # men's cotton shirt, woven
)


# Made up, as the shop is.
SANDBOX_MAKER = MakerDetails(
    name="Sandbox Garments Co., Ltd.",
    line1="2 Example Street",
    line2=None,
    city="Thu Duc",
    region="Ho Chi Minh City",
    postcode="700000",
    country=CountryCode("VN"),
)
TEE = ProductDetails(
    state=ProductState.ACTIVE,
    texts=(ProductText(ENGLISH, "Cotton T-shirt", "Knitted, with short sleeves."),),
    product_type="T-shirts",
    material="100% cotton",
    origin_country=None,
    weight_g=None,
    maker_id=None,
    option_names=(),
    image_urls=(),
)
TEE_VARIANTS = (
    HandmadeVariant(
        VariantDetails(
            option_values=(),
            merchant_sku=MerchantSku("SANDBOX-TEE"),
            price=Money(250_000, Currency.VND),
            weight_g=None,
            origin_country=None,
            merchant_hs_code=None,
        ),
        stock=40,
    ),
)
DRESS = ProductDetails(
    state=ProductState.ACTIVE,
    texts=(ProductText(ENGLISH, "Linen dress", "Woven, sleeveless, below the knee."),),
    product_type="Dresses",
    material="100% linen",
    origin_country=None,
    weight_g=350,
    maker_id=None,
    option_names=("Size",),
    image_urls=(),
)
SANDBOX_BOXES = (
    Box(
        name="Mailer",
        length_mm=300,
        width_mm=230,
        height_mm=60,
        weight_g=40,
        max_goods_g=1_000,
    ),
    Box(
        name="Carton",
        length_mm=400,
        width_mm=300,
        height_mm=200,
        weight_g=350,
        max_goods_g=5_000,
    ),
)
DRESS_SIZES = ("S", "M")


async def _seed_catalog(
    conn: Connection, merchant_id: MerchantId, now: datetime, rng: random.Random
) -> None:
    entry = await lock_entry_by_hand(conn, merchant_id)
    maker_id = await add_maker(conn, entry, SANDBOX_MAKER, SEEDER, now, rng)
    refused = await set_shop_defaults(
        conn, entry, CountryCode("VN"), maker_id, SEEDER, now
    )
    assert refused is None, "the maker was added above"
    await set_type_weight(conn, entry, "T-shirts", 180, SEEDER, now)
    await create_product(conn, merchant_id, TEE, TEE_VARIANTS, SEEDER, now, rng)
    sizes: list[HandmadeVariant] = []
    for size in DRESS_SIZES:
        sizes.append(
            HandmadeVariant(
                VariantDetails(
                    option_values=(size,),
                    merchant_sku=MerchantSku(f"SANDBOX-DRESS-{size}"),
                    price=Money(890_000, Currency.VND),
                    weight_g=None,
                    origin_country=None,
                    merchant_hs_code=HsCode("620449"),
                ),
                stock=12,
            )
        )
    dress = await create_product(
        conn, merchant_id, DRESS, tuple(sizes), SEEDER, now, rng
    )
    await suggest_merchant_code(conn, dress, now, rng)


EXAMPLE_MERCHANT = ("Example Store of ours", "Example Store")


async def seed_example(
    conn: Connection, settings: Settings, now: datetime, rng: random.Random
) -> None | SeedInProd:
    """Our example storefront: a merchant of our own with the made-up products, which
    anyone may look at and nobody buys from (docs/design-storefront.md §6). Never
    commits."""
    if settings.environment == Environment.PROD:
        return SeedInProd()
    legal_name, display_name = EXAMPLE_MERCHANT
    for seller in await merchants(conn):
        if seller.legal_name == legal_name:
            return None
    created = await create_merchant(
        conn,
        legal_name,
        display_name,
        CountryCode("VN"),
        DEFAULT_DAILY_VENDOR_ASKS,
        SEEDER,
        now,
        rng,
    )
    await set_ship_from(conn, created.id, SANDBOX_SHIP_FROM, SEEDER, now, rng)
    await _seed_catalog(conn, created.id, now, rng)
    entry = await lock_entry_by_hand(conn, created.id)
    await set_boxes(conn, entry, SANDBOX_BOXES, SEEDER, now, rng)
    codes = [(MerchantSku("SANDBOX-TEE"), HsCode("610910"))]
    for size in DRESS_SIZES:
        codes.append((MerchantSku(f"SANDBOX-DRESS-{size}"), HsCode("620449")))
    for sku, hs_code in codes:
        await classify(conn, created.id, sku, hs_code, SEEDER, now, rng)
    slug = StorefrontSlug("example")
    await make_example(conn, created.id, slug, SEEDER, now, rng)
    return None


async def seed_merchant(
    conn: Connection, settings: Settings, now: datetime, rng: random.Random
) -> NewKey | None | SeedInProd:
    """The sandbox merchant if missing, and a key for it if it has none:
    the new key, to be shown once. Never commits."""
    if settings.environment == Environment.PROD:
        return SeedInProd()
    legal_name, display_name = SANDBOX_MERCHANT
    merchant_id: MerchantId | None = None
    approved = False
    for seller in await merchants(conn):
        if seller.legal_name == legal_name:
            merchant_id = seller.id
            approved = seller.kyb_state == KybState.APPROVED
    if merchant_id is None:
        created = await create_merchant(
            conn,
            legal_name,
            display_name,
            CountryCode("VN"),
            DEFAULT_DAILY_VENDOR_ASKS,
            SEEDER,
            now,
            rng,
        )
        merchant_id = created.id
    if not approved:
        # The sandbox's KYB is at once (docs/design-payments.md §6).
        await set_kyb_state(conn, merchant_id, KybState.APPROVED, SEEDER, now, rng)
    if await ship_from_in_force(conn, merchant_id) is None:
        await set_ship_from(conn, merchant_id, SANDBOX_SHIP_FROM, SEEDER, now, rng)
    classified = await classifications_in_force(conn, merchant_id)
    for sku, hs_code in SANDBOX_SKUS:
        if sku not in classified:
            await classify(conn, merchant_id, sku, hs_code, SEEDER, now, rng)
    if not await products_of(conn, merchant_id):
        await _seed_catalog(conn, merchant_id, now, rng)
    if not await boxes_in_force(conn, merchant_id):
        entry = await lock_entry_by_hand(conn, merchant_id)
        await set_boxes(conn, entry, SANDBOX_BOXES, SEEDER, now, rng)
    if await merchant_has_key(conn, merchant_id):
        return None
    return await create_api_key(
        conn, merchant_id, key_env(settings.environment), now, rng
    )


if __name__ == "__main__":
    sys.exit(asyncio.run(_main()))

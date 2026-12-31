"""Our app at a real platform, registered from the command line
(docs/design-storefront.md §9). Every id and secret is made up."""

import asyncio
import base64
import dataclasses
import random
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime

import msgspec
from joserfc import jwt
from joserfc.jwk import RSAKey
from postgresql_kit.connection import transaction

from mor.config import Environment, Settings, load_settings
from mor.db.connect import Connection, connect
from mor.ids import ShopClientId, ShopDomain, ShopSigningKeyId
from mor.provider_accounts import ProviderAccountKind
from mor.shops import shopify
from mor.shops.__main__ import NameTaken, NoRealApps, add_shopify_app, told_to_platform
from mor.shops.apps import read_app
from mor.shops.records import ShopApp, TokenMode
from mor.shops.signing_keys import new_signing_key, public_jwk


NOW = datetime(2027, 1, 5, 9, 0, tzinfo=UTC)
CLIENT = ShopClientId("client-of-a-test")
SECRET = "client-secret-of-a-test-at-least-32-bytes"


def _settings(database_url: str, environment: Environment) -> Settings:
    settings = load_settings({"DATABASE_URL": database_url})
    return dataclasses.replace(settings, environment=environment)


def _run(database_url: str, body: Callable[[Connection], Awaitable[None]]) -> None:
    async def connected() -> None:
        async with await connect(database_url) as conn, transaction(conn):
            await body(conn)

    asyncio.run(connected())


def test_app_registered_on_the_test_setup_signs_what_its_printed_key_verifies(
    database_url: str, rng: random.Random
) -> None:
    async def body(conn: Connection) -> None:
        settings = _settings(database_url, Environment.TEST)
        added = await add_shopify_app(
            conn, settings, "ours", CLIENT, SECRET, TokenMode.SIGNED_KEY, NOW, rng
        )
        assert isinstance(added, ShopApp)
        app = await read_app(conn, settings.secret_keys, added.id)
        assert app == added
        assert app.kind == ProviderAccountKind.SANDBOX
        assert app.token_mode == TokenMode.SIGNED_KEY
        assert app.client_secret == SECRET
        assert app.signing_key is not None
        shop = ShopDomain("linen.myshopify.com")
        signed = shopify.sign_request(app, shop, NOW, rng)
        public = msgspec.to_builtins(public_jwk(app.signing_key))
        token = jwt.decode(signed.assertion, RSAKey.import_key(public), ["RS256"])
        assert token.claims["iss"] == CLIENT
        assert token.header["kid"] == public["kid"]

    _run(database_url, body)


def test_custom_app_uses_refresh_token_and_has_no_signing_key(
    database_url: str, rng: random.Random
) -> None:
    async def body(conn: Connection) -> None:
        settings = _settings(database_url, Environment.TEST)
        app = await add_shopify_app(
            conn,
            settings,
            "merchant-a",
            CLIENT,
            SECRET,
            TokenMode.REFRESH_TOKEN,
            NOW,
            rng,
        )
        assert isinstance(app, ShopApp)
        assert app.token_mode == TokenMode.REFRESH_TOKEN
        assert app.signing_key is None
        printed = told_to_platform(app, ("203.0.113.10", "2001:db8::/32"))
        assert f"/shops/{app.id}" in printed
        assert "public key" not in printed
        assert "token mode        refresh_token" in printed
        assert "call from         203.0.113.10, 2001:db8::/32" in printed
        assert SECRET not in printed
        without_ips = told_to_platform(app)
        assert "EGRESS_IPS" in without_ips

    _run(database_url, body)


def test_signing_key_is_as_long_as_shopify_asks() -> None:
    key = new_signing_key(ShopSigningKeyId("a-key"))
    modulus = base64.urlsafe_b64decode(public_jwk(key).n + "==")
    assert len(modulus) * 8 >= 3072


def test_what_is_printed_holds_no_secret(database_url: str, rng: random.Random) -> None:
    async def body(conn: Connection) -> None:
        settings = _settings(database_url, Environment.TEST)
        app = await add_shopify_app(
            conn, settings, "ours", CLIENT, SECRET, TokenMode.SIGNED_KEY, NOW, rng
        )
        assert isinstance(app, ShopApp)
        assert app.signing_key is not None
        printed = told_to_platform(app)
        assert f"/shops/{app.id}" in printed
        assert SECRET not in printed
        assert "PRIVATE" not in printed
        private = RSAKey.import_key(app.signing_key.private_pem).as_dict(private=True)
        assert str(private["n"]) in printed
        for part in ("d", "p", "q", "dp", "dq", "qi"):
            assert str(private[part]) not in printed

    _run(database_url, body)


def test_name_in_use_is_refused(database_url: str, rng: random.Random) -> None:
    async def body(conn: Connection) -> None:
        settings = _settings(database_url, Environment.TEST)
        await add_shopify_app(
            conn, settings, "ours", CLIENT, SECRET, TokenMode.REFRESH_TOKEN, NOW, rng
        )
        again = await add_shopify_app(
            conn, settings, "ours", CLIENT, SECRET, TokenMode.REFRESH_TOKEN, NOW, rng
        )
        assert again == NameTaken()

    _run(database_url, body)


def test_dev_has_no_real_app(database_url: str, rng: random.Random) -> None:
    async def body(conn: Connection) -> None:
        settings = _settings(database_url, Environment.DEV)
        added = await add_shopify_app(
            conn, settings, "ours", CLIENT, SECRET, TokenMode.REFRESH_TOKEN, NOW, rng
        )
        assert added == NoRealApps()

    _run(database_url, body)

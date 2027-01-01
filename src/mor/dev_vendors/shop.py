"""The fake shop platform: shops that install our app, their tokens, products and
webhooks (docs/design-storefront.md §2, §9, §10).

A made-up API in three flavours, one per way a real platform gives tokens, with our app
there as a path segment (`A` = /_fake/shop/{flavour}/{app}) and a shop by its address
(`S` = A/{shop}):

    POST S/token                form; 200 {"access_token", "expires_in",
                                "refresh_token"?}, 401 when refused
        `signed`: grant_type=client_credentials, client_id, client_assertion: a JWT
            signed with the app's own key (RS256), taken once by its `jti`
        `rotating`, `strict`: grant_type=token_exchange with the merchant's session as
            subject_token, then refresh_token; client_id and client_secret with both
    GET  S/shop                 {"name", "country", "taxes_included"}
    GET  S/brand                {"logo_url", "color"}, null where it has none
    GET  S/products?after=      {"products": [...], "next", "taxes_included"}: a page of
                                them, by their id, from the one after `after`; "next" is
                                null after the last
    GET  S/products/{product}   one, or 404
    POST S/orders               {"reference", "number", "ships_to", "lines", "keyed"}:
                                200 {"order", "took_stock"}: an order of ours there, of
                                which each line takes its goods or only records; 409
                                when it has too few, 422 for a variant it does not have,
                                and then none is made. `keyed`: a second one with the
                                same reference is the first
    GET  S/orders?reference=    {"orders": [...]}: those not cancelled, the oldest first
    POST S/orders/{order}/cancel {"put_back"}: 204, also when it was cancelled before
        these three with the key of `write-key` in `Shop-Write-Key`; 429 as below
        the four before them with the token in `Shop-Access-Token`; 429 with
        `Retry-After` when asked too often

What the merchant and its shop do, called by the seed, the tests and a person:

    POST A/setup                {"client", "client_secret", "public_key",
                                "webhook_url", "app_url"}: our app as the platform
                                knows it
    GET  S/admin                a page for a person: the shop's admin, with our app in a
                                frame; 409 when it is not installed
    GET  S/admin/products/{product}   the product's own page there
    GET  /_fake/shop/js/admin.js, /_fake/shop/js/bridge.js
                                the admin's script, and the one our app's page loads, as
                                Shopify's App Bridge: it gives each `fetch` a session
                                from the admin around it, and asks once more after a 401
                                with `Shop-Retry-Session: 1`
    POST S/install              {"name", "country"}: again after an uninstall too
    POST S/open                 {"person"}: 200 {"session_token"}: the merchant opens
                                our app; 409 when it is not installed
    POST S/uninstall            {"push"?}: every token given is refused from now on
    POST S/redact               {"push"?}: "shop/redact", which a real platform sends 48
                                hours after an uninstall; 409 while it is installed
    POST S/customers            {"about", "email", "phone", "push"?}: a webhook that
                                names a customer; 409 when it is not installed
    POST S/products             {"product", ..., "pools", "variants", "push"?}: a new
                                product, or the next version of one. A pool is what it
                                counts, {"item", "stock"}, null where it counts none;
                                each variant names its pool's item, alone or with
                                others, of other products too, whose count it then sets:
                                "inventory/update" tells of that beside its own webhook
    POST S/products/{product}/delete  {"push"?}
    POST S/stock                {"variant", "stock", "push"?}: of the pool it draws on,
                                and no new version; null: the shop counts it no more
                                these three also while our app is not installed, which
                                sends us nothing
    POST S/taxes                {"included"}: whether its prices include tax, which no
                                webhook tells; not so at first
    POST S/write-key            200 {"write_key"}: a new key that may write orders, in
                                place of the one before; it goes with an uninstall
    POST S/extension-key        {"key"}: the merchant puts our key into the extension
                                that this shop has, below
    POST S/brand                {"logo_url", "color"}: how it looks, which no webhook
                                tells; neither at first
    POST A/webhooks/release     send the webhooks held or failed, the newest first, so
                                an older one arrives later
    POST /_fake/shop/faults     {"operation", "fault"}: the next such call fails

The shop's own pages, for its buyers, with our extension in the cart
(docs/design-in-shop.md §2). It is the simplest one there can be, and does what each has
to. Forms and pages, as a browser asks for them:

    GET  S/cart                 what the shop has, to fill a cart with
    POST S/cart                 `variant` and `quantity`, repeated: 303 to the cart
    GET  S/carts/{cart}         the cart. One that went to our checkout is empty once
                                that was paid, which the extension asks us
    POST S/carts/{cart}/abroad  `country`, and what the buyer typed in the shop's form
                                (`name`, `email`, ...) if it did: 303 to our checkout,
                                the one the cart has where it still serves, or the cart
                                again with our reason. Without an answer of ours the
                                same request is sent by the next press, with the same id
    GET  S/countries            200 {"countries"}: where the extension would lead a
                                buyer to us, as last heard; asked again after an hour

`push` is how the webhook of a change goes out: once, twice, badly signed, or held
until released. A webhook has one delivery id for good, and is signed with HMAC-SHA256
over its body under the client secret.

A refresh token of `rotating` works until the one given for it is used, so an answer
lost on the way costs nothing. In `strict` only the last one given to a shop works, for
a session or a refresh token alike. An access token lasts an hour, a session a minute.
Its state is its own (schema `fake_vendor`)."""

import hashlib
import hmac
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Literal
from urllib.parse import urlencode, urlsplit

import html_builder
import httpx2
import msgspec
from html_builder import (
    Child,
    a,
    button,
    h1,
    hidden,
    iframe,
    input_,
    label,
    li,
    p,
    script,
    ul,
)
from joserfc import jwt
from joserfc.errors import JoseError
from joserfc.jwk import OctKey, RSAKey
from postgresql_kit.connection import Connect, transaction
from postgresql_kit.rows import fetch_all, fetch_one, has_row, maybe_value, one_value
from starlette.applications import Starlette
from starlette.datastructures import FormData
from starlette.requests import Request
from starlette.responses import RedirectResponse, Response
from starlette.routing import Route

from mor.dev_vendors.answers import error_response, fake_page, json_answer, read_json
from mor.dev_vendors.connection import FakeConnection, new_id
from mor.dev_vendors.hang import Hang
from mor.dev_vendors.webhooks import push_signed


type Flavour = Literal["signed", "rotating", "strict", "static"]
FLAVOURS: tuple[Flavour, ...] = ("signed", "rotating", "strict", "static")
type Operation = Literal["token", "shop", "brand", "products", "orders"]
type Fault = Literal["fail_500", "timeout_after_work", "rate_limited"]
type PushHow = Literal["once", "twice", "bad_signature", "held"]

ACCESS_LASTS = timedelta(hours=1)
SESSION_LASTS = timedelta(minutes=1)
# So few that a handful of products makes several pages.
PRODUCTS_PER_PAGE = 2
RETRY_AFTER = timedelta(seconds=30)


class SetupBody(msgspec.Struct, frozen=True, forbid_unknown_fields=True, kw_only=True):
    client: str
    client_secret: str
    public_key: str | None
    webhook_url: str
    app_url: str


class InstallBody(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    name: str
    country: str
    media_origin: str | None = None


class OpenBody(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    person: str


class PushBody(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    push: PushHow = "once"


class CustomerBody(
    msgspec.Struct, frozen=True, forbid_unknown_fields=True, kw_only=True
):
    about: Literal["customers/data_request", "customers/redact"]
    email: str
    phone: str
    push: PushHow = "once"


class Pool(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    item: str
    stock: int | None


class Variant(msgspec.Struct, frozen=True, forbid_unknown_fields=True, kw_only=True):
    variant: str
    option_values: list[str]
    sku: str | None
    price_minor: int
    currency: str
    weight_g: int | None
    item: str  # its pool's
    origin_country: str | None = None
    hs_code: str | None = None


class ProductBody(
    msgspec.Struct, frozen=True, forbid_unknown_fields=True, kw_only=True
):
    product: str
    title: str
    description: str
    product_type: str
    active: bool
    pools: list[Pool]
    variants: list[Variant]
    locale: str = "en"
    option_names: list[str] = []
    image_urls: list[str] = []
    push: PushHow = "once"


class StockBody(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    variant: str
    stock: int | None
    push: PushHow = "once"


class TaxesBody(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    included: bool


class Brand(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """As the merchant sets it, and as our app reads it."""

    logo_url: str | None
    color: str | None


class FaultBody(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    operation: Operation
    fault: Fault


class OrderLine(msgspec.Struct, frozen=True, forbid_unknown_fields=True, kw_only=True):
    variant: str
    name: str
    quantity: int
    price_minor: int
    currency: str
    takes_stock: bool


class ShipsTo(msgspec.Struct, frozen=True, forbid_unknown_fields=True, kw_only=True):
    name: str
    line1: str
    line2: str | None
    city: str
    region: str | None
    postcode: str | None
    country: str


class OrderBody(msgspec.Struct, frozen=True, forbid_unknown_fields=True, kw_only=True):
    """No buyer's email or phone: the platform would refuse them."""

    reference: str
    number: str
    ships_to: ShipsTo
    lines: list[OrderLine]
    keyed: bool


class CancelOrderBody(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    put_back: bool


class OrderAnswer(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    order: str
    took_stock: bool


class OrdersAnswer(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    orders: list[OrderAnswer]


class WriteKeyAnswer(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    write_key: str


class SessionAnswer(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    session_token: str


class TokenAnswer(
    msgspec.Struct, frozen=True, forbid_unknown_fields=True, omit_defaults=True
):
    access_token: str
    expires_in: int
    refresh_token: str | None = None


class StaticTokenAnswer(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    access_token: str


class ShopAnswer(
    msgspec.Struct,
    frozen=True,
    forbid_unknown_fields=True,
    kw_only=True,
    omit_defaults=True,
):
    name: str
    country: str
    taxes_included: bool
    media_origin: str | None = None


class Product(msgspec.Struct, frozen=True, forbid_unknown_fields=True, kw_only=True):
    product: str
    version: int
    title: str
    description: str
    product_type: str
    active: bool
    locale: str
    option_names: list[str]
    image_urls: list[str]
    pools: list[Pool]
    variants: list[Variant]


class ProductsAnswer(
    msgspec.Struct,
    frozen=True,
    forbid_unknown_fields=True,
    kw_only=True,
    omit_defaults=True,
):
    products: list[Product]
    next: str | None
    taxes_included: bool
    media_origin: str | None = None


class PushedAnswer(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    delivered: int


class ShopNews(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """A webhook's body: thin, so what changed is read from the API."""

    shop: str


class CustomerNews(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    shop: str
    email: str
    phone: str


class ProductNews(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    product: str
    version: int


class DeletedNews(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    product: str


class StockNews(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """Names the item and not its variant, as Shopify's does."""

    item: str
    stock: int | None


@dataclass(frozen=True, kw_only=True)
class _App:
    """Our app as the platform knows it."""

    client: str
    client_secret: str
    public_key: str | None
    webhook_url: str
    app_url: str | None  # None: registered before the fake knew it


@dataclass(frozen=True, kw_only=True)
class _Shop:
    name: str
    country: str
    installed: bool
    install: int
    taxes_included: bool
    logo_url: str | None
    color: str | None
    media_origin: str | None


@dataclass(frozen=True)
class _At:
    """Which app, and in which shop, a request is about."""

    flavour: Flavour
    app: str
    shop: str


def _flavour(request: Request) -> Flavour | None:
    for flavour in FLAVOURS:
        if request.path_params["flavour"] == flavour:
            return flavour
    return None


def _at(request: Request) -> _At | None:
    flavour = _flavour(request)
    if flavour is None:
        return None
    return _At(flavour, request.path_params["app"], request.path_params["shop"])


async def _read_app(conn: FakeConnection, flavour: Flavour, app: str) -> _App | None:
    return await fetch_one(
        conn,
        """
        SELECT client, client_secret, public_key, webhook_url, app_url
        FROM shop_fake_app
        WHERE flavour = %(flavour)s AND app = %(app)s
        """,
        {"flavour": flavour, "app": app},
        _App,
    )


async def _lock_shop(conn: FakeConnection, at: _At) -> _Shop | None:
    """The shop's row lock: the platform takes one call about a shop at a time."""
    return await fetch_one(
        conn,
        """
        SELECT name, country, installed, install, taxes_included, logo_url, color,
               media_origin
        FROM shop_fake_shop
        WHERE flavour = %(flavour)s AND app = %(app)s AND shop = %(shop)s
        FOR UPDATE
        """,
        {"flavour": at.flavour, "app": at.app, "shop": at.shop},
        _Shop,
    )


async def _take_fault(conn: FakeConnection, operation: Operation) -> Fault | None:
    taken = await maybe_value(
        conn,
        """
        DELETE FROM shop_fake_fault
        WHERE seq = (
            SELECT min(seq) FROM shop_fake_fault WHERE operation = %(operation)s
        )
        RETURNING fault::text
        """,
        {"operation": operation},
        str,
    )
    return msgspec.convert(taken, Fault | None)


# --- what the merchant and its shop do -----------------------------------------------


async def handle_setup(
    request: Request, database_url: str, open_connection: Connect
) -> Response:
    flavour = _flavour(request)
    if flavour is None:
        return error_response(404, "unknown_flavour")
    asked = await read_json(request, SetupBody)
    if asked is None:
        return error_response(400, "invalid_body")
    if (asked.public_key is not None) != (flavour == "signed"):
        return error_response(400, "public_key")
    async with await open_connection(database_url) as conn, transaction(conn):
        await conn.execute(
            """
            INSERT INTO shop_fake_app
              (flavour, app, client, client_secret, public_key, webhook_url,
               app_url)
            VALUES (%(flavour)s, %(app)s, %(client)s, %(client_secret)s,
                %(public_key)s, %(webhook_url)s, %(app_url)s)
            ON CONFLICT (flavour, app) DO UPDATE
            SET client = EXCLUDED.client, client_secret = EXCLUDED.client_secret,
                public_key = EXCLUDED.public_key, webhook_url = EXCLUDED.webhook_url,
                app_url = EXCLUDED.app_url
            """,
            {
                "flavour": flavour,
                "app": request.path_params["app"],
                "client": asked.client,
                "client_secret": asked.client_secret,
                "public_key": asked.public_key,
                "webhook_url": asked.webhook_url,
                "app_url": asked.app_url,
            },
        )
    return Response(status_code=204)


async def handle_install(
    request: Request, database_url: str, open_connection: Connect
) -> Response:
    """Installing what is installed changes nothing."""
    at = _at(request)
    if at is None:
        return error_response(404, "unknown_flavour")
    asked = await read_json(request, InstallBody)
    if asked is None:
        return error_response(400, "invalid_body")
    async with await open_connection(database_url) as conn, transaction(conn):
        if await _read_app(conn, at.flavour, at.app) is None:
            return error_response(404, "unknown_app")
        await conn.execute(
            """
            INSERT INTO shop_fake_shop AS s
              (flavour, app, shop, name, country, installed, install, taxes_included,
               media_origin)
            VALUES (%(flavour)s, %(app)s, %(shop)s, %(name)s, %(country)s, true, 1,
                false, %(media_origin)s)
            ON CONFLICT (flavour, app, shop) DO UPDATE
            SET installed = true, install = s.install + 1,
                media_origin = EXCLUDED.media_origin
            WHERE NOT s.installed
            """,
            {
                "flavour": at.flavour,
                "app": at.app,
                "shop": at.shop,
                "name": asked.name,
                "country": asked.country,
                "media_origin": asked.media_origin,
            },
        )
        if at.flavour == "static":
            shop = await _lock_shop(conn, at)
            assert shop is not None, "inserted just above"
            existing = await maybe_value(
                conn,
                """
                SELECT token FROM shop_fake_access
                WHERE flavour = %(flavour)s AND app = %(app)s AND shop = %(shop)s
                  AND install = %(install)s
                ORDER BY token
                LIMIT 1
                """,
                {
                    "flavour": at.flavour,
                    "app": at.app,
                    "shop": at.shop,
                    "install": shop.install,
                },
                str,
            )
            if existing is None:
                existing = await new_id(conn, "stk_")
                await conn.execute(
                    """
                    INSERT INTO shop_fake_access
                      (token, flavour, app, shop, install, ends_at)
                    VALUES
                      (%(token)s, %(flavour)s, %(app)s, %(shop)s, %(install)s, NULL)
                    """,
                    {
                        "token": existing,
                        "flavour": at.flavour,
                        "app": at.app,
                        "shop": at.shop,
                        "install": shop.install,
                    },
                )
            return json_answer(StaticTokenAnswer(existing))
    return Response(status_code=204)


async def handle_open(
    request: Request,
    database_url: str,
    open_connection: Connect,
    clock: Callable[[], datetime],
) -> Response:
    at = _at(request)
    if at is None:
        return error_response(404, "unknown_flavour")
    if at.flavour == "static":
        return error_response(409, "no_sessions")
    asked = await read_json(request, OpenBody)
    if asked is None:
        return error_response(400, "invalid_body")
    async with await open_connection(database_url) as conn, transaction(conn):
        app = await _read_app(conn, at.flavour, at.app)
        shop = await _lock_shop(conn, at)
    if app is None or shop is None or not shop.installed:
        return error_response(409, "not_installed")
    now = int(clock().timestamp())
    session = jwt.encode(
        {"alg": "HS256"},
        {
            "aud": app.client,
            "dest": at.shop,
            "sub": asked.person,
            "nbf": now,
            "exp": now + int(SESSION_LASTS.total_seconds()),
        },
        OctKey.import_key(app.client_secret),
        algorithms=["HS256"],
    )
    return json_answer(SessionAnswer(session))


# --- the shop's admin, for a person --------------------------------------------------

# Built from ts/ by `npx tsc`.
SCRIPTS = Path(__file__).resolve().parents[3] / "static/js"


def _admin_page(status: int, name: str, *content: Child) -> Response:
    return fake_page(f"{name} · Fake shop admin", *content, status=status)


async def handle_admin(
    request: Request, database_url: str, open_connection: Connect
) -> Response:
    """Our app in a frame, opened on the shop's name alone, as a real admin does: who
    the person is only the session says, which the admin's script asks for."""
    at = _at(request)
    if at is None:
        return error_response(404, "unknown_flavour")
    async with await open_connection(database_url) as conn, transaction(conn):
        app = await _read_app(conn, at.flavour, at.app)
        shop = await _lock_shop(conn, at)
    if app is None or app.app_url is None or shop is None or not shop.installed:
        return error_response(409, "not_installed")
    asked = dict(request.query_params) | {"shop": at.shop}
    return _admin_page(
        200,
        shop.name,
        h1({}, f"{shop.name}: the shop's admin"),
        iframe(
            {
                "id": "app",
                "title": "The app",
                "width": "100%",
                "height": "900",
                "src": f"{app.app_url}?{urlencode(asked)}",
                "data-open": f"/_fake/shop/{at.flavour}/{at.app}/{at.shop}/open",
            }
        ),
        script({"src": "/_fake/shop/js/admin.js"}),
    )


async def handle_admin_product(
    request: Request, database_url: str, open_connection: Connect
) -> Response:
    at = _at(request)
    if at is None:
        return error_response(404, "unknown_flavour")
    async with await open_connection(database_url) as conn, transaction(conn):
        products = await _products(conn, at)
    for product in products:
        if product.product == request.path_params["product"]:
            return _admin_page(
                200,
                product.title,
                h1({}, product.title),
                p({}, f"{len(product.variants)} variants, as the shop has it."),
                p({}, a({"href": "../../admin"}, "Back to the app")),
            )
    return error_response(404, "unknown_product")


def _script(name: str) -> Response:
    return Response((SCRIPTS / name).read_bytes(), media_type="text/javascript")


# --- webhooks ------------------------------------------------------------------------


@dataclass(frozen=True, kw_only=True)
class _Webhook:
    seq: int
    shop: str
    about: str
    body: str


async def _hold(
    conn: FakeConnection, at: _At, about: str, news: msgspec.Struct
) -> _Webhook:
    """A webhook of a change, in the change's own transaction, not sent yet."""
    written = msgspec.json.encode(news).decode()
    seq = await one_value(
        conn,
        """
        INSERT INTO shop_fake_webhook (flavour, app, shop, about, body, push)
        VALUES (%(flavour)s, %(app)s, %(shop)s, %(about)s, %(body)s, 'held')
        RETURNING seq
        """,
        {
            "flavour": at.flavour,
            "app": at.app,
            "shop": at.shop,
            "about": about,
            "body": written,
        },
        int,
    )
    return _Webhook(seq=seq, shop=at.shop, about=about, body=written)


async def _push(
    conn: FakeConnection,
    app: _App,
    webhook: _Webhook,
    how: PushHow,
    outgoing: httpx2.AsyncClient,
) -> bool:
    """Send it, with the change it tells of committed. True if it was taken."""
    if how == "held":
        return False
    delivered = await push_signed(
        outgoing,
        app.webhook_url,
        app.client_secret,
        webhook.body.encode(),
        how,
        "Shop-Signature",
        {
            "Shop-Domain": webhook.shop,
            "Shop-Topic": webhook.about,
            "Shop-Delivery-Id": f"dlv_{webhook.seq:012d}",
        },
    )
    async with transaction(conn):
        await conn.execute(
            "UPDATE shop_fake_webhook SET push = %(push)s WHERE seq = %(seq)s",
            {"push": "delivered" if delivered else "failed", "seq": webhook.seq},
        )
    return delivered


async def handle_release(
    request: Request,
    database_url: str,
    open_connection: Connect,
    outgoing: httpx2.AsyncClient,
) -> Response:
    flavour = _flavour(request)
    if flavour is None:
        return error_response(404, "unknown_flavour")
    delivered = 0
    async with await open_connection(database_url) as conn:
        app = await _read_app(conn, flavour, request.path_params["app"])
        if app is None:
            return error_response(404, "unknown_app")
        waiting = await fetch_all(
            conn,
            """
            SELECT seq, shop, about, body FROM shop_fake_webhook
            WHERE flavour = %(flavour)s AND app = %(app)s AND push <> 'delivered'
            ORDER BY seq DESC
            """,
            {"flavour": flavour, "app": request.path_params["app"]},
            _Webhook,
        )
        for webhook in waiting:
            if await _push(conn, app, webhook, "once", outgoing):
                delivered += 1
    return json_answer(PushedAnswer(delivered))


async def handle_uninstall(
    request: Request,
    database_url: str,
    open_connection: Connect,
    outgoing: httpx2.AsyncClient,
) -> Response:
    at = _at(request)
    if at is None:
        return error_response(404, "unknown_flavour")
    asked = await read_json(request, PushBody)
    if asked is None:
        return error_response(400, "invalid_body")
    async with await open_connection(database_url) as conn:
        async with transaction(conn):
            app = await _read_app(conn, at.flavour, at.app)
            shop = await _lock_shop(conn, at)
            if app is None or shop is None or not shop.installed:
                return error_response(409, "not_installed")
            await conn.execute(
                """
                UPDATE shop_fake_shop SET installed = false, write_key = NULL
                WHERE flavour = %(flavour)s AND app = %(app)s AND shop = %(shop)s
                """,
                {"flavour": at.flavour, "app": at.app, "shop": at.shop},
            )
            if at.flavour == "static":
                return Response(status_code=204)
            webhook = await _hold(conn, at, "app/uninstalled", ShopNews(at.shop))
        await _push(conn, app, webhook, asked.push, outgoing)
    return Response(status_code=204)


async def handle_redact(
    request: Request,
    database_url: str,
    open_connection: Connect,
    outgoing: httpx2.AsyncClient,
) -> Response:
    at = _at(request)
    if at is None:
        return error_response(404, "unknown_flavour")
    asked = await read_json(request, PushBody)
    if asked is None:
        return error_response(400, "invalid_body")
    async with await open_connection(database_url) as conn:
        async with transaction(conn):
            app = await _read_app(conn, at.flavour, at.app)
            shop = await _lock_shop(conn, at)
            if app is None or shop is None or shop.installed:
                return error_response(409, "not_uninstalled")
            webhook = await _hold(conn, at, "shop/redact", ShopNews(at.shop))
        await _push(conn, app, webhook, asked.push, outgoing)
    return Response(status_code=204)


async def handle_customers(
    request: Request,
    database_url: str,
    open_connection: Connect,
    outgoing: httpx2.AsyncClient,
) -> Response:
    at = _at(request)
    if at is None:
        return error_response(404, "unknown_flavour")
    asked = await read_json(request, CustomerBody)
    if asked is None:
        return error_response(400, "invalid_body")
    async with await open_connection(database_url) as conn:
        async with transaction(conn):
            app = await _read_app(conn, at.flavour, at.app)
            shop = await _lock_shop(conn, at)
            if app is None or shop is None or not shop.installed:
                return error_response(409, "not_installed")
            news = CustomerNews(at.shop, asked.email, asked.phone)
            webhook = await _hold(conn, at, asked.about, news)
        await _push(conn, app, webhook, asked.push, outgoing)
    return Response(status_code=204)


# --- products and stock --------------------------------------------------------------


async def handle_put_product(
    request: Request,
    database_url: str,
    open_connection: Connect,
    outgoing: httpx2.AsyncClient,
) -> Response:
    at = _at(request)
    if at is None:
        return error_response(404, "unknown_flavour")
    asked = await read_json(request, ProductBody)
    if asked is None:
        return error_response(400, "invalid_body")
    items = {pool.item for pool in asked.pools}
    if any(variant.item not in items for variant in asked.variants):
        return error_response(400, "unknown_item")
    async with await open_connection(database_url) as conn:
        async with transaction(conn):
            app = await _read_app(conn, at.flavour, at.app)
            shop = await _lock_shop(conn, at)
            if app is None or shop is None:
                return error_response(404, "unknown_shop")
            version = await one_value(
                conn,
                """
                INSERT INTO shop_fake_product AS p
                  (flavour, app, shop, product, version, title, description,
                   product_type, active, locale, option_names, image_urls)
                VALUES (%(flavour)s, %(app)s, %(shop)s, %(product)s, 1, %(title)s,
                    %(description)s, %(product_type)s, %(active)s, %(locale)s,
                    %(option_names)s, %(image_urls)s)
                ON CONFLICT (flavour, app, shop, product) DO UPDATE
                SET version = p.version + 1, title = EXCLUDED.title,
                    description = EXCLUDED.description,
                    product_type = EXCLUDED.product_type, active = EXCLUDED.active,
                    locale = EXCLUDED.locale,
                    option_names = EXCLUDED.option_names,
                    image_urls = EXCLUDED.image_urls
                RETURNING version
                """,
                {
                    "flavour": at.flavour,
                    "app": at.app,
                    "shop": at.shop,
                    "product": asked.product,
                    "title": asked.title,
                    "description": asked.description,
                    "product_type": asked.product_type,
                    "active": asked.active,
                    "locale": asked.locale,
                    "option_names": asked.option_names,
                    "image_urls": asked.image_urls,
                },
                int,
            )
            await _remove_variants(conn, at, asked.product)
            recounted = await _set_pools(conn, at, asked.pools)
            await _add_variants(conn, at, asked)
            await _remove_idle_pools(conn, at)
            if not shop.installed or at.flavour == "static":
                return Response(status_code=204)
            about = "products/create" if version == 1 else "products/update"
            news = ProductNews(asked.product, version)
            webhooks = [await _hold(conn, at, about, news)]
            for each in recounted:
                webhooks.append(await _hold(conn, at, "inventory/update", each))
        for webhook in webhooks:
            await _push(conn, app, webhook, asked.push, outgoing)
    return Response(status_code=204)


async def handle_delete_product(
    request: Request,
    database_url: str,
    open_connection: Connect,
    outgoing: httpx2.AsyncClient,
) -> Response:
    at = _at(request)
    if at is None:
        return error_response(404, "unknown_flavour")
    asked = await read_json(request, PushBody)
    if asked is None:
        return error_response(400, "invalid_body")
    product = request.path_params["product"]
    async with await open_connection(database_url) as conn:
        async with transaction(conn):
            app = await _read_app(conn, at.flavour, at.app)
            shop = await _lock_shop(conn, at)
            if app is None or shop is None:
                return error_response(404, "unknown_shop")
            await _remove_variants(conn, at, product)
            await _remove_idle_pools(conn, at)
            deleted = await has_row(
                conn,
                """
                DELETE FROM shop_fake_product
                WHERE flavour = %(flavour)s AND app = %(app)s AND shop = %(shop)s
                  AND product = %(product)s
                RETURNING product
                """,
                {
                    "flavour": at.flavour,
                    "app": at.app,
                    "shop": at.shop,
                    "product": product,
                },
            )
            if not deleted:
                return error_response(404, "unknown_product")
            if not shop.installed or at.flavour == "static":
                return Response(status_code=204)
            news = DeletedNews(product)
            webhook = await _hold(conn, at, "products/delete", news)
        await _push(conn, app, webhook, asked.push, outgoing)
    return Response(status_code=204)


async def _remove_variants(conn: FakeConnection, at: _At, product: str) -> None:
    await conn.execute(
        """
        WITH old AS (
          SELECT flavour, app, shop, variant FROM shop_fake_variant
          WHERE flavour = %(flavour)s AND app = %(app)s AND shop = %(shop)s
            AND product = %(product)s
          ORDER BY flavour, app, shop, variant FOR UPDATE
        )
        DELETE FROM shop_fake_variant v USING old
        WHERE v.flavour = old.flavour AND v.app = old.app AND v.shop = old.shop
          AND v.variant = old.variant
        """,
        {
            "flavour": at.flavour,
            "app": at.app,
            "shop": at.shop,
            "product": product,
        },
    )


async def _set_pools(
    conn: FakeConnection, at: _At, pools: list[Pool]
) -> list[StockNews]:
    """With the product's own variants gone: news of each count that changed under a
    variant of another product."""
    recounted: list[StockNews] = []
    for pool in pools:
        named = {
            "flavour": at.flavour,
            "app": at.app,
            "shop": at.shop,
            "item": pool.item,
            "stock": pool.stock,
        }
        changes = await has_row(
            conn,
            """
            SELECT 1 FROM shop_fake_pool p
            WHERE p.flavour = %(flavour)s AND p.app = %(app)s AND p.shop = %(shop)s
              AND p.item = %(item)s AND p.stock IS DISTINCT FROM %(stock)s::integer
              AND EXISTS (
                SELECT 1 FROM shop_fake_variant v
                WHERE v.flavour = p.flavour AND v.app = p.app AND v.shop = p.shop
                  AND v.item = p.item
              )
            """,
            named,
        )
        if changes:
            recounted.append(StockNews(pool.item, pool.stock))
        await conn.execute(
            """
            INSERT INTO shop_fake_pool (flavour, app, shop, item, stock)
            VALUES (%(flavour)s, %(app)s, %(shop)s, %(item)s, %(stock)s)
            ON CONFLICT (flavour, app, shop, item) DO UPDATE
            SET stock = EXCLUDED.stock
            """,
            named,
        )
    return recounted


async def _remove_idle_pools(conn: FakeConnection, at: _At) -> None:
    """Those that no variant draws on any more."""
    await conn.execute(
        """
        WITH idle AS (
          SELECT p.flavour, p.app, p.shop, p.item FROM shop_fake_pool p
          WHERE p.flavour = %(flavour)s AND p.app = %(app)s AND p.shop = %(shop)s
            AND NOT EXISTS (
              SELECT 1 FROM shop_fake_variant v
              WHERE v.flavour = p.flavour AND v.app = p.app AND v.shop = p.shop
                AND v.item = p.item
            )
          ORDER BY p.flavour, p.app, p.shop, p.item FOR UPDATE
        )
        DELETE FROM shop_fake_pool p USING idle
        WHERE p.flavour = idle.flavour AND p.app = idle.app AND p.shop = idle.shop
          AND p.item = idle.item
        """,
        {"flavour": at.flavour, "app": at.app, "shop": at.shop},
    )


async def _add_variants(conn: FakeConnection, at: _At, asked: ProductBody) -> None:
    for position, variant in enumerate(asked.variants):
        await conn.execute(
            """
            INSERT INTO shop_fake_variant
              (flavour, app, shop, product, variant, position, option_values, sku,
               price_minor, currency, weight_g, item, origin_country, hs_code)
            VALUES (%(flavour)s, %(app)s, %(shop)s, %(product)s, %(variant)s,
                %(position)s, %(option_values)s, %(sku)s, %(price_minor)s,
                %(currency)s, %(weight_g)s, %(item)s, %(origin_country)s,
                %(hs_code)s)
            """,
            {
                "flavour": at.flavour,
                "app": at.app,
                "shop": at.shop,
                "product": asked.product,
                "variant": variant.variant,
                "position": position,
                "option_values": variant.option_values,
                "sku": variant.sku,
                "price_minor": variant.price_minor,
                "currency": variant.currency,
                "weight_g": variant.weight_g,
                "item": variant.item,
                "origin_country": variant.origin_country,
                "hs_code": variant.hs_code,
            },
        )


async def handle_stock(
    request: Request,
    database_url: str,
    open_connection: Connect,
    outgoing: httpx2.AsyncClient,
) -> Response:
    at = _at(request)
    if at is None:
        return error_response(404, "unknown_flavour")
    asked = await read_json(request, StockBody)
    if asked is None:
        return error_response(400, "invalid_body")
    async with await open_connection(database_url) as conn:
        async with transaction(conn):
            app = await _read_app(conn, at.flavour, at.app)
            shop = await _lock_shop(conn, at)
            if app is None or shop is None:
                return error_response(404, "unknown_shop")
            item = await maybe_value(
                conn,
                """
                UPDATE shop_fake_pool SET stock = %(stock)s
                WHERE flavour = %(flavour)s AND app = %(app)s AND shop = %(shop)s
                  AND item = (
                    SELECT item FROM shop_fake_variant
                    WHERE flavour = %(flavour)s AND app = %(app)s AND shop = %(shop)s
                      AND variant = %(variant)s
                  )
                RETURNING item
                """,
                {
                    "stock": asked.stock,
                    "flavour": at.flavour,
                    "app": at.app,
                    "shop": at.shop,
                    "variant": asked.variant,
                },
                str,
            )
            if item is None:
                return error_response(404, "unknown_variant")
            if not shop.installed or at.flavour == "static":
                return Response(status_code=204)
            news = StockNews(item, asked.stock)
            webhook = await _hold(conn, at, "inventory/update", news)
        await _push(conn, app, webhook, asked.push, outgoing)
    return Response(status_code=204)


async def handle_taxes(
    request: Request, database_url: str, open_connection: Connect
) -> Response:
    at = _at(request)
    if at is None:
        return error_response(404, "unknown_flavour")
    asked = await read_json(request, TaxesBody)
    if asked is None:
        return error_response(400, "invalid_body")
    async with await open_connection(database_url) as conn, transaction(conn):
        if await _lock_shop(conn, at) is None:
            return error_response(404, "unknown_shop")
        await conn.execute(
            """
            UPDATE shop_fake_shop SET taxes_included = %(included)s
            WHERE flavour = %(flavour)s AND app = %(app)s AND shop = %(shop)s
            """,
            {
                "included": asked.included,
                "flavour": at.flavour,
                "app": at.app,
                "shop": at.shop,
            },
        )
    return Response(status_code=204)


async def handle_set_brand(
    request: Request, database_url: str, open_connection: Connect
) -> Response:
    at = _at(request)
    if at is None:
        return error_response(404, "unknown_flavour")
    asked = await read_json(request, Brand)
    if asked is None:
        return error_response(400, "invalid_body")
    async with await open_connection(database_url) as conn, transaction(conn):
        if await _lock_shop(conn, at) is None:
            return error_response(404, "unknown_shop")
        await conn.execute(
            """
            UPDATE shop_fake_shop SET logo_url = %(logo_url)s, color = %(color)s
            WHERE flavour = %(flavour)s AND app = %(app)s AND shop = %(shop)s
            """,
            {
                "logo_url": asked.logo_url,
                "color": asked.color,
                "flavour": at.flavour,
                "app": at.app,
                "shop": at.shop,
            },
        )
    return Response(status_code=204)


# --- the platform's API --------------------------------------------------------------


# --- our extension in the shop's cart ------------------------------------------------


class ExtensionKeyBody(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    key: str


class CartLine(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    variant: str
    quantity: int


class TypedDetails(
    msgspec.Struct,
    frozen=True,
    forbid_unknown_fields=True,
    kw_only=True,
    omit_defaults=True,
):
    """What the buyer typed in the shop's own form."""

    name: str = ""
    email: str = ""
    phone: str = ""
    line1: str = ""
    line2: str = ""
    city: str = ""
    region: str = ""
    postcode: str = ""


class KeptCountries(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    countries: list[str]


class CheckoutAsk(
    msgspec.Struct,
    frozen=True,
    forbid_unknown_fields=True,
    kw_only=True,
    omit_defaults=True,
):
    """What the extension sends us."""

    request: str
    lines: list[CartLine]
    country: str
    cart_url: str
    details: TypedDetails | None = None


class CheckoutAnswer(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    checkout: str
    address: str


class StandingAnswer(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    state: str


class LineRefusal(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    variant: str
    error: str
    message: str


class RefusalAnswer(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    error: str
    message: str
    lines: tuple[LineRefusal, ...] = ()


NO_ANSWER = "We cannot reach the checkout for buyers abroad. Please try again."


@dataclass(frozen=True, kw_only=True)
class _Cart:
    token: str
    lines: str
    request: str | None
    asked: str | None
    checkout: str | None
    checkout_address: str | None
    checkout_lines: str | None


@dataclass(frozen=True)
class _Extension:
    """`key` is None until the merchant put one in."""

    key: str | None
    app_url: str | None


async def handle_extension_key(
    request: Request, database_url: str, open_connection: Connect
) -> Response:
    at = _at(request)
    if at is None:
        return error_response(404, "unknown_flavour")
    asked = await read_json(request, ExtensionKeyBody)
    if asked is None:
        return error_response(400, "invalid_body")
    async with await open_connection(database_url) as conn, transaction(conn):
        if await _lock_shop(conn, at) is None:
            return error_response(404, "unknown_shop")
        await conn.execute(
            """
            UPDATE shop_fake_shop
            SET extension_key = %(key)s, countries = '[]', countries_ask_at = NULL
            WHERE flavour = %(flavour)s AND app = %(app)s AND shop = %(shop)s
            """,
            {"key": asked.key, "flavour": at.flavour, "app": at.app, "shop": at.shop},
        )
    return Response(status_code=204)


async def _extension(conn: FakeConnection, at: _At) -> _Extension:
    found = await fetch_one(
        conn,
        """
        SELECT s.extension_key AS key, a.app_url
        FROM shop_fake_shop s
        JOIN shop_fake_app a ON a.flavour = s.flavour AND a.app = s.app
        WHERE s.flavour = %(flavour)s AND s.app = %(app)s AND s.shop = %(shop)s
        """,
        {"flavour": at.flavour, "app": at.app, "shop": at.shop},
        _Extension,
    )
    return _Extension(None, None) if found is None else found


async def _lock_cart(conn: FakeConnection, at: _At, token: str) -> _Cart | None:
    return await fetch_one(
        conn,
        """
        SELECT id AS token, lines, request, asked, checkout, checkout_address,
               checkout_lines
        FROM shop_fake_cart
        WHERE id = %(id)s AND flavour = %(flavour)s AND app = %(app)s
          AND shop = %(shop)s
        FOR UPDATE
        """,
        {"id": token, "flavour": at.flavour, "app": at.app, "shop": at.shop},
        _Cart,
    )


async def _ask_us(
    extension: _Extension,
    method: str,
    path: str,
    sent: bytes,
    outgoing: httpx2.AsyncClient,
) -> httpx2.Response | None:
    """Signed with the part of the key after its point; the part before says which shop
    this is. None: there is no key, or no answer came."""
    if extension.key is None or extension.app_url is None:
        return None
    shop, _, secret = extension.key.partition(".")
    signed = f"{method}\n{path}\n".encode() + sent
    ours = urlsplit(extension.app_url)
    try:
        return await outgoing.request(
            method,
            f"{ours.scheme}://{ours.netloc}{path}",
            content=sent,
            headers={
                "BorderTabby-Shop": shop,
                "BorderTabby-Signature": hmac.new(
                    secret.encode(), signed, hashlib.sha256
                ).hexdigest(),
                "Content-Type": "application/json",
            },
        )
    except httpx2.TransportError:
        return None


def _cart_page(
    cart_path: str,
    lines: list[CartLine],
    status: int,
    said: str,
    refused: RefusalAnswer | None,
) -> Response:
    why: dict[str, str] = {}
    if refused is not None:
        said = refused.message
        for line in refused.lines:
            why[line.variant] = line.message
    shown: list[Child] = []
    for line in lines:
        reason = why.get(line.variant)
        shown.append(
            li({}, f"{line.quantity} × {line.variant}", f": {reason}" if reason else "")
        )
    buying: Child = None
    if lines:
        buying = html_builder.form(
            {"method": "post", "action": f"{cart_path}/abroad"},
            p(
                {},
                "Buying from abroad? You pay at another checkout. The price there has"
                " its fees in it, and shipping, duties and taxes come on top. Coupons"
                " and gift cards of this shop do not count there.",
            ),
            label(
                {},
                "Your country, in two letters ",
                input_({"type": "text", "name": "country", "maxlength": 2}),
            ),
            button({"type": "submit"}, "Buy from abroad"),
        )
    return _admin_page(
        status,
        "Cart",
        h1({}, "Your cart"),
        p({"role": "alert"}, said),
        ul({}, shown) if lines else p({}, "It is empty."),
        buying,
        p({}, a({"href": f"{cart_path}/../../cart"}, "Fill another cart")),
    )


async def handle_shelves(
    request: Request, database_url: str, open_connection: Connect
) -> Response:
    at = _at(request)
    if at is None:
        return error_response(404, "unknown_flavour")
    async with await open_connection(database_url) as conn, transaction(conn):
        products = await _products(conn, at)
    fields: list[Child] = []
    for product in products:
        for variant in product.variants:
            fields.append(
                p(
                    {},
                    label(
                        {},
                        f"{product.title}, {variant.variant} ",
                        input_(
                            {
                                "type": "number",
                                "name": "quantity",
                                "min": "0",
                                "value": "0",
                            }
                        ),
                    ),
                    hidden("variant", variant.variant),
                )
            )
    return _admin_page(
        200,
        "Shop",
        h1({}, "The shop"),
        html_builder.form(
            {"method": "post", "action": "cart"},
            fields,
            button({"type": "submit"}, "To the cart"),
        ),
    )


async def handle_fill_cart(
    request: Request, database_url: str, open_connection: Connect
) -> Response:
    at = _at(request)
    if at is None:
        return error_response(404, "unknown_flavour")
    async with request.form() as sent:
        variants = [str(each) for each in sent.getlist("variant")]
        quantities = [str(each) for each in sent.getlist("quantity")]
    if len(variants) != len(quantities):
        return error_response(400, "invalid_form")
    lines: list[CartLine] = []
    for variant, quantity in zip(variants, quantities, strict=True):
        if not (quantity.isascii() and quantity.isdigit()):
            return error_response(400, "invalid_form")
        if int(quantity) > 0:
            lines.append(CartLine(variant, int(quantity)))
    async with await open_connection(database_url) as conn, transaction(conn):
        if await _lock_shop(conn, at) is None:
            return error_response(404, "unknown_shop")
        token = await new_id(conn, "cart_")
        await conn.execute(
            """
            INSERT INTO shop_fake_cart (id, flavour, app, shop, lines)
            VALUES (%(id)s, %(flavour)s, %(app)s, %(shop)s, %(lines)s)
            """,
            {
                "id": token,
                "flavour": at.flavour,
                "app": at.app,
                "shop": at.shop,
                "lines": msgspec.json.encode(lines).decode(),
            },
        )
    return RedirectResponse(f"carts/{token}", status_code=303)


async def handle_cart(
    request: Request,
    database_url: str,
    open_connection: Connect,
    outgoing: httpx2.AsyncClient,
) -> Response:
    at = _at(request)
    if at is None:
        return error_response(404, "unknown_flavour")
    cart_path = request.url.path
    said = ""
    async with await open_connection(database_url) as conn:
        async with transaction(conn):
            cart = await _lock_cart(conn, at, request.path_params["cart"])
            extension = await _extension(conn, at)
        if cart is None:
            return error_response(404, "unknown_cart")
        lines = msgspec.json.decode(cart.lines, type=list[CartLine])
        if cart.checkout is not None:
            path = f"/extension/v1/checkouts/{cart.checkout}"
            answer = await _ask_us(extension, "GET", path, b"", outgoing)
            # Whatever else it says, or if none came, the cart stays as it is.
            if answer is not None and answer.status_code == 200:
                standing = msgspec.json.decode(answer.content, type=StandingAnswer)
                if standing.state == "paid":
                    lines, said = [], "Thank you: your order is paid."
                if standing.state in ("paid", "over"):
                    async with transaction(conn):
                        await conn.execute(
                            """
                            UPDATE shop_fake_cart
                            SET lines = %(lines)s, checkout = NULL,
                                checkout_address = NULL, checkout_lines = NULL
                            WHERE id = %(id)s AND checkout = %(checkout)s
                            """,
                            {
                                "lines": msgspec.json.encode(lines).decode(),
                                "id": cart.token,
                                "checkout": cart.checkout,
                            },
                        )
    return _cart_page(cart_path, lines, 200, said, None)


async def _stands(
    extension: _Extension, checkout: str, outgoing: httpx2.AsyncClient
) -> str | None:
    """`over` for one we do not know; None: we did not say."""
    path = f"/extension/v1/checkouts/{checkout}"
    answer = await _ask_us(extension, "GET", path, b"", outgoing)
    if answer is None:
        return None
    if answer.status_code == 404:
        return "over"
    if answer.status_code != 200:
        return None
    return msgspec.json.decode(answer.content, type=StandingAnswer).state


def _asks_the_same(asked: str | None, wanted: CheckoutAsk) -> bool:
    """A press that brings no details means those that were sent without an answer."""
    if asked is None:
        return False
    before = msgspec.json.decode(asked, type=CheckoutAsk)
    return wanted == msgspec.structs.replace(
        before,
        request=wanted.request,
        details=None if wanted.details is None else before.details,
    )


async def handle_buy_abroad(
    request: Request,
    database_url: str,
    open_connection: Connect,
    outgoing: httpx2.AsyncClient,
) -> Response:
    at = _at(request)
    if at is None:
        return error_response(404, "unknown_flavour")
    async with request.form() as sent:
        country = _field(sent, "country").strip().upper()
        typed = TypedDetails(
            name=_field(sent, "name"),
            email=_field(sent, "email"),
            phone=_field(sent, "phone"),
            line1=_field(sent, "line1"),
            line2=_field(sent, "line2"),
            city=_field(sent, "city"),
            region=_field(sent, "region"),
            postcode=_field(sent, "postcode"),
        )
    details = None if typed == TypedDetails() else typed
    cart_path = request.url.path.removesuffix("/abroad")
    cart_url = str(request.url).removesuffix("/abroad")
    async with await open_connection(database_url) as conn:
        async with transaction(conn):
            cart = await _lock_cart(conn, at, request.path_params["cart"])
            if cart is None:
                return error_response(404, "unknown_cart")
            extension = await _extension(conn, at)
        lines = msgspec.json.decode(cart.lines, type=list[CartLine])
        if cart.checkout is not None and cart.checkout_address is not None:
            match await _stands(extension, cart.checkout, outgoing):
                case "paying":
                    return RedirectResponse(cart.checkout_address, status_code=303)
                case "paid":  # the cart asks again, and is empty then
                    return RedirectResponse(cart_url, status_code=303)
                case "open":
                    if details is None and cart.checkout_lines == cart.lines:
                        there = (
                            f"{cart.checkout_address}?{urlencode({'country': country})}"
                        )
                        return RedirectResponse(there, status_code=303)
                case "over":
                    pass
                case _:
                    return _cart_page(cart_path, lines, 503, NO_ANSWER, None)
        asks = CheckoutAsk(
            request="",
            lines=lines,
            country=country,
            cart_url=cart_url,
            details=details,
        )
        async with transaction(conn):
            cart = await _lock_cart(conn, at, cart.token)
            assert cart is not None, "no cart is ever deleted"
            asked = cart.asked
            if asked is None or not _asks_the_same(asked, asks):
                request_id = await new_id(conn, "request_")
                asks = msgspec.structs.replace(asks, request=request_id)
                asked = msgspec.json.encode(asks).decode()
                await conn.execute(
                    """
                    UPDATE shop_fake_cart SET request = %(request)s, asked = %(asked)s
                    WHERE id = %(id)s
                    """,
                    {"request": request_id, "asked": asked, "id": cart.token},
                )
        path = "/extension/v1/checkouts"
        answer = await _ask_us(extension, "POST", path, asked.encode(), outgoing)
        if answer is None or answer.status_code >= 500:
            return _cart_page(cart_path, lines, 503, NO_ANSWER, None)
        made: CheckoutAnswer | None = None
        if answer.status_code == 200:
            made = msgspec.json.decode(answer.content, type=CheckoutAnswer)
        async with transaction(conn):
            await conn.execute(
                "UPDATE shop_fake_cart SET asked = NULL"
                " WHERE id = %(id)s AND asked = %(asked)s",
                {"id": cart.token, "asked": asked},
            )
            if made is not None:
                await conn.execute(
                    """
                    UPDATE shop_fake_cart
                    SET checkout = %(checkout)s, checkout_address = %(address)s,
                        checkout_lines = %(lines)s
                    WHERE id = %(id)s
                    """,
                    {
                        "checkout": made.checkout,
                        "address": made.address,
                        "lines": msgspec.json.encode(lines).decode(),
                        "id": cart.token,
                    },
                )
    if made is not None:
        return RedirectResponse(made.address, status_code=303)
    refused = msgspec.json.decode(answer.content, type=RefusalAnswer)
    return _cart_page(cart_path, lines, 409, "", refused)


@dataclass(frozen=True)
class _CountriesRow:
    countries: str
    countries_ask_at: datetime | None


async def handle_countries(
    request: Request,
    database_url: str,
    open_connection: Connect,
    clock: Callable[[], datetime],
    outgoing: httpx2.AsyncClient,
) -> Response:
    at = _at(request)
    if at is None:
        return error_response(404, "unknown_flavour")
    now = clock()
    where = {"flavour": at.flavour, "app": at.app, "shop": at.shop}
    async with await open_connection(database_url) as conn:
        async with transaction(conn):
            kept = await fetch_one(
                conn,
                """
                SELECT countries, countries_ask_at FROM shop_fake_shop
                WHERE flavour = %(flavour)s AND app = %(app)s AND shop = %(shop)s
                """,
                where,
                _CountriesRow,
            )
            extension = await _extension(conn, at)
        if kept is None:
            return error_response(404, "unknown_shop")
        countries = msgspec.json.decode(kept.countries, type=list[str])
        if kept.countries_ask_at is None or now >= kept.countries_ask_at:
            path = "/extension/v1/countries"
            answer = await _ask_us(extension, "GET", path, b"", outgoing)
            again = timedelta(minutes=5)
            if answer is not None and answer.status_code == 200:
                heard = msgspec.json.decode(answer.content, type=KeptCountries)
                countries, again = heard.countries, timedelta(hours=1)
            elif answer is not None and answer.status_code == 401:
                countries = []
            async with transaction(conn):
                await conn.execute(
                    """
                    UPDATE shop_fake_shop
                    SET countries = %(countries)s, countries_ask_at = %(again)s
                    WHERE flavour = %(flavour)s AND app = %(app)s AND shop = %(shop)s
                      AND countries_ask_at IS NOT DISTINCT FROM %(seen)s
                    """,
                    {
                        **where,
                        "countries": msgspec.json.encode(countries).decode(),
                        "again": now + again,
                        "seen": kept.countries_ask_at,
                    },
                )
    return json_answer(KeptCountries(countries))


@dataclass(frozen=True)
class _Refused:
    reason: str


@dataclass(frozen=True)
class _Granted:
    refresh_token: str | None


def _field(form: FormData, name: str) -> str:
    found = form.get(name)
    return found if isinstance(found, str) else ""


async def _take_assertion(
    conn: FakeConnection, at: _At, app: _App, form: FormData, url: str, now: datetime
) -> _Granted | _Refused:
    assert app.public_key is not None  # `shop_fake_app`'s CHECK
    checks = jwt.JWTClaimsRegistry(
        now=int(now.timestamp()),
        iss={"essential": True, "value": app.client},
        aud={"essential": True, "value": url},
        exp={"essential": True},
        jti={"essential": True},
    )
    try:
        token = jwt.decode(
            _field(form, "client_assertion"),
            RSAKey.import_key(app.public_key),
            algorithms=["RS256"],
        )
        checks.validate(token.claims)
    except (JoseError, ValueError) as error:
        return _Refused(type(error).__name__)
    fresh = await has_row(
        conn,
        """
        INSERT INTO shop_fake_assertion (flavour, app, jti)
        VALUES (%(flavour)s, %(app)s, %(jti)s)
        ON CONFLICT (flavour, app, jti) DO NOTHING
        RETURNING jti
        """,
        {"flavour": at.flavour, "app": at.app, "jti": str(token.claims["jti"])},
    )
    if not fresh:
        return _Refused("jti_used")
    return _Granted(None)


async def _new_refresh(
    conn: FakeConnection, at: _At, install: int, follows: str | None
) -> _Granted:
    if at.flavour == "strict":
        await _end_every_refresh(conn, at)
    token = await new_id(conn, "ref_")
    await conn.execute(
        """
        INSERT INTO shop_fake_refresh
          (token, flavour, app, shop, install, follows, ended)
        VALUES (%(token)s, %(flavour)s, %(app)s, %(shop)s, %(install)s, %(follows)s,
            false)
        """,
        {
            "token": token,
            "flavour": at.flavour,
            "app": at.app,
            "shop": at.shop,
            "install": install,
            "follows": follows,
        },
    )
    return _Granted(token)


async def _end_refresh(conn: FakeConnection, token: str) -> None:
    await conn.execute(
        "UPDATE shop_fake_refresh SET ended = true WHERE token = %(token)s",
        {"token": token},
    )


async def _end_every_refresh(conn: FakeConnection, at: _At) -> None:
    await conn.execute(
        """
        WITH given AS (
          SELECT token FROM shop_fake_refresh
          WHERE flavour = %(flavour)s AND app = %(app)s AND shop = %(shop)s
            AND NOT ended
          ORDER BY token FOR UPDATE
        )
        UPDATE shop_fake_refresh r SET ended = true FROM given
        WHERE r.token = given.token
        """,
        {"flavour": at.flavour, "app": at.app, "shop": at.shop},
    )


async def _exchange_session(
    conn: FakeConnection,
    at: _At,
    app: _App,
    install: int,
    form: FormData,
    now: datetime,
) -> _Granted | _Refused:
    checks = jwt.JWTClaimsRegistry(
        now=int(now.timestamp()),
        aud={"essential": True, "value": app.client},
        dest={"essential": True, "value": at.shop},
        exp={"essential": True},
    )
    try:
        session = jwt.decode(
            _field(form, "subject_token"),
            OctKey.import_key(app.client_secret),
            algorithms=["HS256"],
        )
        checks.validate(session.claims)
    except (JoseError, ValueError) as error:
        return _Refused(type(error).__name__)
    return await _new_refresh(conn, at, install, None)


@dataclass(frozen=True)
class _RefreshRow:
    install: int
    follows: str | None
    ended: bool


async def _take_refresh(
    conn: FakeConnection, at: _At, install: int, form: FormData
) -> _Granted | _Refused:
    token = _field(form, "refresh_token")
    held = await fetch_one(
        conn,
        """
        SELECT install, follows, ended FROM shop_fake_refresh
        WHERE token = %(token)s AND flavour = %(flavour)s AND app = %(app)s
          AND shop = %(shop)s
        """,
        {
            "token": token,
            "flavour": at.flavour,
            "app": at.app,
            "shop": at.shop,
        },
        _RefreshRow,
    )
    if held is None or held.ended or held.install != install:
        return _Refused("refresh_token_ended")
    match at.flavour:
        case "signed" | "static":
            return _Refused("no_refresh_tokens")
        case "rotating":
            if held.follows is not None:
                await _end_refresh(conn, held.follows)
        case "strict":
            pass  # the new one ends it
    return await _new_refresh(conn, at, install, token)


async def handle_token(
    request: Request,
    database_url: str,
    open_connection: Connect,
    clock: Callable[[], datetime],
    hang: Hang,
) -> Response:
    at = _at(request)
    if at is None:
        return error_response(404, "unknown_flavour")
    form = await request.form()
    now = clock()
    async with await open_connection(database_url) as conn, transaction(conn):
        fault = await _take_fault(conn, "token")
        if fault == "fail_500":
            return error_response(500, "internal")
        app = await _read_app(conn, at.flavour, at.app)
        shop = await _lock_shop(conn, at)
        if app is None or shop is None or not shop.installed:
            return error_response(401, "not_installed")
        if _field(form, "client_id") != app.client:
            return error_response(401, "unknown_client")
        if at.flavour != "signed" and not hmac.compare_digest(
            _field(form, "client_secret").encode(), app.client_secret.encode()
        ):
            return error_response(401, "client_secret")
        grant = _field(form, "grant_type")
        if at.flavour == "signed" and grant == "client_credentials":
            taken = await _take_assertion(conn, at, app, form, str(request.url), now)
        elif at.flavour != "signed" and grant == "token_exchange":
            taken = await _exchange_session(conn, at, app, shop.install, form, now)
        elif at.flavour != "signed" and grant == "refresh_token":
            taken = await _take_refresh(conn, at, shop.install, form)
        else:
            return error_response(400, "grant_type")
        if isinstance(taken, _Refused):
            if grant == "token_exchange":
                return error_response(400, "invalid_subject_token")
            return error_response(401, taken.reason)
        token = await new_id(conn, "acc_")
        await conn.execute(
            """
            INSERT INTO shop_fake_access (token, flavour, app, shop, install, ends_at)
            VALUES (%(token)s, %(flavour)s, %(app)s, %(shop)s, %(install)s,
                %(ends_at)s)
            """,
            {
                "token": token,
                "flavour": at.flavour,
                "app": at.app,
                "shop": at.shop,
                "install": shop.install,
                "ends_at": now + ACCESS_LASTS,
            },
        )
    if fault == "timeout_after_work":
        await hang()
    return json_answer(
        TokenAnswer(token, int(ACCESS_LASTS.total_seconds()), taken.refresh_token)
    )


async def _shop_of_token(
    conn: FakeConnection, at: _At, request: Request, now: datetime
) -> _Shop | None:
    """The shop, if the request's token is good for it now."""
    shop = await _lock_shop(conn, at)
    if shop is None or not shop.installed:
        return None
    good = await has_row(
        conn,
        """
        SELECT 1 FROM shop_fake_access
        WHERE token = %(token)s AND flavour = %(flavour)s AND app = %(app)s
          AND shop = %(shop)s AND install = %(install)s
          AND (ends_at IS NULL OR ends_at > %(now)s)
        """,
        {
            "token": request.headers.get("shop-access-token", ""),
            "flavour": at.flavour,
            "app": at.app,
            "shop": at.shop,
            "install": shop.install,
            "now": now,
        },
    )
    return shop if good else None


async def handle_shop(
    request: Request,
    database_url: str,
    open_connection: Connect,
    clock: Callable[[], datetime],
    hang: Hang,
) -> Response:
    at = _at(request)
    if at is None:
        return error_response(404, "unknown_flavour")
    async with await open_connection(database_url) as conn, transaction(conn):
        fault = await _take_fault(conn, "shop")
        if fault == "fail_500":
            return error_response(500, "internal")
        shop = await _shop_of_token(conn, at, request, clock())
    if shop is None:
        return error_response(401, "token")
    if fault == "timeout_after_work":
        await hang()
    return json_answer(
        ShopAnswer(
            name=shop.name,
            country=shop.country,
            taxes_included=shop.taxes_included,
            media_origin=shop.media_origin,
        )
    )


async def handle_brand(
    request: Request,
    database_url: str,
    open_connection: Connect,
    clock: Callable[[], datetime],
    hang: Hang,
) -> Response:
    at = _at(request)
    if at is None:
        return error_response(404, "unknown_flavour")
    async with await open_connection(database_url) as conn, transaction(conn):
        fault = await _take_fault(conn, "brand")
        if fault == "fail_500":
            return error_response(500, "internal")
        shop = await _shop_of_token(conn, at, request, clock())
    if shop is None:
        return error_response(401, "token")
    if fault == "timeout_after_work":
        await hang()
    return json_answer(Brand(shop.logo_url, shop.color))


@dataclass(frozen=True, kw_only=True)
class _ProductRow:
    product: str
    version: int
    title: str
    description: str
    product_type: str
    active: bool
    locale: str
    option_names: list[str]
    image_urls: list[str]


@dataclass(frozen=True, kw_only=True)
class _VariantRow:
    product: str
    variant: str
    option_values: list[str]
    sku: str | None
    price_minor: int
    currency: str
    weight_g: int | None
    item: str
    stock: int | None  # its pool's
    origin_country: str | None
    hs_code: str | None


async def _products(conn: FakeConnection, at: _At) -> list[Product]:
    found = await fetch_all(
        conn,
        """
        SELECT product, version, title, description, product_type, active, locale,
               option_names, image_urls
        FROM shop_fake_product
        WHERE flavour = %(flavour)s AND app = %(app)s AND shop = %(shop)s
        ORDER BY product
        """,
        {"flavour": at.flavour, "app": at.app, "shop": at.shop},
        _ProductRow,
    )
    variant_rows = await fetch_all(
        conn,
        """
        SELECT v.product, v.variant, v.option_values, v.sku, v.price_minor, v.currency,
               v.weight_g, v.item, p.stock, v.origin_country, v.hs_code
        FROM shop_fake_variant v JOIN shop_fake_pool p
          ON p.flavour = v.flavour AND p.app = v.app AND p.shop = v.shop
          AND p.item = v.item
        WHERE v.flavour = %(flavour)s AND v.app = %(app)s AND v.shop = %(shop)s
        ORDER BY v.position, v.variant
        """,
        {"flavour": at.flavour, "app": at.app, "shop": at.shop},
        _VariantRow,
    )
    pools: dict[str, list[Pool]] = {}
    variants: dict[str, list[Variant]] = {}
    for row in variant_rows:
        pool, known = Pool(row.item, row.stock), pools.setdefault(row.product, [])
        if pool not in known:
            known.append(pool)
        variants.setdefault(row.product, []).append(
            Variant(
                variant=row.variant,
                option_values=row.option_values,
                sku=row.sku,
                price_minor=row.price_minor,
                currency=row.currency,
                weight_g=row.weight_g,
                item=row.item,
                origin_country=row.origin_country,
                hs_code=row.hs_code,
            )
        )
    products: list[Product] = []
    for row in found:
        products.append(
            Product(
                product=row.product,
                version=row.version,
                title=row.title,
                description=row.description,
                product_type=row.product_type,
                active=row.active,
                locale=row.locale,
                option_names=row.option_names,
                image_urls=row.image_urls,
                pools=pools.get(row.product, []),
                variants=variants.get(row.product, []),
            )
        )
    return products


async def handle_products(
    request: Request,
    database_url: str,
    open_connection: Connect,
    clock: Callable[[], datetime],
    hang: Hang,
) -> Response:
    """A page of the products, or the one the path names."""
    at = _at(request)
    if at is None:
        return error_response(404, "unknown_flavour")
    async with await open_connection(database_url) as conn, transaction(conn):
        fault = await _take_fault(conn, "products")
        if fault == "fail_500":
            return error_response(500, "internal")
        if fault == "rate_limited":
            refused = error_response(429, "asked_too_often")
            seconds = int(RETRY_AFTER.total_seconds())
            refused.headers["Retry-After"] = str(seconds)
            return refused
        shop = await _shop_of_token(conn, at, request, clock())
        if shop is None:
            return error_response(401, "token")
        products = await _products(conn, at)
    if fault == "timeout_after_work":
        await hang()
    wanted = request.path_params.get("product")
    if wanted is None:
        after = request.query_params.get("after", "")
        rest: list[Product] = []
        for product in products:
            if product.product > after:
                rest.append(product)
        page = rest[:PRODUCTS_PER_PAGE]
        following = page[-1].product if len(rest) > len(page) else None
        return json_answer(
            ProductsAnswer(
                products=page,
                next=following,
                taxes_included=shop.taxes_included,
                media_origin=shop.media_origin,
            )
        )
    for product in products:
        if product.product == wanted:
            return json_answer(product)
    return error_response(404, "unknown_product")


# --- orders of ours ------------------------------------------------------------------


async def handle_write_key(
    request: Request, database_url: str, open_connection: Connect
) -> Response:
    at = _at(request)
    if at is None:
        return error_response(404, "unknown_flavour")
    async with await open_connection(database_url) as conn, transaction(conn):
        shop = await _lock_shop(conn, at)
        if shop is None or not shop.installed:
            return error_response(409, "not_installed")
        write_key = await new_id(conn, "write_")
        await conn.execute(
            """
            UPDATE shop_fake_shop SET write_key = %(key)s
            WHERE flavour = %(flavour)s AND app = %(app)s AND shop = %(shop)s
            """,
            {
                "key": write_key,
                "flavour": at.flavour,
                "app": at.app,
                "shop": at.shop,
            },
        )
    return json_answer(WriteKeyAnswer(write_key))


async def _may_write(conn: FakeConnection, at: _At, request: Request) -> bool:
    """Under the shop's lock, which keeps its orders and its stock to one call."""
    shop = await _lock_shop(conn, at)
    if shop is None or not shop.installed:
        return False
    return await has_row(
        conn,
        """
        SELECT 1 FROM shop_fake_shop
        WHERE flavour = %(flavour)s AND app = %(app)s AND shop = %(shop)s
          AND write_key = %(key)s
        """,
        {
            "flavour": at.flavour,
            "app": at.app,
            "shop": at.shop,
            "key": request.headers.get("shop-write-key", ""),
        },
    )


def _asked_too_often() -> Response:
    refused = error_response(429, "asked_too_often")
    refused.headers["Retry-After"] = str(int(RETRY_AFTER.total_seconds()))
    return refused


async def _orders_of(
    conn: FakeConnection, at: _At, reference: str, *, keyed: bool
) -> list[OrderAnswer]:
    """Those not cancelled, or `keyed`: the one its key made, cancelled or not."""
    return await fetch_all(
        conn,
        """
        SELECT id AS "order", took_stock FROM shop_fake_order
        WHERE flavour = %(flavour)s AND app = %(app)s AND shop = %(shop)s
          AND reference = %(reference)s
          AND CASE WHEN %(keyed)s THEN keyed ELSE NOT cancelled END
        ORDER BY id
        """,
        {
            "flavour": at.flavour,
            "app": at.app,
            "shop": at.shop,
            "reference": reference,
            "keyed": keyed,
        },
        OrderAnswer,
    )


async def _items_of(
    conn: FakeConnection, at: _At, lines: list[OrderLine]
) -> dict[str, int] | None:
    """What the order takes of each item. None: a variant the shop does not have."""
    wanted: dict[str, int] = {}
    for line in lines:
        item = await maybe_value(
            conn,
            """
            SELECT item FROM shop_fake_variant
            WHERE flavour = %(flavour)s AND app = %(app)s AND shop = %(shop)s
              AND variant = %(variant)s
            """,
            {
                "flavour": at.flavour,
                "app": at.app,
                "shop": at.shop,
                "variant": line.variant,
            },
            str,
        )
        if item is None:
            return None
        if line.takes_stock:
            wanted[item] = wanted.get(item, 0) + line.quantity
    return wanted


async def _move_stock(
    conn: FakeConnection, at: _At, item: str, by: int, *, at_least: int | None
) -> bool:
    """What the shop does not count stays so. False: fewer than `at_least` are left."""
    return await has_row(
        conn,
        """
        UPDATE shop_fake_pool SET stock = stock + %(by)s
        WHERE flavour = %(flavour)s AND app = %(app)s AND shop = %(shop)s
          AND item = %(item)s
          AND (stock IS NULL OR %(at_least)s::int IS NULL OR stock >= %(at_least)s)
        RETURNING item
        """,
        {
            "by": by,
            "at_least": at_least,
            "flavour": at.flavour,
            "app": at.app,
            "shop": at.shop,
            "item": item,
        },
    )


async def _news_of_stock(
    conn: FakeConnection, at: _At, items: list[str]
) -> list[_Webhook]:
    """What an order of ours changed, as after any sale. In its transaction."""
    webhooks: list[_Webhook] = []
    if at.flavour == "static":
        return webhooks
    for item in items:
        left = await maybe_value(
            conn,
            """
            SELECT stock FROM shop_fake_pool
            WHERE flavour = %(flavour)s AND app = %(app)s AND shop = %(shop)s
              AND item = %(item)s AND stock IS NOT NULL
            """,
            {"flavour": at.flavour, "app": at.app, "shop": at.shop, "item": item},
            int,
        )
        if left is not None:
            news = StockNews(item, left)
            webhooks.append(await _hold(conn, at, "inventory/update", news))
    return webhooks


async def _push_each(
    conn: FakeConnection,
    at: _At,
    webhooks: list[_Webhook],
    outgoing: httpx2.AsyncClient,
) -> None:
    app = await _read_app(conn, at.flavour, at.app)
    assert app is not None, at  # its shop has orders
    for webhook in webhooks:
        await _push(conn, app, webhook, "once", outgoing)


async def handle_create_order(
    request: Request,
    database_url: str,
    open_connection: Connect,
    outgoing: httpx2.AsyncClient,
    hang: Hang,
) -> Response:
    at = _at(request)
    if at is None:
        return error_response(404, "unknown_flavour")
    try:
        raw = await request.body()
        asked = msgspec.json.decode(raw, type=OrderBody)
    except msgspec.DecodeError:
        return error_response(400, "invalid_body")
    async with await open_connection(database_url) as conn:
        async with transaction(conn) as tx:
            fault = await _take_fault(conn, "orders")
            if fault == "fail_500":
                return error_response(500, "internal")
            if fault == "rate_limited":
                return _asked_too_often()
            if not await _may_write(conn, at, request):
                return error_response(401, "write_key")
            webhooks: list[_Webhook] = []
            before: list[OrderAnswer] = []
            if asked.keyed:
                before = await _orders_of(conn, at, asked.reference, keyed=True)
            if before:
                made = before[0]
            else:
                wanted = await _items_of(conn, at, asked.lines)
                if wanted is None:
                    return error_response(422, "unknown_variant")
                for item, quantity in sorted(wanted.items()):
                    if not await _move_stock(
                        conn, at, item, -quantity, at_least=quantity
                    ):
                        tx.force_rollback = True
                        return error_response(409, "too_few_left")
                made = OrderAnswer(await new_id(conn, "order_"), bool(wanted))
                await conn.execute(
                    """
                    INSERT INTO shop_fake_order
                      (id, flavour, app, shop, reference, keyed, took_stock, cancelled,
                       put_back, body)
                    VALUES (%(id)s, %(flavour)s, %(app)s, %(shop)s, %(reference)s,
                            %(keyed)s, %(took)s, false, false, %(body)s)
                    """,
                    {
                        "id": made.order,
                        "flavour": at.flavour,
                        "app": at.app,
                        "shop": at.shop,
                        "reference": asked.reference,
                        "keyed": asked.keyed,
                        "took": made.took_stock,
                        "body": raw.decode(),
                    },
                )
                for item, quantity in sorted(wanted.items()):
                    await conn.execute(
                        """
                        INSERT INTO shop_fake_order_taking (order_id, item, quantity)
                        VALUES (%(order)s, %(item)s, %(quantity)s)
                        """,
                        {"order": made.order, "item": item, "quantity": quantity},
                    )
                webhooks = await _news_of_stock(conn, at, sorted(wanted))
        await _push_each(conn, at, webhooks, outgoing)
    if fault == "timeout_after_work":
        await hang()
    return json_answer(made)


async def handle_find_orders(
    request: Request, database_url: str, open_connection: Connect
) -> Response:
    at = _at(request)
    if at is None:
        return error_response(404, "unknown_flavour")
    async with await open_connection(database_url) as conn, transaction(conn):
        if not await _may_write(conn, at, request):
            return error_response(401, "write_key")
        reference = request.query_params.get("reference", "")
        found = await _orders_of(conn, at, reference, keyed=False)
    return json_answer(OrdersAnswer(found))


@dataclass(frozen=True)
class _TakenRow:
    item: str
    quantity: int


async def handle_cancel_order(
    request: Request,
    database_url: str,
    open_connection: Connect,
    outgoing: httpx2.AsyncClient,
    hang: Hang,
) -> Response:
    at = _at(request)
    if at is None:
        return error_response(404, "unknown_flavour")
    asked = await read_json(request, CancelOrderBody)
    if asked is None:
        return error_response(400, "invalid_body")
    named = request.path_params["order"]
    async with await open_connection(database_url) as conn:
        async with transaction(conn):
            fault = await _take_fault(conn, "orders")
            if fault == "fail_500":
                return error_response(500, "internal")
            if fault == "rate_limited":
                return _asked_too_often()
            if not await _may_write(conn, at, request):
                return error_response(401, "write_key")
            cancelled = await has_row(
                conn,
                """
                UPDATE shop_fake_order SET cancelled = true, put_back = %(put_back)s
                WHERE id = %(id)s AND flavour = %(flavour)s AND app = %(app)s
                  AND shop = %(shop)s AND NOT cancelled
                RETURNING id
                """,
                {
                    "put_back": asked.put_back,
                    "id": named,
                    "flavour": at.flavour,
                    "app": at.app,
                    "shop": at.shop,
                },
            )
            webhooks: list[_Webhook] = []
            if cancelled and asked.put_back:
                items: list[str] = []
                for taken in await fetch_all(
                    conn,
                    """
                    SELECT item, quantity FROM shop_fake_order_taking
                    WHERE order_id = %(id)s ORDER BY item
                    """,
                    {"id": named},
                    _TakenRow,
                ):
                    await _move_stock(
                        conn, at, taken.item, taken.quantity, at_least=None
                    )
                    items.append(taken.item)
                webhooks = await _news_of_stock(conn, at, items)
        await _push_each(conn, at, webhooks, outgoing)
    if fault == "timeout_after_work":
        await hang()
    return Response(status_code=204)


async def handle_script_fault(
    request: Request, database_url: str, open_connection: Connect
) -> Response:
    asked = await read_json(request, FaultBody)
    if asked is None:
        return error_response(400, "invalid_body")
    if asked.fault == "rate_limited" and asked.operation not in ("products", "orders"):
        return error_response(400, "only_products_and_orders_are_limited")
    async with await open_connection(database_url) as conn, transaction(conn):
        await conn.execute(
            """
            INSERT INTO shop_fake_fault (fault, operation)
            VALUES (%(fault)s, %(operation)s)
            """,
            {"fault": asked.fault, "operation": asked.operation},
        )
    return Response(status_code=204)


def make_app(
    database_url: str,
    open_connection: Connect,
    outgoing: httpx2.AsyncClient,
    clock: Callable[[], datetime],
    hang: Hang,
) -> Starlette:
    """`outgoing` carries its webhooks; `clock` is the platform's own time."""

    async def setup(request: Request) -> Response:
        return await handle_setup(request, database_url, open_connection)

    async def install(request: Request) -> Response:
        return await handle_install(request, database_url, open_connection)

    async def open_app(request: Request) -> Response:
        return await handle_open(request, database_url, open_connection, clock)

    async def uninstall(request: Request) -> Response:
        return await handle_uninstall(request, database_url, open_connection, outgoing)

    async def redact(request: Request) -> Response:
        return await handle_redact(request, database_url, open_connection, outgoing)

    async def customers(request: Request) -> Response:
        return await handle_customers(request, database_url, open_connection, outgoing)

    async def release(request: Request) -> Response:
        return await handle_release(request, database_url, open_connection, outgoing)

    async def put_product(request: Request) -> Response:
        return await handle_put_product(
            request, database_url, open_connection, outgoing
        )

    async def delete_product(request: Request) -> Response:
        return await handle_delete_product(
            request, database_url, open_connection, outgoing
        )

    async def stock(request: Request) -> Response:
        return await handle_stock(request, database_url, open_connection, outgoing)

    async def taxes(request: Request) -> Response:
        return await handle_taxes(request, database_url, open_connection)

    async def set_brand(request: Request) -> Response:
        return await handle_set_brand(request, database_url, open_connection)

    async def token(request: Request) -> Response:
        return await handle_token(request, database_url, open_connection, clock, hang)

    async def shop(request: Request) -> Response:
        return await handle_shop(request, database_url, open_connection, clock, hang)

    async def brand(request: Request) -> Response:
        return await handle_brand(request, database_url, open_connection, clock, hang)

    async def products(request: Request) -> Response:
        return await handle_products(
            request, database_url, open_connection, clock, hang
        )

    async def write_key(request: Request) -> Response:
        return await handle_write_key(request, database_url, open_connection)

    async def extension_key(request: Request) -> Response:
        return await handle_extension_key(request, database_url, open_connection)

    async def shelves(request: Request) -> Response:
        return await handle_shelves(request, database_url, open_connection)

    async def fill_cart(request: Request) -> Response:
        return await handle_fill_cart(request, database_url, open_connection)

    async def cart(request: Request) -> Response:
        return await handle_cart(request, database_url, open_connection, outgoing)

    async def buy_abroad(request: Request) -> Response:
        return await handle_buy_abroad(request, database_url, open_connection, outgoing)

    async def countries(request: Request) -> Response:
        return await handle_countries(
            request, database_url, open_connection, clock, outgoing
        )

    async def create_order(request: Request) -> Response:
        return await handle_create_order(
            request, database_url, open_connection, outgoing, hang
        )

    async def find_orders(request: Request) -> Response:
        return await handle_find_orders(request, database_url, open_connection)

    async def cancel_order(request: Request) -> Response:
        return await handle_cancel_order(
            request, database_url, open_connection, outgoing, hang
        )

    async def admin(request: Request) -> Response:
        return await handle_admin(request, database_url, open_connection)

    async def admin_product(request: Request) -> Response:
        return await handle_admin_product(request, database_url, open_connection)

    async def admin_script(request: Request) -> Response:
        return _script("fake_shop_admin.js")

    async def bridge_script(request: Request) -> Response:
        return _script("fake_shop_bridge.js")

    async def script_fault(request: Request) -> Response:
        return await handle_script_fault(request, database_url, open_connection)

    app = "/_fake/shop/{flavour}/{app}"
    at = f"{app}/{{shop}}"
    return Starlette(
        routes=[
            Route("/_fake/shop/faults", script_fault, methods=["POST"]),
            Route("/_fake/shop/js/admin.js", admin_script, methods=["GET"]),
            Route("/_fake/shop/js/bridge.js", bridge_script, methods=["GET"]),
            Route(f"{app}/setup", setup, methods=["POST"]),
            Route(f"{app}/webhooks/release", release, methods=["POST"]),
            Route(f"{at}/install", install, methods=["POST"]),
            Route(f"{at}/open", open_app, methods=["POST"]),
            Route(f"{at}/admin", admin, methods=["GET"]),
            Route(f"{at}/admin/products/{{product}}", admin_product, methods=["GET"]),
            Route(f"{at}/uninstall", uninstall, methods=["POST"]),
            Route(f"{at}/redact", redact, methods=["POST"]),
            Route(f"{at}/customers", customers, methods=["POST"]),
            Route(f"{at}/products", put_product, methods=["POST"]),
            Route(f"{at}/products", products, methods=["GET"]),
            Route(f"{at}/products/{{product}}", products, methods=["GET"]),
            Route(
                f"{at}/products/{{product}}/delete", delete_product, methods=["POST"]
            ),
            Route(f"{at}/stock", stock, methods=["POST"]),
            Route(f"{at}/taxes", taxes, methods=["POST"]),
            Route(f"{at}/brand", set_brand, methods=["POST"]),
            Route(f"{at}/brand", brand, methods=["GET"]),
            Route(f"{at}/write-key", write_key, methods=["POST"]),
            Route(f"{at}/extension-key", extension_key, methods=["POST"]),
            Route(f"{at}/cart", shelves, methods=["GET"]),
            Route(f"{at}/cart", fill_cart, methods=["POST"]),
            Route(f"{at}/carts/{{cart}}", cart, methods=["GET"]),
            Route(f"{at}/carts/{{cart}}/abroad", buy_abroad, methods=["POST"]),
            Route(f"{at}/countries", countries, methods=["GET"]),
            Route(f"{at}/orders", create_order, methods=["POST"]),
            Route(f"{at}/orders", find_orders, methods=["GET"]),
            Route(f"{at}/orders/{{order}}/cancel", cancel_order, methods=["POST"]),
            Route(f"{at}/token", token, methods=["POST"]),
            Route(f"{at}/shop", shop, methods=["GET"]),
        ]
    )

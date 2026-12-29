"""A merchant opens our app in its shop's admin (docs/design-storefront.md §9). The
admin opens `shell`, a page without any data. Its script then calls `open_app`: the
platform's signed session says which shop and who, and gets us the shop's tokens. After
that it fetches the pages (`mor.web.shop_pages`).

`open_app` is the one handler that calls a vendor itself, as the session it asks with
ends within a minute. It holds the shop's `opening_lock` and then its connection's lock
(`mor.shops.store`) across the call, so two openings, and an opening and a renewal,
never cross. Nothing is lost if it dies in between: the merchant opens the app again.

It asks at every opening, also while the shop is connected: the shop may have removed
our app and installed it again since, and what we hold would then be refused, though the
merchant had just been here. If the shop asked for its data to be deleted meanwhile, the
token may be from before it removed our app: a shop that is not connected stays so, and
opening again asks again."""

import random
from datetime import datetime

import httpx2
import msgspec
from postgresql_kit.connection import Connect, transaction
from starlette.requests import Request
from starlette.responses import Response

from mor.config import Settings
from mor.db.connect import Connection, connect
from mor.db.locks import advisory_lock
from mor.ids import MerchantId, PublicMerchantId
from mor.merchants.records import DEFAULT_DAILY_VENDOR_ASKS
from mor.merchants.store import create_merchant
from mor.public_ids import merchant_public_id
from mor.shops import registry
from mor.shops.apps import find_app, lock_app
from mor.shops.port import (
    AccessGranted,
    AccessRefused,
    AccessRequest,
    SessionRefused,
    SessionRequest,
    ShopProfile,
)
from mor.shops.records import ConnectionState, OpenedShop, ShopApp, TokenMode
from mor.shops.redactions import redacted_since, redactions_asked
from mor.shops.store import (
    ShopStanding,
    connect_shop,
    connection_lock,
    connection_of_shop,
    linked_merchant,
    lock_connection,
    opening_lock,
    store_access,
)
from mor.vendor_failures import OutcomeUnknown, Unavailable, UndecodableBody
from mor.web import shop_layout
from mor.web.shop_session import actor_of, bearer, parse_app_id


class AppOpened(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """Whose app it is that opened."""

    merchant: PublicMerchantId


class AppNotOpened(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    error: str


def _opened(merchant_id: MerchantId) -> Response:
    answer = AppOpened(merchant_public_id(merchant_id))
    return Response(msgspec.json.encode(answer), media_type="application/json")


def _not_opened(status: int, error: str) -> Response:
    return Response(
        msgspec.json.encode(AppNotOpened(error)),
        status_code=status,
        media_type="application/json",
    )


def _session_refused(app: ShopApp) -> Response:
    refused = _not_opened(401, "session_refused")
    retry = registry.retry_header(app)
    refused.headers[retry.name] = retry.value
    return refused


# The shop does not have our app: it was removed while the page was open.
NOT_INSTALLED = "not_installed"
# The platform gave no usable answer: opening the app again tries again.
NO_ANSWER = "no_answer"


def _first_request(
    app: ShopApp,
    opened: OpenedShop,
    session_token: str,
    now: datetime,
    rng: random.Random,
) -> AccessRequest:
    match app.token_mode:
        case TokenMode.SIGNED_KEY:
            return registry.sign_request(app, opened.shop_domain, now, rng)
        case TokenMode.REFRESH_TOKEN:
            return SessionRequest(session_token)
        case TokenMode.STATIC_CREDENTIAL:
            # `read_session` refuses every session on a static-credential app.
            raise AssertionError(app.token_mode)


async def shell(
    request: Request, settings: Settings, open_connection: Connect
) -> Response:
    """The shop in the address decides only who may frame the page."""
    app_id = parse_app_id(request)
    if app_id is None:
        return shop_layout.not_found()
    async with await connect(
        settings.database_url, open_connection=open_connection
    ) as conn:
        app = await find_app(conn, settings.secret_keys, app_id)
    if app is None:
        return shop_layout.not_found()
    frame = registry.admin_frame(app, request.query_params.get("shop", ""))
    if frame is None:
        return shop_layout.no_shop()
    return shop_layout.shell(app, frame)


async def open_app(
    request: Request,
    settings: Settings,
    open_connection: Connect,
    http: httpx2.AsyncClient,
    now: datetime,
    rng: random.Random,
) -> Response:
    app_id = parse_app_id(request)
    if app_id is None:
        return Response(status_code=404)
    session_token = bearer(request)
    if session_token is None:
        return _not_opened(401, "no_session")
    async with await connect(
        settings.database_url, open_connection=open_connection
    ) as conn:
        app = await find_app(conn, settings.secret_keys, app_id)
        if app is None:
            return Response(status_code=404)
        opened = registry.read_session(app, session_token, now)
        if isinstance(opened, SessionRefused):
            return _session_refused(app)
        asked = _first_request(app, opened, session_token, now, rng)
        async with advisory_lock(conn, opening_lock(app.id, opened.shop_domain)):
            standing = await connection_of_shop(conn, app.id, opened.shop_domain)
            if standing is None:
                return await _open_first(
                    conn, settings, http, app, opened, asked, now, rng
                )
            async with advisory_lock(conn, connection_lock(standing.id)):
                return await _open_again(
                    conn, settings, http, app, opened, standing, asked, now, rng
                )


async def _open_first(
    conn: Connection,
    settings: Settings,
    http: httpx2.AsyncClient,
    app: ShopApp,
    opened: OpenedShop,
    asked: AccessRequest,
    now: datetime,
    rng: random.Random,
) -> Response:
    """The shop's first connection: to the merchant staff linked it to, or to a new
    one under the shop's name, whose KYB is still to come. Under the shop's
    `opening_lock`, which a link takes too."""
    shop_domain = opened.shop_domain
    redactions = await redactions_asked(conn, app.id, shop_domain)
    granted = await registry.ask_access(
        http, settings.environment, app, shop_domain, asked, now, rng
    )
    match granted:
        case AccessRefused():
            return _not_opened(409, NOT_INSTALLED)
        case SessionRefused():
            return _session_refused(app)
        case Unavailable() | OutcomeUnknown() | UndecodableBody():
            return _not_opened(503, NO_ANSWER)
        case AccessGranted():
            pass
    merchant_id = await linked_merchant(conn, app.id, shop_domain)
    profile: ShopProfile | None = None
    if merchant_id is None:
        read = await registry.read_shop(
            http, settings.environment, app, shop_domain, granted.token, now, rng
        )
        match read:
            case AccessRefused():
                return _not_opened(409, NOT_INSTALLED)
            case Unavailable() | OutcomeUnknown() | UndecodableBody():
                return _not_opened(503, NO_ANSWER)
            case ShopProfile():
                profile = read
    actor = actor_of(opened)
    async with transaction(conn):
        await lock_app(conn, app.id)
        if await redacted_since(conn, app.id, shop_domain, redactions):
            return _not_opened(503, NO_ANSWER)
        if profile is not None:
            seller = await create_merchant(
                conn,
                profile.name,
                profile.name,
                profile.country,
                DEFAULT_DAILY_VENDOR_ASKS,
                actor,
                now,
                rng,
            )
            merchant_id = seller.id
        assert merchant_id is not None  # linked, or made above
        await connect_shop(
            conn,
            settings.secret_keys,
            app.id,
            merchant_id,
            shop_domain,
            granted,
            None if profile is None else profile.prices_include_tax,
            actor,
            now,
            rng,
            media_origin=None if profile is None else profile.media_origin,
        )
    return _opened(merchant_id)


async def _open_again(
    conn: Connection,
    settings: Settings,
    http: httpx2.AsyncClient,
    app: ShopApp,
    opened: OpenedShop,
    standing: ShopStanding,
    asked: AccessRequest,
    now: datetime,
    rng: random.Random,
) -> Response:
    """Under the connection's lock too, so what is written is the newest answer."""
    redactions = await redactions_asked(conn, app.id, opened.shop_domain)
    granted = await registry.ask_access(
        http, settings.environment, app, opened.shop_domain, asked, now, rng
    )
    match granted:
        case AccessRefused():
            return _not_opened(409, NOT_INSTALLED)
        case SessionRefused():
            return _session_refused(app)
        case Unavailable() | OutcomeUnknown() | UndecodableBody():
            # Read anew: a renewal may have moved it before we had the lock.
            current = await connection_of_shop(conn, app.id, opened.shop_domain)
            if current is None or current.state != ConnectionState.CONNECTED:
                return _not_opened(503, NO_ANSWER)
            return _opened(current.merchant_id)
        case AccessGranted():
            pass
    async with transaction(conn):
        connection = await lock_connection(conn, settings.secret_keys, standing.id)
        match connection.state:
            case ConnectionState.UNINSTALLED:
                if await redacted_since(conn, app.id, opened.shop_domain, redactions):
                    return _not_opened(503, NO_ANSWER)
            case ConnectionState.CONNECTED | ConnectionState.NEEDS_RECONNECT:
                pass  # doubted by the redaction, if there is one
        await store_access(
            conn,
            settings.secret_keys,
            connection,
            granted,
            redactions,
            actor_of(opened),
            now,
            rng,
        )
    return _opened(standing.merchant_id)

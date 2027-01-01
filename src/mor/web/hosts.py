"""Which app answers at a host (docs/design-storefront.md §6, docs/design-in-shop.md
§3): a storefront's serves its pages alone, a merchant's own checkout that merchant's
checkouts and orders, and ours none of the first, so nothing of ours is ever under a
merchant's name."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from urllib.parse import urlsplit

from postgresql_kit.connection import Connect
from starlette.datastructures import Headers
from starlette.requests import Request
from starlette.responses import PlainTextResponse, Response
from starlette.types import ASGIApp, Receive, Scope, Send

from mor.checkout.sessions import find_session
from mor.config import Settings
from mor.db.connect import Connection, connect
from mor.hosts.looking import OPEN_BODY
from mor.hosts.names import without_port
from mor.hosts.records import HostState, HostUse, MerchantHost
from mor.hosts.store import host_named
from mor.ids import HostName, MerchantId
from mor.orders.store import order_by_token
from mor.public_ids import parse_session_id
from mor.storefront.addresses import slug_at


type Endpoint = Callable[[Request], Awaitable[ASGIApp]]


@dataclass(frozen=True, kw_only=True)
class HostApps:
    ours: ASGIApp
    storefronts: ASGIApp
    checkouts: ASGIApp


def _is_answered(host: MerchantHost) -> bool:
    match host.state:
        case HostState.POINTING | HostState.SERVING:
            return True
        case HostState.ASKED | HostState.ENDED:
            return False


def by_host(settings: Settings, open_connection: Connect, apps: HostApps) -> ASGIApp:
    self_name = urlsplit(settings.self_url).netloc.lower()
    # The fake PSP's name may fit the storefronts' pattern, as in the sandbox.
    fake_psp_name = urlsplit(settings.fake_psp_origin).netloc.lower()

    async def app_at(host: str) -> ASGIApp:
        if host.lower() in (self_name, fake_psp_name):
            return apps.ours
        if slug_at(settings, host) is not None:
            return apps.storefronts
        async with await connect(
            settings.database_url, open_connection=open_connection
        ) as conn:
            named = await host_named(conn, HostName(without_port(host)))
        if named is None:
            return apps.ours  # another name of ours: a tunnel's, or this machine's
        if not _is_answered(named):
            return PlainTextResponse("There is nothing here.", status_code=404)
        match named.used_for:
            case HostUse.STOREFRONT:
                return apps.storefronts
            case HostUse.CHECKOUT:
                return apps.checkouts

    async def wrapped(scope: Scope, receive: Receive, send: Send) -> None:
        app = apps.ours
        if scope["type"] == "http":
            app = await app_at(Headers(scope=scope).get("host", ""))
        await app(scope, receive, send)

    return wrapped


async def open_page(request: Request) -> Response:
    """For our own look at a merchant's address (`mor.hosts.looking`)."""
    return PlainTextResponse(OPEN_BODY, headers={"Cache-Control": "no-store"})


async def may_have_certificate(
    request: Request, settings: Settings, open_connection: Connect
) -> Response:
    """`?domain=`: whether whoever fetches our certificates may ask for one of that
    name. It says no more than visiting the name does."""
    domain = without_port(request.query_params.get("domain", ""))
    if "\x00" in domain:  # PostgreSQL stores it in no text
        return Response(status_code=404)
    async with await connect(
        settings.database_url, open_connection=open_connection
    ) as conn:
        named = await host_named(conn, HostName(domain))
    may = named is not None and _is_answered(named)
    return Response(status_code=200 if may else 404)


async def _merchant_of_page(conn: Connection, request: Request) -> MerchantId | None:
    if "token" in request.path_params:
        order = await order_by_token(conn, request.path_params["token"])
        return None if order is None else order.merchant_id
    session_id = parse_session_id(request.path_params["session_id"])
    if session_id is None:
        return None
    session = await find_session(conn, session_id)
    return None if session is None else session.merchant_id


async def _is_its_merchants(
    request: Request, settings: Settings, open_connection: Connect
) -> bool:
    name = HostName(without_port(request.headers.get("host", "")))
    async with await connect(
        settings.database_url, open_connection=open_connection
    ) as conn:
        named = await host_named(conn, name)
        seller = await _merchant_of_page(conn, request)
    return named is not None and seller == named.merchant_id


def of_its_merchant(
    endpoint: Endpoint, settings: Settings, open_connection: Connect
) -> Endpoint:
    """A buyer's page at a merchant's own address: of that merchant alone, so no other's
    checkout is ever under its name."""

    async def guarded(request: Request) -> ASGIApp:
        if not await _is_its_merchants(request, settings, open_connection):
            return PlainTextResponse("This link is not valid.", status_code=404)
        return await endpoint(request)

    return guarded

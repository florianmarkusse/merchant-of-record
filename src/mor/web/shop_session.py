"""Who asks for one of our pages in a shop's admin (docs/design-storefront.md §9): the
platform's signed session, sent as the bearer of each request, says which shop and who.
There is no cookie, so another site can send nothing in a merchant's name. The shop is
the session's alone, never the address's."""

import uuid
from dataclasses import dataclass
from datetime import datetime

from starlette.requests import Request
from starlette.responses import Response

from mor.audit import Actor, ActorKind
from mor.config import Settings
from mor.db.connect import Connection
from mor.ids import ActorId, ShopAppId, ShopConnectionId
from mor.merchants.records import Merchant
from mor.merchants.store import read_merchant
from mor.shops import registry
from mor.shops.apps import read_app
from mor.shops.port import SessionRefused
from mor.shops.records import ConnectionState, OpenedShop, ShopApp
from mor.shops.store import connection_of_shop
from mor.web.shop_layout import not_connected, not_found, session_over


def parse_app_id(request: Request) -> ShopAppId | None:
    try:
        return ShopAppId(uuid.UUID(request.path_params["app_id"]))
    except ValueError:
        return None


def bearer(request: Request) -> str | None:
    header = request.headers.get("authorization", "")
    if not header.startswith("Bearer "):
        return None
    return header.removeprefix("Bearer ").strip()


def actor_of(opened: OpenedShop) -> Actor:
    return Actor(
        ActorKind.MERCHANT_SHOP, ActorId(f"{opened.shop_domain}/{opened.person}")
    )


@dataclass(frozen=True, kw_only=True)
class Visitor:
    """Someone in the admin of a shop that is connected."""

    app: ShopApp
    opened: OpenedShop
    connection_id: ShopConnectionId
    seller: Merchant


async def visitor_of(
    conn: Connection, request: Request, settings: Settings, now: datetime
) -> Visitor | Response:
    """Or the page that says why not."""
    app_id = parse_app_id(request)
    if app_id is None:
        return not_found()
    app = await read_app(conn, settings.secret_keys, app_id)
    if app is None:
        return not_found()
    session_token = bearer(request)
    if session_token is None:
        return session_over(registry.retry_header(app))
    opened = registry.read_session(app, session_token, now)
    if isinstance(opened, SessionRefused):
        return session_over(registry.retry_header(app))
    standing = await connection_of_shop(conn, app.id, opened.shop_domain)
    if standing is None:
        return not_connected()
    match standing.state:
        case ConnectionState.CONNECTED:
            pass
        case ConnectionState.NEEDS_RECONNECT | ConnectionState.UNINSTALLED:
            return not_connected()
    seller = await read_merchant(conn, standing.merchant_id)
    assert seller is not None, "a connection's merchant exists: a foreign key says so"
    return Visitor(app=app, opened=opened, connection_id=standing.id, seller=seller)

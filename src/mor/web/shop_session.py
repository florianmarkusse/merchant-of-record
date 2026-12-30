"""Who asks for one of a merchant's pages, in one of two ways:

- In a shop's admin, `/shops/{app_id}/…` (docs/design-storefront.md §9): the platform's
  signed session, sent as the bearer of each request, says which shop and who. There is
  no cookie, so another site can send nothing in a merchant's name. The shop is the
  session's alone, never the address's.
- Signed in to us, `/merchant/{place}/…` (docs/design-sign-in.md §5): our cookie says
  who. The address names a shop (`shop_…`), or a merchant that never had one (`mer_…`),
  and whether the person has that merchant's pages is read on every request. Each form's
  origin is checked."""

import uuid
from dataclasses import dataclass
from datetime import datetime

from starlette.requests import Request
from starlette.responses import RedirectResponse, Response

from mor.audit import Actor, ActorKind
from mor.config import Settings
from mor.db.connect import Connection
from mor.ids import ActorId, MerchantId, ShopAppId, ShopConnectionId, ShopDomain
from mor.merchants.records import Merchant
from mor.merchants.store import read_merchant
from mor.people.access import has_access
from mor.people.records import Person
from mor.public_ids import parse_merchant_id, parse_shop_id
from mor.shops import registry
from mor.shops.apps import find_app, read_app
from mor.shops.port import SessionRefused
from mor.shops.records import ConnectionState, OpenedShop, ShopApp
from mor.shops.store import connection_of_shop, find_connection, has_shop
from mor.web.forms import same_origin
from mor.web.shop_layout import (
    HOME,
    SIGN_IN,
    base_of,
    not_connected,
    not_found,
    session_over,
    shop_gone,
)
from mor.web.sign_in import signed_in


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
class VisitedShop:
    connection_id: ShopConnectionId
    app: ShopApp
    shop_domain: ShopDomain


@dataclass(frozen=True, kw_only=True)
class Visitor:
    """Someone who may see a merchant's pages and fill in their forms."""

    seller: Merchant
    base: str  # the address its pages are below
    shop: VisitedShop | None  # None: the merchant never had one
    person: Person | None  # who signed in to us; None: someone in the shop's admin
    actor: Actor


async def visitor_of(
    conn: Connection, request: Request, settings: Settings, now: datetime
) -> Visitor | Response:
    """Or the answer that says why not."""
    if "place" in request.path_params:
        return await _signed_in_to_us(conn, request, settings, now)
    return await _in_admin(conn, request, settings, now)


async def _in_admin(
    conn: Connection, request: Request, settings: Settings, now: datetime
) -> Visitor | Response:
    app_id = parse_app_id(request)
    if app_id is None:
        return not_found()
    app = await find_app(conn, settings.secret_keys, app_id)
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
    return Visitor(
        seller=await read_merchant(conn, standing.merchant_id),
        base=base_of(app.id),
        shop=VisitedShop(
            connection_id=standing.id, app=app, shop_domain=opened.shop_domain
        ),
        person=None,
        actor=actor_of(opened),
    )


async def _signed_in_to_us(
    conn: Connection, request: Request, settings: Settings, now: datetime
) -> Visitor | Response:
    if request.method == "POST" and not same_origin(request):
        return Response("cross-site POST refused", status_code=403)
    person = await signed_in(conn, request, settings, now)
    if person is None:
        return RedirectResponse(SIGN_IN, status_code=303)
    place = request.path_params["place"]
    base = f"{HOME}/{place}"
    actor = Actor(ActorKind.PERSON, ActorId(str(person.id)))
    connection_id = parse_shop_id(place)
    if connection_id is None:
        merchant_id = parse_merchant_id(place)
        if merchant_id is None or not await has_access(conn, merchant_id, person.id):
            return not_found()
        if await has_shop(conn, merchant_id):
            return to_its_shops()
        seller = await read_merchant(conn, merchant_id)
        return Visitor(seller=seller, base=base, shop=None, person=person, actor=actor)
    shop = await find_connection(conn, connection_id)
    if shop is None or not await has_access(conn, shop.merchant_id, person.id):
        return not_found()
    match shop.state:
        case ConnectionState.CONNECTED | ConnectionState.NEEDS_RECONNECT:
            pass  # the pages read what we have, and need no token of the shop's
        case ConnectionState.UNINSTALLED:
            return shop_gone()
    return Visitor(
        seller=await read_merchant(conn, shop.merchant_id),
        base=base,
        shop=VisitedShop(
            connection_id=connection_id,
            app=await read_app(conn, settings.secret_keys, shop.app_id),
            shop_domain=shop.shop_domain,
        ),
        person=person,
        actor=actor,
    )


def to_its_shops() -> Response:
    """The merchant has a shop by now: its pages are at that shop's address."""
    return RedirectResponse(HOME, status_code=303)


async def still_may(
    conn: Connection, visitor: Visitor, merchant_id: MerchantId
) -> bool:
    """Asked again under the merchant's lock, before anything is written."""
    if visitor.person is None:
        return True  # the platform signed it a moment ago
    return await has_access(conn, merchant_id, visitor.person.id)

"""A merchant's own address for its storefront and its checkout (docs/design-in-shop.md
§3), in its shop's admin and signed in to us, as its other pages (`mor.web.shop_pages`):

    GET  /shops/{app_id}/address           each address, its record and how it stands
    POST /shops/{app_id}/address           {"used_for", "host"}: asks for one
    POST /shops/{app_id}/address/look      {"used_for", "host"}: look at it now
    POST /shops/{app_id}/address/remove    {"used_for", "host"}
"""

import random
from datetime import datetime
from typing import Annotated, Literal

import msgspec
from msgspec import Meta
from postgresql_kit.connection import Connect, transaction
from starlette.requests import Request
from starlette.responses import Response

from mor.config import Settings
from mor.db.connect import Connection, connect
from mor.hosts.flow import (
    Asked,
    Ended,
    HasOne,
    HasOtherUse,
    NotThere,
    ask_for_host,
    end_host,
    look_now,
)
from mor.hosts.names import NameNotTaken, parse_host
from mor.hosts.records import HostUse
from mor.hosts.store import hosts_of
from mor.storefront.store import storefront_of
from mor.web.shop_address_html import (
    HAS_ONE,
    HAS_OTHER_USE,
    LONGEST_TYPED,
    address_page,
    not_taken_text,
)
from mor.web.shop_html import Said
from mor.web.shop_layout import not_found
from mor.web.shop_pages import UNREADABLE, NotRead, lead_to, read_entering, view_of
from mor.web.shop_session import Visitor, visitor_of


class AddressForm(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    used_for: HostUse
    host: Annotated[str, Meta(min_length=1, max_length=LONGEST_TYPED)]


async def _show(
    conn: Connection,
    request: Request,
    visitor: Visitor,
    settings: Settings,
    refused: str | None,
) -> Response:
    view = await view_of(conn, request, visitor, refused)
    return address_page(view, settings, await hosts_of(conn, visitor.seller.id))


async def page(
    request: Request, settings: Settings, open_connection: Connect, now: datetime
) -> Response:
    async with await connect(
        settings.database_url, open_connection=open_connection
    ) as conn:
        visitor = await visitor_of(conn, request, settings, now)
        if isinstance(visitor, Response):
            return visitor
        return await _show(conn, request, visitor, settings, None)


async def post_address(
    request: Request,
    settings: Settings,
    open_connection: Connect,
    now: datetime,
    rng: random.Random,
) -> Response:
    async with (
        await connect(settings.database_url, open_connection=open_connection) as conn,
        transaction(conn),
    ):
        entering = await read_entering(conn, request, AddressForm, settings, now)
        if isinstance(entering, Response):
            return entering
        visitor = entering.visitor
        if isinstance(entering, NotRead):
            return await _show(conn, request, visitor, settings, UNREADABLE)
        sent = entering.sent
        match sent.used_for:
            case HostUse.STOREFRONT:
                if await storefront_of(conn, visitor.seller.id) is None:
                    return not_found()
            case HostUse.CHECKOUT:
                pass  # the API's checkouts go there too, without a storefront
        name = parse_host(settings, sent.host)
        if isinstance(name, NameNotTaken):
            words = not_taken_text(name)
            return await _show(conn, request, visitor, settings, words)
        asked = await ask_for_host(
            conn, entering.entry, name, sent.used_for, entering.actor, now, rng
        )
        match asked:
            case HasOne():
                return await _show(conn, request, visitor, settings, HAS_ONE)
            case HasOtherUse():
                return await _show(conn, request, visitor, settings, HAS_OTHER_USE)
            case Asked():
                return lead_to(visitor, "address", Said.ADDRESS_ASKED)


async def post_step(
    request: Request,
    step: Literal["look", "remove"],
    settings: Settings,
    open_connection: Connect,
    now: datetime,
    rng: random.Random,
) -> Response:
    """Of the address the page showed."""
    async with (
        await connect(settings.database_url, open_connection=open_connection) as conn,
        transaction(conn),
    ):
        entering = await read_entering(conn, request, AddressForm, settings, now)
        if isinstance(entering, Response):
            return entering
        if isinstance(entering, NotRead):
            return await _show(conn, request, entering.visitor, settings, UNREADABLE)
        entry, sent, actor = entering.entry, entering.sent, entering.actor
        done: Asked | Ended | NotThere
        match step:
            case "look":
                done = await look_now(
                    conn, entry, sent.host, sent.used_for, actor, now, rng
                )
            case "remove":
                done = await end_host(conn, entry, sent.host, sent.used_for, actor, now)
    match done:
        case Asked():
            return lead_to(entering.visitor, "address", Said.ADDRESS_LOOKED)
        case Ended():
            return lead_to(entering.visitor, "address", Said.ADDRESS_REMOVED)
        case NotThere():
            return lead_to(entering.visitor, "address", Said.ADDRESS_GONE)

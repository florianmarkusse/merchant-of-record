"""A merchant's storefront, in its shop's admin (docs/design-storefront.md §6, §8), as
the other pages there (`mor.web.shop_pages`):

    GET  /shops/{app_id}/storefront                its state, name and settings
    POST /shops/{app_id}/storefront/state          {"move"}: live or paused
    POST /shops/{app_id}/storefront/name           {"name"}, until we approve it
    POST /shops/{app_id}/storefront/email          {"email"}, empty for none
    POST /shops/{app_id}/storefront/marketplace    {"listed"}
    GET  /shops/{app_id}/share                     its addresses and how to share them
"""

from datetime import datetime
from typing import Annotated, Literal

import msgspec
from msgspec import Meta
from postgresql_kit.connection import Connect, transaction
from starlette.requests import Request
from starlette.responses import Response

from mor.checkout.countries import sold_into
from mor.config import Settings
from mor.db.connect import connect
from mor.ids import CountryCode
from mor.merchants.store import set_support_email, was_approved
from mor.storefront.addresses import storefront_origin
from mor.storefront.settings import (
    Moved,
    NameSet,
    NameSettled,
    NotMoved,
    go_live,
    list_on_marketplace,
    live_blocker,
    pause,
    set_name,
)
from mor.storefront.store import storefront_of
from mor.web.api_wire import Email
from mor.web.shop_html import NAME_MAX, Said
from mor.web.shop_layout import refused_form
from mor.web.shop_pages import UNREADABLE, lead_to, read_entering, view_of
from mor.web.shop_session import actor_of, visitor_of
from mor.web.shop_storefront_html import Stand, share_page, storefront_page


class StateForm(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    move: Literal["go_live", "pause"]


class NameForm(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    # On one line, with something to read.
    name: Annotated[
        str,
        Meta(
            pattern=r"^[^\x00-\x1f\x7f]*[^\s\x00-\x1f\x7f][^\x00-\x1f\x7f]*$",
            max_length=NAME_MAX,
        ),
    ]


# `read_form` leaves an empty field out, as a browser does a box not ticked.
class EmailForm(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    email: Email | None = None


class MarketplaceForm(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    listed: Literal["yes"] | None = None


async def page(
    request: Request,
    which: Literal["storefront", "share"],
    settings: Settings,
    open_connection: Connect,
    now: datetime,
) -> Response:
    async with await connect(
        settings.database_url, open_connection=open_connection
    ) as conn:
        visitor = await visitor_of(conn, request, settings, now)
        if isinstance(visitor, Response):
            return visitor
        view = await view_of(conn, request, visitor)
        storefront = await storefront_of(conn, visitor.seller.id)
        assert storefront is not None, "made as the merchant's first shop connected"
        name_settled = await was_approved(conn, visitor.seller.id)
    stand = Stand(
        view=view,
        storefront=storefront,
        origin=storefront_origin(settings, storefront.slug),
        blocker=live_blocker(storefront, visitor.seller, settings.environment),
        name_settled=name_settled,
    )
    match which:
        case "storefront":
            return storefront_page(stand)
        case "share":
            countries: tuple[CountryCode, ...] = ()
            if view.market is not None:
                countries = sold_into(view.market, now.date())
            return share_page(stand, countries)


async def post_state(
    request: Request, settings: Settings, open_connection: Connect, now: datetime
) -> Response:
    async with (
        await connect(settings.database_url, open_connection=open_connection) as conn,
        transaction(conn),
    ):
        entering = await read_entering(conn, request, StateForm, settings, now)
        if isinstance(entering, Response):
            return entering
        entry, actor = entering.entry, actor_of(entering.visitor.opened)
        moved: Moved | NotMoved
        match entering.sent.move:
            case "go_live":
                moved = await go_live(conn, entry, settings.environment, actor, now)
                done, refused = Said.WENT_LIVE, Said.CANNOT_GO_LIVE
            case "pause":
                moved = await pause(conn, entry, actor, now)
                done, refused = Said.PAUSED, Said.NOT_LIVE
    match moved:
        case Moved():
            return lead_to(entering.visitor, "storefront", done)
        case NotMoved():
            return lead_to(entering.visitor, "storefront", refused)


async def post_name(
    request: Request, settings: Settings, open_connection: Connect, now: datetime
) -> Response:
    async with (
        await connect(settings.database_url, open_connection=open_connection) as conn,
        transaction(conn),
    ):
        entering = await read_entering(conn, request, NameForm, settings, now)
        if isinstance(entering, Response):
            return entering
        actor = actor_of(entering.visitor.opened)
        name = entering.sent.name.strip()
        named = await set_name(conn, entering.entry, name, actor, now)
    match named:
        case NameSet():
            return lead_to(entering.visitor, "storefront", Said.SAVED)
        case NameSettled():
            return lead_to(entering.visitor, "storefront", Said.NAME_SETTLED)


async def post_email(
    request: Request, settings: Settings, open_connection: Connect, now: datetime
) -> Response:
    async with (
        await connect(settings.database_url, open_connection=open_connection) as conn,
        transaction(conn),
    ):
        entering = await read_entering(conn, request, EmailForm, settings, now)
        if isinstance(entering, Response):
            return entering
        actor = actor_of(entering.visitor.opened)
        await set_support_email(
            conn, entering.entry.merchant_id, entering.sent.email, actor, now
        )
    return lead_to(entering.visitor, "storefront", Said.SAVED)


async def post_marketplace(
    request: Request, settings: Settings, open_connection: Connect, now: datetime
) -> Response:
    async with (
        await connect(settings.database_url, open_connection=open_connection) as conn,
        transaction(conn),
    ):
        entering = await read_entering(conn, request, MarketplaceForm, settings, now)
        if isinstance(entering, Response):
            return entering
        listed = entering.sent.listed is not None
        moved = await list_on_marketplace(conn, entering.entry, listed=listed)
    match moved:
        case Moved():
            return lead_to(entering.visitor, "storefront", Said.SAVED)
        case NotMoved():  # impossible: a merchant with a shop has a storefront
            return refused_form(UNREADABLE)

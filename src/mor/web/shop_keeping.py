"""Where the orders of a merchant's shop are kept, and when their label is booked
(docs/design-in-shop.md §4), in its shop's admin and signed in to us, as its other pages
(`mor.web.shop_pages`). There is no such page where the shop's platform takes no orders
from us, or without a shop:

    GET  /shops/{app_id}/keeping    how it stands
    POST /shops/{app_id}/keeping    {"keeping", "write_key"}"""

import random
from datetime import datetime
from typing import Annotated

import msgspec
from msgspec import Meta
from postgresql_kit.connection import Connect, transaction
from starlette.requests import Request
from starlette.responses import Response

from mor.catalog.entering import lock_entry_by_hand
from mor.config import Settings
from mor.db.connect import Connection, connect
from mor.order_copies.records import Keeping
from mor.order_copies.settings import (
    KeepingBlocker,
    KeepingSet,
    choose_keeping,
    keepings_of,
    kept_now,
)
from mor.shops.store import lock_connection
from mor.web.forms import read_form
from mor.web.shop_html import Said
from mor.web.shop_keeping_html import LONGEST_KEY, blocker_text, keeping_page
from mor.web.shop_layout import not_found
from mor.web.shop_pages import UNREADABLE, lead_to, view_of
from mor.web.shop_session import Visitor, still_may, visitor_of


class KeepingForm(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    keeping: Keeping
    write_key: (
        Annotated[str, Meta(pattern=r"^[\x21-\x7e]+$", max_length=LONGEST_KEY)] | None
    ) = None


async def _show(
    conn: Connection, request: Request, visitor: Visitor, refused: str | None
) -> Response:
    if visitor.shop is None or len(keepings_of(visitor.shop.app)) == 1:
        return not_found()
    now = await kept_now(conn, visitor.shop.connection_id)
    return keeping_page(await view_of(conn, request, visitor, refused), now)


async def page(
    request: Request, settings: Settings, open_connection: Connect, now: datetime
) -> Response:
    async with await connect(
        settings.database_url, open_connection=open_connection
    ) as conn:
        visitor = await visitor_of(conn, request, settings, now)
        if isinstance(visitor, Response):
            return visitor
        return await _show(conn, request, visitor, None)


async def post_keeping(
    request: Request,
    settings: Settings,
    open_connection: Connect,
    now: datetime,
    rng: random.Random,
) -> Response:
    """Not through `read_entering`, which shares the lock of the shop's connection: this
    writes to it, and two that share a lock cannot both go on to hold it alone."""
    async with (
        await connect(settings.database_url, open_connection=open_connection) as conn,
        transaction(conn),
    ):
        visitor = await visitor_of(conn, request, settings, now)
        if isinstance(visitor, Response):
            return visitor
        sent = await read_form(request, KeepingForm)
        if sent is None:
            return await _show(conn, request, visitor, UNREADABLE)
        shop = visitor.shop
        if shop is None:
            return not_found()
        connection = await lock_connection(
            conn, settings.secret_keys, shop.connection_id
        )
        entry = await lock_entry_by_hand(conn, connection.merchant_id)
        if not await still_may(conn, visitor, entry.merchant_id):
            return not_found()
        chosen = await choose_keeping(
            conn,
            settings.secret_keys,
            shop.app,
            connection,
            sent.keeping,
            sent.write_key,
            visitor.actor,
            now,
            rng,
        )
        if isinstance(chosen, KeepingBlocker):
            return await _show(conn, request, visitor, blocker_text(chosen))
    match chosen:
        case KeepingSet():
            return lead_to(visitor, "keeping", Said.KEEPING_SAVED)

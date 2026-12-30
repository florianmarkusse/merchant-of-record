"""Selling in the merchant's own shop (docs/design-in-shop.md §2), in its shop's admin
and signed in to us, as its other pages (`mor.web.shop_pages`). There is no such page
where no extension of ours exists for the shop's platform, or without a shop:

    GET  /shops/{app_id}/selling          whether it does, and what it waits for
    POST /shops/{app_id}/selling/key      {"number"}: a new key, shown once
    POST /shops/{app_id}/selling/remove   {"number"}"""

import random
from datetime import datetime
from typing import Annotated, Literal

import msgspec
from msgspec import Meta
from postgresql_kit.connection import Connect, transaction
from starlette.requests import Request
from starlette.responses import Response

from mor.catalog.entering import lock_entry_by_hand
from mor.config import Settings
from mor.db.connect import Connection, connect
from mor.extension.keys import (
    KeyChangedSince,
    KeyRemoved,
    NewKey,
    key_standing,
    make_key,
    remove_key,
)
from mor.shops import registry
from mor.shops.records import ConnectionState
from mor.shops.store import lock_connection
from mor.storefront.settings import selling_blocker
from mor.web.forms import read_form
from mor.web.shop_html import Said
from mor.web.shop_layout import not_found, shop_gone
from mor.web.shop_pages import UNREADABLE, lead_to, view_of
from mor.web.shop_selling_html import CHANGED_SINCE, selling_page
from mor.web.shop_session import Visitor, still_may, visitor_of


class KeyForm(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    number: Annotated[str, Meta(pattern="^[0-9]{1,9}$")]


async def _show(
    conn: Connection,
    request: Request,
    visitor: Visitor,
    settings: Settings,
    refused: str | None,
    new_key: NewKey | None = None,
) -> Response:
    shop = visitor.shop
    if shop is None or not registry.has_extension(shop.app.platform):
        return not_found()
    return selling_page(
        await view_of(conn, request, visitor, refused),
        await key_standing(conn, shop.connection_id),
        selling_blocker(visitor.seller, settings.environment),
        new_key,
    )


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


async def post_step(
    request: Request,
    step: Literal["key", "remove"],
    settings: Settings,
    open_connection: Connect,
    now: datetime,
    rng: random.Random,
) -> Response:
    """Not through `read_entering`, for the reason `mor.web.shop_keeping` gives."""
    async with (
        await connect(settings.database_url, open_connection=open_connection) as conn,
        transaction(conn),
    ):
        visitor = await visitor_of(conn, request, settings, now)
        if isinstance(visitor, Response):
            return visitor
        sent = await read_form(request, KeyForm)
        if sent is None:
            return await _show(conn, request, visitor, settings, UNREADABLE)
        shop = visitor.shop
        if shop is None or not registry.has_extension(shop.app.platform):
            return not_found()
        connection = await lock_connection(
            conn, settings.secret_keys, shop.connection_id
        )
        if connection.state == ConnectionState.UNINSTALLED:
            return shop_gone()
        entry = await lock_entry_by_hand(conn, connection.merchant_id)
        if not await still_may(conn, visitor, entry.merchant_id):
            return not_found()
        seen = int(sent.number)
        done: NewKey | KeyRemoved | KeyChangedSince
        match step:
            case "key":
                done = await make_key(
                    conn,
                    settings.secret_keys,
                    connection,
                    seen,
                    visitor.actor,
                    now,
                    rng,
                )
            case "remove":
                done = await remove_key(conn, connection, seen, visitor.actor, now)
        match done:
            case NewKey():
                return await _show(conn, request, visitor, settings, None, done)
            case KeyChangedSince():
                return await _show(conn, request, visitor, settings, CHANGED_SINCE)
            case KeyRemoved():
                return lead_to(visitor, "selling", Said.SELLING_STOPPED)

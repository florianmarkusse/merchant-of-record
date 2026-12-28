"""How many our storefront sells of a merchant's goods, in its shop's admin
(docs/design-storefront.md §7, §9), as the other pages there (`mor.web.shop_pages`):

    GET  /shops/{app_id}/quantities            each variant's, and the shop's number
    POST /shops/{app_id}/quantities            {"variant", "quantity", "seen"}
    POST /shops/{app_id}/quantities/remove     {"variant", "seen"}

Without a `variant` it is of each variant that has no number of its own."""

import random
from datetime import datetime
from typing import Annotated

import msgspec
from msgspec import Meta
from postgresql_kit.connection import Connect, transaction
from starlette.requests import Request
from starlette.responses import Response

from mor.catalog.quantities import (
    NoSuchVariant,
    QuantitySet,
    SoldSince,
    set_storefront_quantity,
    shop_counts,
)
from mor.config import Settings
from mor.db.connect import connect
from mor.ids import VariantId
from mor.web.shop_html import Said
from mor.web.shop_pages import lead_to, read_entering, view_of
from mor.web.shop_quantities_html import QUANTITY, quantities_page
from mor.web.shop_session import actor_of, visitor_of


type Seen = Annotated[str, Meta(pattern="^[0-9a-f]{64}$")]


class QuantityForm(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    # Never left out: an empty field must not take a number back.
    quantity: Annotated[str, Meta(pattern=f"^({QUANTITY})$")]
    seen: Seen
    variant: VariantId | None = None


class TakeBackForm(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    seen: Seen
    variant: VariantId | None = None


async def page(
    request: Request, settings: Settings, open_connection: Connect, now: datetime
) -> Response:
    async with await connect(
        settings.database_url, open_connection=open_connection
    ) as conn:
        visitor = await visitor_of(conn, request, settings, now)
        if isinstance(visitor, Response):
            return visitor
        counts = await shop_counts(conn, visitor.connection_id)  # before the rest
        view = await view_of(conn, request, visitor)
    return quantities_page(view, counts)


async def _say[Form: (QuantityForm, TakeBackForm)](
    request: Request,
    form_type: type[Form],
    settings: Settings,
    open_connection: Connect,
    now: datetime,
    rng: random.Random,
) -> Response:
    async with (
        await connect(settings.database_url, open_connection=open_connection) as conn,
        transaction(conn),
    ):
        entering = await read_entering(conn, request, form_type, settings, now)
        if isinstance(entering, Response):
            return entering
        sent = entering.sent
        match sent:
            case QuantityForm():
                quantity, done = int(sent.quantity), Said.NUMBER_SET
            case TakeBackForm():
                quantity, done = None, Said.NUMBER_TAKEN_BACK
        ended = await set_storefront_quantity(
            conn,
            entering.entry,
            entering.visitor.connection_id,
            sent.variant,
            quantity,
            sent.seen,
            actor_of(entering.visitor.opened),
            now,
            rng,
        )
    match ended:
        case QuantitySet():
            return lead_to(entering.visitor, "quantities", done)
        case SoldSince():
            return lead_to(entering.visitor, "quantities", Said.SOLD_SINCE)
        case NoSuchVariant():
            return lead_to(entering.visitor, "quantities", Said.VARIANT_GONE)


async def post_quantity(
    request: Request,
    settings: Settings,
    open_connection: Connect,
    now: datetime,
    rng: random.Random,
) -> Response:
    return await _say(request, QuantityForm, settings, open_connection, now, rng)


async def post_taking_back(
    request: Request,
    settings: Settings,
    open_connection: Connect,
    now: datetime,
    rng: random.Random,
) -> Response:
    return await _say(request, TakeBackForm, settings, open_connection, now, rng)

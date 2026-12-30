"""The orders of a merchant's storefront (docs/design-storefront.md §7, §9), in its
shop's admin and signed in to us, as its other pages (`mor.web.shop_pages`):

    GET  /shops/{app_id}/orders                          those that wait, and the newest
    GET  /shops/{app_id}/orders/{order_id}/label         to print, once it is booked
    POST /shops/{app_id}/orders/{order_id}/answer        {"answer"}: confirm or
                                                         out_of_stock
    POST /shops/{app_id}/orders/{order_id}/cancel        before the carrier has it
    POST /shops/{app_id}/orders/{order_id}/copy          {"copy", "how"}: ask its shop
                                                         again for one left open
    POST /shops/{app_id}/orders/sell-again               {"variant"}: it is there
"""

import random
from datetime import datetime
from typing import Literal

import msgspec
from postgresql_kit.connection import Connect, transaction
from postgresql_kit.rows import has_row
from starlette.requests import Request
from starlette.responses import Response

from mor.catalog.quantities import sell_again
from mor.config import Settings
from mor.db.connect import Connection, connect
from mor.ids import OrderCopyId, VariantId
from mor.order_copies.flow import AskedAgain, NothingToAsk, Retry, ask_again
from mor.order_copies.store import find_copy
from mor.orders.confirming import (
    Decided,
    DecidedBefore,
    NoShipmentYet,
    NoSuchOrder,
    cancel_order,
    confirm,
    say_out_of_stock,
)
from mor.orders.records import ConfirmationState
from mor.orders.review import other_orders, waiting_orders
from mor.orders.store import read_order
from mor.public_ids import parse_order_id
from mor.shipments.cancelling import OnItsWay
from mor.shipments.records import Cancellation, CancellationState, DocumentKind
from mor.shipments.store import merchant_document
from mor.web.shop_html import Said
from mor.web.shop_layout import not_found
from mor.web.shop_orders_html import MOST_ORDERS, orders_page
from mor.web.shop_pages import UNREADABLE, NotRead, lead_to, read_entering, view_of
from mor.web.shop_session import Visitor, visitor_of


class AnswerForm(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    answer: Literal["confirm", "out_of_stock"]


class CancelForm(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    pass


class CopyForm(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    copy: OrderCopyId
    how: Retry


class SellAgainForm(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    variant: VariantId


async def _show(
    conn: Connection, request: Request, visitor: Visitor, refused: str | None
) -> Response:
    waiting = await waiting_orders(conn, visitor.seller.id)
    others = await other_orders(conn, visitor.seller.id, MOST_ORDERS)
    view = await view_of(conn, request, visitor, refused)
    return orders_page(view, waiting, others)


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


async def label(
    request: Request, settings: Settings, open_connection: Connect, now: datetime
) -> Response:
    order_id = parse_order_id(request.path_params["order_id"])
    async with await connect(
        settings.database_url, open_connection=open_connection
    ) as conn:
        visitor = await visitor_of(conn, request, settings, now)
        if isinstance(visitor, Response):
            return visitor
        if order_id is None:
            return not_found()
        printed = await merchant_document(
            conn, visitor.seller.id, order_id, DocumentKind.LABEL
        )
    if printed is None:
        return not_found()
    return Response(
        printed.body,
        media_type=printed.content_type,
        headers={"Cache-Control": "no-store"},
    )


def _said_before(before: DecidedBefore) -> Said:
    match before.state:
        case ConfirmationState.CONFIRMED:
            return Said.CONFIRMED_BEFORE
        case ConfirmationState.TIMED_OUT:
            return Said.TIMED_OUT
        case ConfirmationState.CANCELLED:
            return Said.CANCELLED_BEFORE
        case ConfirmationState.OUT_OF_STOCK:
            return Said.REFUNDED_BEFORE
        case ConfirmationState.AWAITING_MERCHANT:
            raise AssertionError("an order that waits is not decided")


async def post_answer(
    request: Request,
    settings: Settings,
    open_connection: Connect,
    now: datetime,
    rng: random.Random,
) -> Response:
    order_id = parse_order_id(request.path_params["order_id"])
    async with (
        await connect(settings.database_url, open_connection=open_connection) as conn,
        transaction(conn),
    ):
        entering = await read_entering(conn, request, AnswerForm, settings, now)
        if isinstance(entering, Response):
            return entering
        if isinstance(entering, NotRead):
            return await _show(conn, request, entering.visitor, UNREADABLE)
        if order_id is None:
            return not_found()
        match entering.sent.answer:
            case "confirm":
                done = Said.CONFIRMED
                ended = await confirm(
                    conn, entering.entry, order_id, entering.actor, now, rng
                )
            case "out_of_stock":
                done = Said.OUT_OF_STOCK
                ended = await say_out_of_stock(
                    conn, entering.entry, order_id, entering.actor, now, rng
                )
    match ended:
        case Decided():
            return lead_to(entering.visitor, "orders", done)
        case NoSuchOrder():
            return not_found()
        case DecidedBefore():
            return lead_to(entering.visitor, "orders", _said_before(ended))


def _said_of(state: CancellationState) -> Said:
    match state:
        case CancellationState.ASKED | CancellationState.BY_HAND:
            return Said.CANCEL_ASKED
        case CancellationState.CANCELLED:
            return Said.ORDER_CANCELLED
        case CancellationState.TOO_LATE:
            return Said.TOO_LATE_TO_CANCEL


async def post_cancel(
    request: Request,
    settings: Settings,
    open_connection: Connect,
    now: datetime,
    rng: random.Random,
) -> Response:
    order_id = parse_order_id(request.path_params["order_id"])
    async with (
        await connect(settings.database_url, open_connection=open_connection) as conn,
        transaction(conn),
    ):
        entering = await read_entering(conn, request, CancelForm, settings, now)
        if isinstance(entering, Response):
            return entering
        if isinstance(entering, NotRead):
            return await _show(conn, request, entering.visitor, UNREADABLE)
        visitor = entering.visitor
        if (
            order_id is None
            or await read_order(conn, visitor.seller.id, order_id) is None
        ):
            return not_found()
        ended = await cancel_order(conn, order_id, entering.actor, now, rng)
    match ended:
        case OnItsWay():
            return lead_to(visitor, "orders", Said.TOO_LATE_TO_CANCEL)
        case Cancellation(state=state):
            return lead_to(visitor, "orders", _said_of(state))
        case NoShipmentYet():
            return lead_to(visitor, "orders", Said.LABEL_ON_ITS_WAY)


async def post_copy(
    request: Request,
    settings: Settings,
    open_connection: Connect,
    now: datetime,
    rng: random.Random,
) -> Response:
    order_id = parse_order_id(request.path_params["order_id"])
    async with (
        await connect(settings.database_url, open_connection=open_connection) as conn,
        transaction(conn),
    ):
        entering = await read_entering(conn, request, CopyForm, settings, now)
        if isinstance(entering, Response):
            return entering
        if isinstance(entering, NotRead):
            return await _show(conn, request, entering.visitor, UNREADABLE)
        visitor, sent = entering.visitor, entering.sent
        copy = await find_copy(conn, sent.copy)
        if (
            order_id is None
            or copy is None
            or copy.order_id != order_id
            or await read_order(conn, visitor.seller.id, order_id) is None
        ):
            return not_found()
        ended = await ask_again(conn, copy.id, sent.how, entering.actor, now, rng)
    match ended:
        case AskedAgain():
            return lead_to(visitor, "orders", Said.COPY_ASKED)
        case NothingToAsk() | None:
            return lead_to(visitor, "orders", Said.COPY_NOT_OPEN)


async def post_sell_again(
    request: Request, settings: Settings, open_connection: Connect, now: datetime
) -> Response:
    async with (
        await connect(settings.database_url, open_connection=open_connection) as conn,
        transaction(conn),
    ):
        entering = await read_entering(conn, request, SellAgainForm, settings, now)
        if isinstance(entering, Response):
            return entering
        if isinstance(entering, NotRead):
            return await _show(conn, request, entering.visitor, UNREADABLE)
        variant_id = entering.sent.variant
        known = await has_row(
            conn,
            """
            SELECT 1 FROM variant v JOIN product p ON p.id = v.product_id
            WHERE v.id = %(variant)s AND p.merchant_id = %(merchant)s
            """,
            {"variant": variant_id, "merchant": entering.entry.merchant_id},
        )
        if known:
            await sell_again(conn, variant_id, entering.actor, now)
    said = Said.SOLD_AGAIN if known else Said.VARIANT_GONE
    return lead_to(entering.visitor, "orders", said)

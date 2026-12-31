"""The buyer's order page, its cancelling, invoice and credit note handlers
(`/o/{token}`, docs/design-payments.md §6, docs/design-refunds.md §6, §7). The
token is the link's bearer secret: 32 random bytes, no cookies, no expiry for now
(revisited with the notify slice). Its forms cancel the order and ask for a return
(`mor.web.order_return_form`): each a POST guarded by its Origin.

The token is in the URL, so every answer here says `Referrer-Policy:
no-referrer` (no link out may hand it to another site), but for the page of a
form: under `no-referrer` a browser sends its POST with `Origin: null`, so that one
says `same-origin`, which tells no other site either. Pages are neither indexed nor
cached. The address is personal data: never logged.
"""

import random
from dataclasses import dataclass
from datetime import datetime
from types import MappingProxyType
from typing import Final

import sync_kit.sse
from postgresql_kit.connection import Connect, transaction
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send
from sync_kit.wire import Reload, Update, morph

from mor.audit import Actor, ActorKind
from mor.checkout.quotes import read_made_quote
from mor.checkout.sessions import read_address, session_by_id
from mor.config import Settings
from mor.db.connect import Connection, connect
from mor.ids import ActorId, OrderId, TrackingNumber
from mor.invoices.credit_notes import credit_note_lines_of, credit_note_of_order
from mor.invoices.records import CreditNote, Invoice, InvoiceLine
from mor.invoices.store import invoice_for_order, invoice_lines_of
from mor.live_topics import order_topic
from mor.merchants.store import read_merchant
from mor.orders.confirmations import read_confirmation
from mor.orders.confirming import NoShipmentYet, cancel_order, order_cancellation
from mor.orders.records import ConfirmationState
from mor.orders.store import Order, order_by_token
from mor.refunds.records import RefundReason
from mor.refunds.review import refunds_of_order
from mor.returns.requests import MayReturn, NotReturnable, may_return
from mor.returns.review import returns_of_order
from mor.shipments.cancelling import OnItsWay, cancel_offered
from mor.shipments.records import BookingState, Cancellation, TrackingStatus
from mor.shipments.store import order_shipment, reached_milestones
from mor.web.buyer_layout import WAITING_STATUS_ID
from mor.web.forms import same_origin
from mor.web.invoice_html import credit_note_document, invoice_document
from mor.web.invoice_pdf import invoice_pdf
from mor.web.live import Live
from mor.web.order_html import (
    CancelView,
    OrderView,
    ParcelView,
    invoice_waiting_message,
    order_status,
    render_cancel_page,
    render_order_page,
)
from mor.web.order_return_html import ReturnsView


PRIVATE: Final = MappingProxyType[str, str](
    {
        "Referrer-Policy": "no-referrer",
        "X-Robots-Tag": "noindex",
        "Cache-Control": "no-store",
    }
)


WITH_FORM: Final = MappingProxyType[str, str](
    {**PRIVATE, "Referrer-Policy": "same-origin"}
)
BUYER = Actor(ActorKind.BUYER, ActorId("order-page"))


def not_found() -> Response:
    return Response("This order link is not valid.", status_code=404, headers=PRIVATE)


async def _parcel(conn: Connection, order_id: OrderId) -> ParcelView:
    """Where the parcel is. A booking that waits on a person is ours to solve:
    the buyer reads that the parcel is being prepared, as before it. The
    tracking number shows once its label is the one we keep."""
    confirmation = await read_confirmation(conn, order_id)
    waits_for = None if confirmation is None else confirmation.state
    shipment = await order_shipment(conn, order_id)
    asked = await order_cancellation(conn, order_id)
    if shipment is None:
        return ParcelView(
            status=TrackingStatus.NONE,
            confirmation=waits_for,
            tracking_number=None,
            reached=(),
            cancellation=asked,
            can_cancel=waits_for == ConfirmationState.AWAITING_MERCHANT,
            window_ends_at=None,
        )
    tracking_number: TrackingNumber | None = None
    match shipment.booking_state:
        case BookingState.LABELLED:
            tracking_number = shipment.tracking_number
        case (
            BookingState.BOOKING
            | BookingState.DEDUPLICATING
            | BookingState.LABEL_FAILED
            | BookingState.NEEDS_PERSON
            | BookingState.CANCELLING
            | BookingState.CANCELLED
        ):
            pass
    return ParcelView(
        status=shipment.tracking_status,
        confirmation=waits_for,
        tracking_number=tracking_number,
        reached=tuple(await reached_milestones(conn, shipment.id)),
        cancellation=asked,
        can_cancel=cancel_offered(shipment, asked),
        window_ends_at=shipment.return_window_ends_at,
    )


async def _returns(
    conn: Connection, order: Order, parcel: ParcelView, now: datetime
) -> ReturnsView:
    return ReturnsView(
        returns=tuple(await returns_of_order(conn, order.id, now)),
        withdrawal=await may_return(conn, order, RefundReason.WITHDRAWAL, now),
        claim=await may_return(conn, order, RefundReason.DEFECTIVE, now),
        window_ends_at=parcel.window_ends_at,
    )


async def order_page(
    request: Request, settings: Settings, open_connection: Connect, now: datetime
) -> Response:
    token = request.path_params["token"]
    async with await connect(
        settings.database_url, open_connection=open_connection
    ) as conn:
        order = await order_by_token(conn, token)
        if order is None:
            return not_found()
        session = await session_by_id(conn, order.session_id)
        seller = await read_merchant(conn, order.merchant_id)
        quote = await read_made_quote(conn, order.quote_id)
        address = await read_address(conn, order.address_id)
        tax_invoice = await invoice_for_order(conn, order.id)
        parcel = await _parcel(conn, order.id)
        refunds = await refunds_of_order(conn, order.id)
        returns = await _returns(conn, order, parcel, now)
    number = None if tax_invoice is None else tax_invoice.number_text
    view = OrderView(
        token=order.buyer_token,
        merchant_name=seller.display_name,
        merchant_support_email=seller.support_email,
        return_url=session.return_url,
        lines=session.lines,
        option=quote.options[order.option_no],
        currency=quote.currency,
        address=address,
        parcel=parcel,
        refunds=tuple(refunds),
        returns=returns,
        invoice_number=number,
        status=order_status(number),
    )
    return HTMLResponse(render_order_page(view).markup, headers=PRIVATE)


def _cancel_answer(view: CancelView, status: int) -> Response:
    return HTMLResponse(
        render_cancel_page(view).markup, status_code=status, headers=WITH_FORM
    )


def to_order(token: str) -> Response:
    return RedirectResponse(f"/o/{token}", status_code=303, headers=PRIVATE)


async def cancel_page(
    request: Request, settings: Settings, open_connection: Connect
) -> Response:
    """The question. An order that cannot be cancelled any more shows why itself."""
    async with await connect(
        settings.database_url, open_connection=open_connection
    ) as conn:
        order = await order_by_token(conn, request.path_params["token"])
        if order is None:
            return not_found()
        parcel = await _parcel(conn, order.id)
        seller = await read_merchant(conn, order.merchant_id)
    if not parcel.can_cancel:
        return to_order(order.buyer_token)
    return _cancel_answer(
        CancelView(
            token=order.buyer_token,
            merchant_name=seller.display_name,
            refused=None,
            may_withdraw=False,
        ),
        200,
    )


async def post_cancel(
    request: Request,
    settings: Settings,
    open_connection: Connect,
    now: datetime,
    rng: random.Random,
) -> Response:
    """Asked again, a cancellation is the same one: a form sent twice does no more."""
    if not same_origin(request):
        return Response("cross-site POST refused", status_code=403, headers=PRIVATE)
    async with (
        await connect(settings.database_url, open_connection=open_connection) as conn,
        transaction(conn),
    ):
        order = await order_by_token(conn, request.path_params["token"])
        if order is None:
            return not_found()
        seller = await read_merchant(conn, order.merchant_id)
        may_withdraw = False
        asked = await cancel_order(conn, order.id, BUYER, now, rng)
        match asked:
            case Cancellation():
                return to_order(order.buyer_token)
            case NoShipmentYet():
                refused = (
                    "Your order was paid or confirmed a moment ago. Try again in a few"
                    " seconds."
                )
            case OnItsWay():
                refused = "It is too late: the carrier already has your parcel."
                match await may_return(conn, order, RefundReason.WITHDRAWAL, now):
                    case MayReturn():
                        may_withdraw = True
                        refused = f"{refused} You can still change your mind."
                    case NotReturnable():
                        refused = (
                            f"{refused} Contact {seller.display_name} if you no"
                            " longer want it."
                        )
    return _cancel_answer(
        CancelView(
            token=order.buyer_token,
            merchant_name=seller.display_name,
            refused=refused,
            may_withdraw=may_withdraw,
        ),
        409,
    )


def _with_private_headers(app: ASGIApp) -> ASGIApp:
    extra = (
        (b"referrer-policy", b"no-referrer"),
        (b"x-robots-tag", b"noindex"),
    )

    async def wrapped(scope: Scope, receive: Receive, send: Send) -> None:
        async def send_private(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = list(message.get("headers", []))
                present = {name.lower() for name, _ in headers}
                for name, value in extra:
                    if name not in present:
                        headers.append((name, value))
                message = {**message, "headers": headers}
            await send(message)

        await app(scope, receive, send_private)

    return wrapped


async def order_events(
    request: Request,
    settings: Settings,
    open_connection: Connect,
    runtime: Live | None,
) -> ASGIApp:
    """SSE stream while the order waits for its invoice."""
    if runtime is None:
        return Response(status_code=404, headers=PRIVATE)
    async with await connect(
        settings.database_url, open_connection=open_connection
    ) as conn:
        order = await order_by_token(conn, request.path_params["token"])
        if order is None:
            return not_found()
        tax_invoice = await invoice_for_order(conn, order.id)
    order_id = order.id
    initial_number = None if tax_invoice is None else tax_invoice.number_text
    seen = request.query_params.get("status") or order_status(initial_number)

    async def render() -> Update:
        async with await connect(
            settings.database_url, open_connection=open_connection
        ) as conn:
            current = await invoice_for_order(conn, order_id)
        number = None if current is None else current.number_text
        if order_status(number) != seen:
            return Reload()
        return morph(invoice_waiting_message(), WAITING_STATUS_ID)

    return _with_private_headers(
        sync_kit.sse.response(
            runtime.hub,
            (order_topic(order_id),),
            render,
            sync_kit.sse.Stream(
                tasks=runtime.tasks,
                clock=runtime.clock,
                sleep=runtime.sleep,
            ),
        )
    )


async def invoice_page(
    request: Request, settings: Settings, open_connection: Connect
) -> Response:
    async with await connect(
        settings.database_url, open_connection=open_connection
    ) as conn:
        order = await order_by_token(conn, request.path_params["token"])
        if order is None:
            return not_found()
        tax_invoice = await invoice_for_order(conn, order.id)
        if tax_invoice is None:
            return not_found()
        lines = await invoice_lines_of(conn, tax_invoice.id)
    return HTMLResponse(
        invoice_document(tax_invoice, lines, False).markup, headers=PRIVATE
    )


async def invoice_pdf_route(
    request: Request, settings: Settings, open_connection: Connect
) -> Response:
    async with await connect(
        settings.database_url, open_connection=open_connection
    ) as conn:
        order = await order_by_token(conn, request.path_params["token"])
        if order is None:
            return not_found()
        tax_invoice = await invoice_for_order(conn, order.id)
        if tax_invoice is None:
            return not_found()
        lines = await invoice_lines_of(conn, tax_invoice.id)
    pdf = await invoice_pdf(invoice_document(tax_invoice, lines, True).markup)
    return pdf_response(pdf, tax_invoice.number_text)


def pdf_response(pdf: bytes, number_text: str) -> Response:
    return Response(
        pdf,
        media_type="application/pdf",
        headers={
            **PRIVATE,
            "Content-Disposition": f'inline; filename="{number_text}.pdf"',
        },
    )


@dataclass(frozen=True)
class _Credited:
    note: CreditNote
    lines: list[InvoiceLine]
    invoice: Invoice


async def _credited(
    request: Request, settings: Settings, open_connection: Connect
) -> _Credited | None:
    """The credit note the address names, of the token's own order."""
    async with await connect(
        settings.database_url, open_connection=open_connection
    ) as conn:
        order = await order_by_token(conn, request.path_params["token"])
        if order is None:
            return None
        note = await credit_note_of_order(conn, order.id, request.path_params["number"])
        if note is None:
            return None
        lines = await credit_note_lines_of(conn, note.id)
        tax_invoice = await invoice_for_order(conn, order.id)
    assert tax_invoice is not None, note.id  # its foreign key
    return _Credited(note, lines, tax_invoice)


async def credit_note_page(
    request: Request, settings: Settings, open_connection: Connect
) -> Response:
    found = await _credited(request, settings, open_connection)
    if found is None:
        return not_found()
    page = credit_note_document(found.note, found.lines, found.invoice, False)
    return HTMLResponse(page.markup, headers=PRIVATE)


async def credit_note_pdf_route(
    request: Request, settings: Settings, open_connection: Connect
) -> Response:
    found = await _credited(request, settings, open_connection)
    if found is None:
        return not_found()
    page = credit_note_document(found.note, found.lines, found.invoice, True)
    return pdf_response(await invoice_pdf(page.markup), found.note.number_text)

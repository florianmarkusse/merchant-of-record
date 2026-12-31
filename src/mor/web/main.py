"""The route table: every route of the web app, in one place.

Outside prod the fakes' routes (under `/_fake/`) and the test setup's page
are part of the same app (design-architecture.md §6, design-test-setup.md §4),
so local development is one web server.
"""

import asyncio
import contextlib
import random
import signal
from collections.abc import AsyncGenerator, Callable, Generator
from dataclasses import dataclass
from datetime import datetime
from types import FrameType

import httpx2
from postgresql_kit.connection import Connect
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import PlainTextResponse, Response
from starlette.routing import BaseRoute, Mount, Route
from starlette.staticfiles import StaticFiles
from starlette.types import ASGIApp, Lifespan
from sync_kit.client import sync_js_response
from sync_kit.hub import close_hub
from sync_kit.postgresql import bridge

import mor.psp.registry
import mor.shops.registry
from mor.config import Environment, Settings
from mor.emails import SendEmail
from mor.web import (
    api,
    buyer,
    csp,
    extension,
    order_pages,
    order_return_form,
    sandbox,
    shop_address,
    shop_keeping,
    shop_orders,
    shop_pages,
    shop_people,
    shop_quantities,
    shop_selling,
    shop_storefront,
    shops,
    sign_in,
    staff_bank,
    staff_carrier_cases,
    staff_carrier_invoice,
    staff_carrier_invoices,
    staff_classifications,
    staff_disputes,
    staff_markets,
    staff_merchants,
    staff_payout,
    staff_payout_settings,
    staff_payouts,
    staff_products,
    staff_refunds,
    staff_returns,
    staff_settlement,
    staff_shipment,
    staff_shipments,
    staff_sign_in,
    storefront,
    webhooks,
)
from mor.web.api_wire import ApproveIn, RejectIn
from mor.web.hosts import (
    Endpoint,
    HostApps,
    by_host,
    may_have_certificate,
    of_its_merchant,
    open_page,
)
from mor.web.live import SCRIPT_PATH, Live
from mor.web.staff_layout import STATIC_DIR


@dataclass(eq=False)
class FakesInProd(Exception):
    """The fakes were handed to a prod app: a wiring bug."""

    detail: str


@dataclass(frozen=True)
class Fakes:
    """The fake vendors' app, and the client that reaches them over HTTP
    (the sandbox page's vendor buttons call their API with it)."""

    app: Starlette
    http: httpx2.AsyncClient


def _get(path: str, endpoint: Endpoint) -> Route:
    return Route(path, endpoint, methods=["GET"])


def _post(path: str, endpoint: Endpoint) -> Route:
    return Route(path, endpoint, methods=["POST"])


@contextlib.contextmanager
def drain_streams_on_shutdown(runtime: Live) -> Generator[None]:
    """Uvicorn waits for active HTTP requests before shutting down lifespan."""
    loop = asyncio.get_running_loop()
    previous_handlers = {
        signal.SIGINT: signal.getsignal(signal.SIGINT),
        signal.SIGTERM: signal.getsignal(signal.SIGTERM),
    }

    def drain(signum: int, frame: FrameType | None) -> None:
        loop.call_soon_threadsafe(close_hub, runtime.hub)
        handler = previous_handlers[signal.Signals(signum)]
        if callable(handler):
            handler(signum, frame)

    for signum in previous_handlers:
        signal.signal(signum, drain)
    try:
        yield
    finally:
        for signum, handler in previous_handlers.items():
            signal.signal(signum, handler)


def make_app(
    settings: Settings,
    fakes: Fakes | None,
    clock: Callable[[], datetime],
    make_rng: Callable[[], random.Random],
    open_connection: Connect,
    http: httpx2.AsyncClient,
    send_email: SendEmail,
    lifespan: Lifespan[Starlette] | None = None,
    *,
    runtime: Live | None = None,
    drain_on_signal: bool = False,
    live_connect: Connect | None = None,
) -> ASGIApp:
    """`clock` gives the current time, aware UTC: `datetime.now(UTC)` when
    serving, a controlled one in tests, so time is an argument here too;
    `make_rng` gives a request its random source the same way, and
    `open_connection` how a handler opens its connection: the kit's `connect`,
    or in a parallel fuzzer its scheduler's. `http` is how a handler reaches a
    vendor (`mor.web.shops` alone does), and `send_email` how an email leaves."""
    url = settings.database_url

    async def psp_webhook(request: Request) -> Response:
        return await webhooks.psp_webhook(
            request, url, open_connection, clock(), make_rng()
        )

    async def carrier_webhook(request: Request) -> Response:
        return await webhooks.carrier_webhook(
            request, url, open_connection, clock(), make_rng()
        )

    async def rail_webhook(request: Request) -> Response:
        return await webhooks.rail_webhook(
            request, url, open_connection, clock(), make_rng()
        )

    async def shop_webhook(request: Request) -> Response:
        return await webhooks.shop_webhook(
            request, url, settings.secret_keys, open_connection, clock(), make_rng()
        )

    async def open_shop_app(request: Request) -> Response:
        return await shops.open_app(
            request, settings, open_connection, http, clock(), make_rng()
        )

    async def shop_shell(request: Request) -> Response:
        return await shops.shell(request, settings, open_connection)

    async def shop_products(request: Request) -> Response:
        return await shop_pages.page(
            request, "products", settings, open_connection, clock()
        )

    async def shop_defaults(request: Request) -> Response:
        return await shop_pages.page(
            request, "defaults", settings, open_connection, clock()
        )

    async def shop_boxes(request: Request) -> Response:
        return await shop_pages.page(
            request, "boxes", settings, open_connection, clock()
        )

    async def shop_one_product(request: Request) -> Response:
        return await shop_pages.one_product(request, settings, open_connection, clock())

    async def shop_set_own(request: Request) -> Response:
        return await shop_pages.post_own(request, settings, open_connection, clock())

    async def shop_ask(request: Request) -> Response:
        return await shop_pages.post_ask(
            request, settings, open_connection, clock(), make_rng()
        )

    async def shop_set_defaults(request: Request) -> Response:
        return await shop_pages.post_defaults(
            request, settings, open_connection, clock()
        )

    async def shop_add_maker(request: Request) -> Response:
        return await shop_pages.post_maker(
            request, settings, open_connection, clock(), make_rng()
        )

    async def shop_set_type_weight(request: Request) -> Response:
        return await shop_pages.post_type_weight(
            request, settings, open_connection, clock()
        )

    async def shop_answer_prices(request: Request) -> Response:
        return await shop_pages.post_prices(request, settings, open_connection, clock())

    async def shop_save_box(request: Request) -> Response:
        return await shop_pages.post_box(
            request, settings, open_connection, clock(), make_rng()
        )

    async def shop_remove_box(request: Request) -> Response:
        return await shop_pages.post_box_removal(
            request, settings, open_connection, clock(), make_rng()
        )

    async def shop_orders_page(request: Request) -> Response:
        return await shop_orders.page(request, settings, open_connection, clock())

    async def shop_label(request: Request) -> Response:
        return await shop_orders.label(request, settings, open_connection, clock())

    async def shop_answer_order(request: Request) -> Response:
        return await shop_orders.post_answer(
            request, settings, open_connection, clock(), make_rng()
        )

    async def shop_cancel_order(request: Request) -> Response:
        return await shop_orders.post_cancel(
            request, settings, open_connection, clock(), make_rng()
        )

    async def shop_sell_again(request: Request) -> Response:
        return await shop_orders.post_sell_again(
            request, settings, open_connection, clock()
        )

    async def shop_ask_copy(request: Request) -> Response:
        return await shop_orders.post_copy(
            request, settings, open_connection, clock(), make_rng()
        )

    async def shop_address_page(request: Request) -> Response:
        return await shop_address.page(request, settings, open_connection, clock())

    async def shop_ask_address(request: Request) -> Response:
        return await shop_address.post_address(
            request, settings, open_connection, clock(), make_rng()
        )

    async def shop_look_at_address(request: Request) -> Response:
        return await shop_address.post_step(
            request, "look", settings, open_connection, clock(), make_rng()
        )

    async def shop_remove_address(request: Request) -> Response:
        return await shop_address.post_step(
            request, "remove", settings, open_connection, clock(), make_rng()
        )

    async def host_certificate(request: Request) -> Response:
        return await may_have_certificate(request, settings, open_connection)

    async def healthz(request: Request) -> Response:
        return PlainTextResponse("ok\n", headers={"Cache-Control": "no-store"})

    async def shop_keeping_page(request: Request) -> Response:
        return await shop_keeping.page(request, settings, open_connection, clock())

    async def shop_choose_keeping(request: Request) -> Response:
        return await shop_keeping.post_keeping(
            request, settings, open_connection, clock(), make_rng()
        )

    async def shop_selling_page(request: Request) -> Response:
        return await shop_selling.page(request, settings, open_connection, clock())

    async def shop_make_key(request: Request) -> Response:
        return await shop_selling.post_step(
            request, "key", settings, open_connection, clock(), make_rng()
        )

    async def shop_stop_selling(request: Request) -> Response:
        return await shop_selling.post_step(
            request, "remove", settings, open_connection, clock(), make_rng()
        )

    async def extension_checkout(request: Request) -> Response:
        return await extension.post_checkout(
            request, settings, open_connection, clock(), make_rng()
        )

    async def extension_standing(request: Request) -> Response:
        return await extension.get_checkout(request, settings, open_connection, clock())

    async def shop_quantities_page(request: Request) -> Response:
        return await shop_quantities.page(request, settings, open_connection, clock())

    async def shop_set_quantity(request: Request) -> Response:
        return await shop_quantities.post_quantity(
            request, settings, open_connection, clock(), make_rng()
        )

    async def shop_take_back_quantity(request: Request) -> Response:
        return await shop_quantities.post_taking_back(
            request, settings, open_connection, clock(), make_rng()
        )

    async def shop_storefront_page(request: Request) -> Response:
        return await shop_storefront.page(
            request, "storefront", settings, open_connection, clock()
        )

    async def shop_share(request: Request) -> Response:
        return await shop_storefront.page(
            request, "share", settings, open_connection, clock()
        )

    async def shop_move_storefront(request: Request) -> Response:
        return await shop_storefront.post_state(
            request, settings, open_connection, clock()
        )

    async def shop_set_name(request: Request) -> Response:
        return await shop_storefront.post_name(
            request, settings, open_connection, clock()
        )

    async def shop_set_email(request: Request) -> Response:
        return await shop_storefront.post_email(
            request, settings, open_connection, clock()
        )

    async def shop_set_marketplace(request: Request) -> Response:
        return await shop_storefront.post_marketplace(
            request, settings, open_connection, clock()
        )

    async def api_create_checkout_session(request: Request) -> Response:
        return await api.create_checkout_session(
            request, settings, open_connection, clock(), make_rng()
        )

    async def api_get_checkout_session(request: Request) -> Response:
        return await api.get_checkout_session(request, settings, open_connection)

    async def api_create_estimate(request: Request) -> Response:
        return await api.create_estimate(
            request, settings, open_connection, clock(), make_rng()
        )

    async def api_get_order(request: Request) -> Response:
        return await api.get_order(request, settings, open_connection, clock())

    async def api_get_order_label(request: Request) -> Response:
        return await api.get_order_label(request, settings, open_connection)

    async def api_cancel_order(request: Request) -> Response:
        return await api.cancel_order(
            request, settings, open_connection, clock(), make_rng()
        )

    async def api_create_refund(request: Request) -> Response:
        return await api.create_refund(
            request, settings, open_connection, clock(), make_rng()
        )

    async def api_get_refund(request: Request) -> Response:
        return await api.get_refund(request, settings, open_connection)

    async def api_list_returns(request: Request) -> Response:
        return await api.list_returns(request, settings, open_connection, clock())

    async def api_get_return(request: Request) -> Response:
        return await api.get_return(request, settings, open_connection, clock())

    async def api_list_disputes(request: Request) -> Response:
        return await api.list_disputes(request, settings, open_connection, clock())

    async def api_get_dispute(request: Request) -> Response:
        return await api.get_dispute(request, settings, open_connection, clock())

    async def api_get_balance(request: Request) -> Response:
        return await api.get_balance(request, settings, open_connection, clock())

    async def api_list_payouts(request: Request) -> Response:
        return await api.list_payouts(request, settings, open_connection)

    async def api_add_statement(request: Request) -> Response:
        return await api.add_dispute_statement(
            request, settings, open_connection, clock()
        )

    async def api_approve_return(request: Request) -> Response:
        return await api.decide_return(
            request, settings, open_connection, ApproveIn, clock(), make_rng()
        )

    async def api_reject_return(request: Request) -> Response:
        return await api.decide_return(
            request, settings, open_connection, RejectIn, clock(), make_rng()
        )

    async def api_get_merchant(request: Request) -> Response:
        return await api.get_merchant(request, settings, open_connection)

    async def api_merchant_settings(request: Request) -> Response:
        return await api.post_merchant_settings(
            request, settings, open_connection, clock()
        )

    async def api_get_returns(request: Request) -> Response:
        return await api.get_returns(request, settings, open_connection, clock())

    async def api_post_returns(request: Request) -> Response:
        return await api.post_returns(
            request, settings, open_connection, clock(), make_rng()
        )

    async def buyer_page(request: Request) -> Response:
        return await buyer.buyer_page(request, settings, open_connection, clock())

    async def buyer_address(request: Request) -> Response:
        return await buyer.post_address(
            request, settings, open_connection, clock(), make_rng()
        )

    async def buyer_refresh(request: Request) -> Response:
        return await buyer.post_refresh(
            request, settings, open_connection, clock(), make_rng()
        )

    async def buyer_pay(request: Request) -> Response:
        return await buyer.post_pay(
            request, settings, open_connection, clock(), make_rng()
        )

    async def buyer_another_way(request: Request) -> Response:
        return await buyer.post_another_way(
            request, settings, open_connection, clock(), make_rng()
        )

    async def buyer_events(request: Request) -> ASGIApp:
        return await buyer.checkout_events(request, settings, open_connection, runtime)

    async def order_page(request: Request) -> Response:
        return await order_pages.order_page(request, settings, open_connection, clock())

    async def order_cancel_page(request: Request) -> Response:
        return await order_pages.cancel_page(request, settings, open_connection)

    async def order_cancel(request: Request) -> Response:
        return await order_pages.post_cancel(
            request, settings, open_connection, clock(), make_rng()
        )

    async def withdraw_page(request: Request) -> Response:
        return await order_return_form.return_page(
            request, "withdraw", settings, open_connection, clock()
        )

    async def post_withdraw(request: Request) -> Response:
        return await order_return_form.post_return(
            request, "withdraw", settings, open_connection, clock(), make_rng()
        )

    async def claim_page(request: Request) -> Response:
        return await order_return_form.return_page(
            request, "claim", settings, open_connection, clock()
        )

    async def post_claim(request: Request) -> Response:
        return await order_return_form.post_return(
            request, "claim", settings, open_connection, clock(), make_rng()
        )

    async def return_label(request: Request) -> Response:
        return await order_return_form.label_route(request, settings, open_connection)

    async def order_events(request: Request) -> ASGIApp:
        return await order_pages.order_events(
            request, settings, open_connection, runtime
        )

    async def invoice_page(request: Request) -> Response:
        return await order_pages.invoice_page(request, settings, open_connection)

    async def invoice_pdf(request: Request) -> Response:
        return await order_pages.invoice_pdf_route(request, settings, open_connection)

    async def credit_note_page(request: Request) -> Response:
        return await order_pages.credit_note_page(request, settings, open_connection)

    async def credit_note_pdf(request: Request) -> Response:
        return await order_pages.credit_note_pdf_route(
            request, settings, open_connection
        )

    async def staff_sign_in_page(request: Request) -> Response:
        return await staff_sign_in.page(request, settings, open_connection, clock())

    async def staff_sign_in_ask(request: Request) -> Response:
        return await staff_sign_in.post_email(
            request, settings, open_connection, send_email, clock(), make_rng()
        )

    async def staff_sign_in_code_page(request: Request) -> Response:
        return staff_sign_in.code_page(request)

    async def staff_sign_in_answer(request: Request) -> Response:
        return await staff_sign_in.post_code(
            request, settings, open_connection, clock(), make_rng()
        )

    async def staff_sign_out(request: Request) -> Response:
        return await staff_sign_in.post_sign_out(request, settings, open_connection)

    async def staff_quote_page(request: Request) -> Response:
        now = clock()
        visitor = await staff_sign_in.staff_visitor(
            request, settings, open_connection, now
        )
        if isinstance(visitor, Response):
            return visitor
        return await staff_markets.quote_page(request, url, open_connection, now)

    async def staff_answers_page(request: Request) -> Response:
        now = clock()
        visitor = await staff_sign_in.staff_visitor(
            request, settings, open_connection, now
        )
        if isinstance(visitor, Response):
            return visitor
        return await staff_markets.answers_page(url, open_connection, now)

    async def staff_data_page(request: Request) -> Response:
        now = clock()
        visitor = await staff_sign_in.staff_visitor(
            request, settings, open_connection, now
        )
        if isinstance(visitor, Response):
            return visitor
        return await staff_markets.data_page(request, url, open_connection, now)

    async def staff_sessions_page(request: Request) -> Response:
        now = clock()
        visitor = await staff_sign_in.staff_visitor(
            request, settings, open_connection, now
        )
        if isinstance(visitor, Response):
            return visitor
        return await staff_markets.sessions_page(url, open_connection, now)

    async def staff_session_page(request: Request) -> Response:
        visitor = await staff_sign_in.staff_visitor(
            request, settings, open_connection, clock()
        )
        if isinstance(visitor, Response):
            return visitor
        return await staff_markets.session_page(request, url, open_connection)

    async def staff_ask_vendor(request: Request) -> Response:
        now = clock()
        visitor = await staff_sign_in.staff_visitor(
            request, settings, open_connection, now
        )
        if isinstance(visitor, Response):
            return visitor
        return await staff_markets.ask_vendor(
            request, url, open_connection, visitor.actor, now, make_rng()
        )

    async def staff_ask_carrier(request: Request) -> Response:
        now = clock()
        visitor = await staff_sign_in.staff_visitor(
            request, settings, open_connection, now
        )
        if isinstance(visitor, Response):
            return visitor
        return await staff_markets.ask_carrier(
            request, url, open_connection, visitor.actor, now, make_rng()
        )

    async def staff_refunds_page(request: Request) -> Response:
        visitor = await staff_sign_in.staff_visitor(
            request, settings, open_connection, clock()
        )
        if isinstance(visitor, Response):
            return visitor
        return await staff_refunds.page(url, open_connection)

    async def staff_one_refund(request: Request) -> Response:
        visitor = await staff_sign_in.staff_visitor(
            request, settings, open_connection, clock()
        )
        if isinstance(visitor, Response):
            return visitor
        return await staff_refunds.refund_page(request, url, open_connection)

    async def staff_refund_again(request: Request) -> Response:
        now = clock()
        visitor = await staff_sign_in.staff_visitor(
            request, settings, open_connection, now
        )
        if isinstance(visitor, Response):
            return visitor
        return await staff_refunds.again(
            request, url, open_connection, visitor.actor, now, make_rng()
        )

    async def staff_disputes_page(request: Request) -> Response:
        now = clock()
        visitor = await staff_sign_in.staff_visitor(
            request, settings, open_connection, now
        )
        if isinstance(visitor, Response):
            return visitor
        return await staff_disputes.page(url, open_connection, now)

    async def staff_one_dispute(request: Request) -> Response:
        now = clock()
        visitor = await staff_sign_in.staff_visitor(
            request, settings, open_connection, now
        )
        if isinstance(visitor, Response):
            return visitor
        return await staff_disputes.dispute_page(request, url, open_connection, now)

    async def staff_dispute_evidence(request: Request) -> Response:
        now = clock()
        visitor = await staff_sign_in.staff_visitor(
            request, settings, open_connection, now
        )
        if isinstance(visitor, Response):
            return visitor
        return await staff_disputes.answer(
            request,
            url,
            open_connection,
            staff_disputes.EvidenceForm,
            visitor.actor,
            now,
            make_rng(),
        )

    async def staff_accept_dispute(request: Request) -> Response:
        now = clock()
        visitor = await staff_sign_in.staff_visitor(
            request, settings, open_connection, now
        )
        if isinstance(visitor, Response):
            return visitor
        return await staff_disputes.answer(
            request,
            url,
            open_connection,
            staff_disputes.AcceptForm,
            visitor.actor,
            now,
            make_rng(),
        )

    async def staff_decide_dispute(request: Request) -> Response:
        now = clock()
        visitor = await staff_sign_in.staff_visitor(
            request, settings, open_connection, now
        )
        if isinstance(visitor, Response):
            return visitor
        return await staff_disputes.decide(
            request, url, open_connection, visitor.actor, now, make_rng()
        )

    async def staff_returns_page(request: Request) -> Response:
        now = clock()
        visitor = await staff_sign_in.staff_visitor(
            request, settings, open_connection, now
        )
        if isinstance(visitor, Response):
            return visitor
        return await staff_returns.page(url, open_connection, now)

    async def staff_one_return(request: Request) -> Response:
        now = clock()
        visitor = await staff_sign_in.staff_visitor(
            request, settings, open_connection, now
        )
        if isinstance(visitor, Response):
            return visitor
        return await staff_returns.return_page(request, url, open_connection, now)

    async def staff_decide_return(request: Request) -> Response:
        now = clock()
        visitor = await staff_sign_in.staff_visitor(
            request, settings, open_connection, now
        )
        if isinstance(visitor, Response):
            return visitor
        return await staff_returns.decide(
            request, url, open_connection, visitor.actor, now, make_rng()
        )

    async def staff_settlement_accounts(request: Request) -> Response:
        visitor = await staff_sign_in.staff_visitor(
            request, settings, open_connection, clock()
        )
        if isinstance(visitor, Response):
            return visitor
        return await staff_settlement.accounts_page(url, open_connection)

    async def staff_settlement_account(request: Request) -> Response:
        now = clock()
        visitor = await staff_sign_in.staff_visitor(
            request, settings, open_connection, now
        )
        if isinstance(visitor, Response):
            return visitor
        return await staff_settlement.account_page(request, url, open_connection, now)

    async def staff_settlement_resolve(request: Request) -> Response:
        now = clock()
        visitor = await staff_sign_in.staff_visitor(
            request, settings, open_connection, now
        )
        if isinstance(visitor, Response):
            return visitor
        return await staff_settlement.resolve(
            request, url, open_connection, visitor.actor, now
        )

    async def staff_settlement_payout_note(request: Request) -> Response:
        now = clock()
        visitor = await staff_sign_in.staff_visitor(
            request, settings, open_connection, now
        )
        if isinstance(visitor, Response):
            return visitor
        return await staff_settlement.note_on_payout(
            request, url, open_connection, visitor.actor, now
        )

    async def staff_bank_accounts(request: Request) -> Response:
        visitor = await staff_sign_in.staff_visitor(
            request, settings, open_connection, clock()
        )
        if isinstance(visitor, Response):
            return visitor
        return await staff_bank.accounts_page(url, open_connection)

    async def staff_bank_account(request: Request) -> Response:
        visitor = await staff_sign_in.staff_visitor(
            request, settings, open_connection, clock()
        )
        if isinstance(visitor, Response):
            return visitor
        return await staff_bank.account_page(request, url, open_connection)

    async def staff_bank_link(request: Request) -> Response:
        now = clock()
        visitor = await staff_sign_in.staff_visitor(
            request, settings, open_connection, now
        )
        if isinstance(visitor, Response):
            return visitor
        return await staff_bank.link_entry(
            request, url, open_connection, visitor.actor, now, make_rng()
        )

    async def staff_bank_note(request: Request) -> Response:
        now = clock()
        visitor = await staff_sign_in.staff_visitor(
            request, settings, open_connection, now
        )
        if isinstance(visitor, Response):
            return visitor
        return await staff_bank.note_on_entry(
            request, url, open_connection, visitor.actor, now
        )

    async def staff_payout_merchants(request: Request) -> Response:
        now = clock()
        visitor = await staff_sign_in.staff_visitor(
            request, settings, open_connection, now
        )
        if isinstance(visitor, Response):
            return visitor
        return await staff_payouts.merchants_page(url, open_connection, now)

    async def staff_payout_merchant(request: Request) -> Response:
        now = clock()
        visitor = await staff_sign_in.staff_visitor(
            request, settings, open_connection, now
        )
        if isinstance(visitor, Response):
            return visitor
        return await staff_payouts.merchant_page(request, url, open_connection, now)

    async def staff_payout_terms(request: Request) -> Response:
        now = clock()
        visitor = await staff_sign_in.staff_visitor(
            request, settings, open_connection, now
        )
        if isinstance(visitor, Response):
            return visitor
        return await staff_payout_settings.post_terms(
            request, url, open_connection, visitor.actor, now, make_rng()
        )

    async def staff_payout_destination(request: Request) -> Response:
        now = clock()
        visitor = await staff_sign_in.staff_visitor(
            request, settings, open_connection, now
        )
        if isinstance(visitor, Response):
            return visitor
        return await staff_payout_settings.post_destination(
            request,
            url,
            settings.secret_keys,
            open_connection,
            visitor.actor,
            now,
            make_rng(),
        )

    async def staff_one_payout(request: Request) -> Response:
        now = clock()
        visitor = await staff_sign_in.staff_visitor(
            request, settings, open_connection, now
        )
        if isinstance(visitor, Response):
            return visitor
        return await staff_payout.page(request, url, open_connection, now)

    async def staff_payout_approve(request: Request) -> Response:
        now = clock()
        visitor = await staff_sign_in.staff_visitor(
            request, settings, open_connection, now
        )
        if isinstance(visitor, Response):
            return visitor
        return await staff_payout.post_approve(
            request, url, open_connection, visitor.actor, now, make_rng()
        )

    async def staff_payout_refuse(request: Request) -> Response:
        now = clock()
        visitor = await staff_sign_in.staff_visitor(
            request, settings, open_connection, now
        )
        if isinstance(visitor, Response):
            return visitor
        return await staff_payout.post_refuse(
            request, url, open_connection, visitor.actor, now, make_rng()
        )

    async def staff_payout_look_again(request: Request) -> Response:
        now = clock()
        visitor = await staff_sign_in.staff_visitor(
            request, settings, open_connection, now
        )
        if isinstance(visitor, Response):
            return visitor
        return await staff_payout.post_look_again(
            request, url, open_connection, visitor.actor, now, make_rng()
        )

    async def staff_payout_give_up(request: Request) -> Response:
        now = clock()
        visitor = await staff_sign_in.staff_visitor(
            request, settings, open_connection, now
        )
        if isinstance(visitor, Response):
            return visitor
        return await staff_payout.post_give_up(
            request, url, open_connection, visitor.actor, now, make_rng()
        )

    async def staff_payout_look_for_money(request: Request) -> Response:
        now = clock()
        visitor = await staff_sign_in.staff_visitor(
            request, settings, open_connection, now
        )
        if isinstance(visitor, Response):
            return visitor
        return await staff_payout.post_look_for_money(
            request, url, open_connection, visitor.actor, now, make_rng()
        )

    async def staff_payout_look_for_conversion(request: Request) -> Response:
        now = clock()
        visitor = await staff_sign_in.staff_visitor(
            request, settings, open_connection, now
        )
        if isinstance(visitor, Response):
            return visitor
        return await staff_payout.post_look_for_conversion(
            request, url, open_connection, visitor.actor, now, make_rng()
        )

    async def staff_payout_give_up_conversion(request: Request) -> Response:
        now = clock()
        visitor = await staff_sign_in.staff_visitor(
            request, settings, open_connection, now
        )
        if isinstance(visitor, Response):
            return visitor
        return await staff_payout.post_give_up_conversion(
            request, url, open_connection, visitor.actor, now, make_rng()
        )

    async def staff_carrier_invoices_page(request: Request) -> Response:
        visitor = await staff_sign_in.staff_visitor(
            request, settings, open_connection, clock()
        )
        if isinstance(visitor, Response):
            return visitor
        return await staff_carrier_invoices.page(request, url, open_connection)

    async def staff_upload_carrier_invoices(request: Request) -> Response:
        now = clock()
        visitor = await staff_sign_in.staff_visitor(
            request, settings, open_connection, now
        )
        if isinstance(visitor, Response):
            return visitor
        return await staff_carrier_invoices.upload(
            request, url, open_connection, visitor.actor, now, make_rng()
        )

    async def staff_one_carrier_invoice(request: Request) -> Response:
        visitor = await staff_sign_in.staff_visitor(
            request, settings, open_connection, clock()
        )
        if isinstance(visitor, Response):
            return visitor
        return await staff_carrier_invoice.page(request, url, open_connection)

    async def staff_link_carrier_line(request: Request) -> Response:
        now = clock()
        visitor = await staff_sign_in.staff_visitor(
            request, settings, open_connection, now
        )
        if isinstance(visitor, Response):
            return visitor
        return await staff_carrier_invoice.link(
            request, url, open_connection, visitor.actor, now, make_rng()
        )

    async def staff_take_carrier_line(request: Request) -> Response:
        now = clock()
        visitor = await staff_sign_in.staff_visitor(
            request, settings, open_connection, now
        )
        if isinstance(visitor, Response):
            return visitor
        return await staff_carrier_invoice.take(
            request, url, open_connection, visitor.actor, now, make_rng()
        )

    async def staff_carrier_differences(request: Request) -> Response:
        visitor = await staff_sign_in.staff_visitor(
            request, settings, open_connection, clock()
        )
        if isinstance(visitor, Response):
            return visitor
        return await staff_carrier_cases.cases_page(request, url, open_connection)

    async def staff_take_small_differences(request: Request) -> Response:
        now = clock()
        visitor = await staff_sign_in.staff_visitor(
            request, settings, open_connection, now
        )
        if isinstance(visitor, Response):
            return visitor
        return await staff_carrier_cases.take_small(
            request, url, open_connection, visitor.actor, now
        )

    async def staff_carrier_difference(request: Request) -> Response:
        visitor = await staff_sign_in.staff_visitor(
            request, settings, open_connection, clock()
        )
        if isinstance(visitor, Response):
            return visitor
        return await staff_carrier_cases.case_page(request, url, open_connection)

    async def staff_decide_difference(request: Request) -> Response:
        now = clock()
        visitor = await staff_sign_in.staff_visitor(
            request, settings, open_connection, now
        )
        if isinstance(visitor, Response):
            return visitor
        return await staff_carrier_cases.decide_case(
            request, url, open_connection, visitor.actor, now, make_rng()
        )

    async def staff_carrier_unbilled(request: Request) -> Response:
        now = clock()
        visitor = await staff_sign_in.staff_visitor(
            request, settings, open_connection, now
        )
        if isinstance(visitor, Response):
            return visitor
        return await staff_carrier_cases.unbilled_page(
            request, url, open_connection, now
        )

    async def staff_merchants_page(request: Request) -> Response:
        visitor = await staff_sign_in.staff_visitor(
            request, settings, open_connection, clock()
        )
        if isinstance(visitor, Response):
            return visitor
        return await staff_merchants.page(settings, open_connection)

    async def staff_one_merchant(request: Request) -> Response:
        visitor = await staff_sign_in.staff_visitor(
            request, settings, open_connection, clock()
        )
        if isinstance(visitor, Response):
            return visitor
        return await staff_merchants.merchant_page(request, settings, open_connection)

    async def staff_ask_copy(request: Request) -> Response:
        now = clock()
        visitor = await staff_sign_in.staff_visitor(
            request, settings, open_connection, now
        )
        if isinstance(visitor, Response):
            return visitor
        return await staff_merchants.post_copy(
            request, settings, open_connection, visitor.actor, now, make_rng()
        )

    async def staff_settle_merchant(request: Request) -> Response:
        now = clock()
        visitor = await staff_sign_in.staff_visitor(
            request, settings, open_connection, now
        )
        if isinstance(visitor, Response):
            return visitor
        return await staff_merchants.post_merchant(
            request, settings, open_connection, visitor.actor, now, make_rng()
        )

    async def staff_give_access(request: Request) -> Response:
        now = clock()
        visitor = await staff_sign_in.staff_visitor(
            request, settings, open_connection, now
        )
        if isinstance(visitor, Response):
            return visitor
        return await staff_merchants.post_person(
            request, settings, open_connection, visitor.actor, now, make_rng()
        )

    async def staff_end_access(request: Request) -> Response:
        now = clock()
        visitor = await staff_sign_in.staff_visitor(
            request, settings, open_connection, now
        )
        if isinstance(visitor, Response):
            return visitor
        return await staff_merchants.post_person_end(
            request, settings, open_connection, visitor.actor, now
        )

    async def staff_classifications_page(request: Request) -> Response:
        visitor = await staff_sign_in.staff_visitor(
            request, settings, open_connection, clock()
        )
        if isinstance(visitor, Response):
            return visitor
        return await staff_classifications.page(request, url, open_connection)

    async def staff_classify(request: Request) -> Response:
        now = clock()
        visitor = await staff_sign_in.staff_visitor(
            request, settings, open_connection, now
        )
        if isinstance(visitor, Response):
            return visitor
        return await staff_classifications.set_code(
            request, url, open_connection, visitor.actor, now, make_rng()
        )

    async def staff_products_page(request: Request) -> Response:
        visitor = await staff_sign_in.staff_visitor(
            request, settings, open_connection, clock()
        )
        if isinstance(visitor, Response):
            return visitor
        return await staff_products.page(request, url, open_connection)

    async def staff_compare_shop(request: Request) -> Response:
        now = clock()
        visitor = await staff_sign_in.staff_visitor(
            request, settings, open_connection, now
        )
        if isinstance(visitor, Response):
            return visitor
        return await staff_products.compare_shop(
            request, url, open_connection, visitor.actor, now, make_rng()
        )

    async def staff_one_product(request: Request) -> Response:
        now = clock()
        visitor = await staff_sign_in.staff_visitor(
            request, settings, open_connection, now
        )
        if isinstance(visitor, Response):
            return visitor
        return await staff_products.product_page(
            request, url, settings.environment, open_connection, now
        )

    async def staff_classify_product(request: Request) -> Response:
        now = clock()
        visitor = await staff_sign_in.staff_visitor(
            request, settings, open_connection, now
        )
        if isinstance(visitor, Response):
            return visitor
        return await staff_products.set_code(
            request, url, open_connection, visitor.actor, now, make_rng()
        )

    async def staff_choose_category(request: Request) -> Response:
        now = clock()
        visitor = await staff_sign_in.staff_visitor(
            request, settings, open_connection, now
        )
        if isinstance(visitor, Response):
            return visitor
        return await staff_products.set_category(
            request, url, open_connection, visitor.actor, now
        )

    async def staff_ask_prices(request: Request) -> Response:
        now = clock()
        visitor = await staff_sign_in.staff_visitor(
            request, settings, open_connection, now
        )
        if isinstance(visitor, Response):
            return visitor
        return await staff_products.ask_prices(
            request,
            url,
            settings.environment,
            open_connection,
            visitor.actor,
            now,
            make_rng(),
        )

    async def staff_shipments_page(request: Request) -> Response:
        now = clock()
        visitor = await staff_sign_in.staff_visitor(
            request, settings, open_connection, now
        )
        if isinstance(visitor, Response):
            return visitor
        return await staff_shipments.page(request, url, open_connection, now)

    async def staff_one_shipment(request: Request) -> Response:
        now = clock()
        visitor = await staff_sign_in.staff_visitor(
            request, settings, open_connection, now
        )
        if isinstance(visitor, Response):
            return visitor
        return await staff_shipment.page(request, url, open_connection, now)

    async def staff_preview_correction(request: Request) -> Response:
        now = clock()
        visitor = await staff_sign_in.staff_visitor(
            request, settings, open_connection, now
        )
        if isinstance(visitor, Response):
            return visitor
        return await staff_shipment.preview(
            request, url, open_connection, visitor.actor, now
        )

    async def staff_cancel_shipment(request: Request) -> Response:
        now = clock()
        visitor = await staff_sign_in.staff_visitor(
            request, settings, open_connection, now
        )
        if isinstance(visitor, Response):
            return visitor
        return await staff_shipment.post_cancel(
            request, url, open_connection, visitor.actor, now, make_rng()
        )

    async def staff_refund_undelivered(request: Request) -> Response:
        now = clock()
        visitor = await staff_sign_in.staff_visitor(
            request, settings, open_connection, now
        )
        if isinstance(visitor, Response):
            return visitor
        return await staff_shipment.post_refund(
            request, url, open_connection, visitor.actor, now, make_rng()
        )

    async def staff_correct_shipment(request: Request) -> Response:
        now = clock()
        visitor = await staff_sign_in.staff_visitor(
            request, settings, open_connection, now
        )
        if isinstance(visitor, Response):
            return visitor
        return await staff_shipment.post_correction(
            request, url, open_connection, visitor.actor, now, make_rng()
        )

    async def staff_book_again(request: Request) -> Response:
        now = clock()
        visitor = await staff_sign_in.staff_visitor(
            request, settings, open_connection, now
        )
        if isinstance(visitor, Response):
            return visitor
        return await staff_shipments.book(
            request, url, open_connection, visitor.actor, now, make_rng()
        )

    async def staff_poll_again(request: Request) -> Response:
        now = clock()
        visitor = await staff_sign_in.staff_visitor(
            request, settings, open_connection, now
        )
        if isinstance(visitor, Response):
            return visitor
        return await staff_shipments.poll(
            request, url, open_connection, visitor.actor, now, make_rng()
        )

    async def storefront_pick_country(request: Request) -> Response:
        return await storefront.pick_country(
            request, settings, open_connection, clock()
        )

    async def storefront_home(request: Request) -> Response:
        return await storefront.home(request, settings, open_connection, clock())

    async def storefront_product(request: Request) -> Response:
        return await storefront.one_product(request, settings, open_connection, clock())

    async def storefront_cart(request: Request) -> Response:
        return await storefront.show_cart(request, settings, open_connection, clock())

    async def storefront_set_line(request: Request) -> Response:
        return await storefront.post_line(
            request, settings, open_connection, clock(), make_rng()
        )

    async def storefront_total(request: Request) -> Response:
        return await storefront.post_total(
            request, settings, open_connection, clock(), make_rng()
        )

    async def storefront_checkout(request: Request) -> Response:
        return await storefront.post_checkout(
            request, settings, open_connection, clock(), make_rng()
        )

    async def storefront_terms(request: Request) -> Response:
        return await storefront.info(
            request, "terms", settings, open_connection, clock()
        )

    async def storefront_returns(request: Request) -> Response:
        return await storefront.info(
            request, "returns", settings, open_connection, clock()
        )

    async def storefront_contact(request: Request) -> Response:
        return await storefront.info(
            request, "contact", settings, open_connection, clock()
        )

    async def sign_in_page(request: Request) -> Response:
        return await sign_in.page(request, settings, open_connection, clock())

    async def sign_in_ask(request: Request) -> Response:
        return await sign_in.post_email(
            request, settings, open_connection, send_email, clock(), make_rng()
        )

    async def sign_in_code_page(request: Request) -> Response:
        return sign_in.code_page(request)

    async def sign_in_answer(request: Request) -> Response:
        return await sign_in.post_code(
            request, settings, open_connection, clock(), make_rng()
        )

    async def sign_out(request: Request) -> Response:
        return await sign_in.post_sign_out(request, settings, open_connection)

    async def merchant_home(request: Request) -> Response:
        return await sign_in.home(request, settings, open_connection, clock())

    async def merchant_people(request: Request) -> Response:
        return await shop_people.page(request, settings, open_connection, clock())

    async def merchant_add_person(request: Request) -> Response:
        return await shop_people.post_person(
            request, settings, open_connection, clock(), make_rng()
        )

    async def merchant_end_person(request: Request) -> Response:
        return await shop_people.post_person_end(
            request, settings, open_connection, clock()
        )

    # A merchant's pages, below each of the two addresses they have.
    merchant_pages: list[BaseRoute] = [
        _get("/products", shop_products),
        _get("/products/{product_id}", shop_one_product),
        _post("/products/{product_id}/own", shop_set_own),
        _post("/products/{product_id}/ask", shop_ask),
        _get("/defaults", shop_defaults),
        _post("/defaults", shop_set_defaults),
        _post("/makers", shop_add_maker),
        _post("/type-weights", shop_set_type_weight),
        _post("/prices", shop_answer_prices),
        _get("/boxes", shop_boxes),
        _post("/boxes", shop_save_box),
        _post("/boxes/remove", shop_remove_box),
        _get("/orders", shop_orders_page),
        _post("/orders/sell-again", shop_sell_again),
        _get("/orders/{order_id}/label", shop_label),
        _post("/orders/{order_id}/answer", shop_answer_order),
        _post("/orders/{order_id}/cancel", shop_cancel_order),
        _post("/orders/{order_id}/copy", shop_ask_copy),
        _get("/keeping", shop_keeping_page),
        _post("/keeping", shop_choose_keeping),
        _get("/selling", shop_selling_page),
        _post("/selling/key", shop_make_key),
        _post("/selling/remove", shop_stop_selling),
        _get("/address", shop_address_page),
        _post("/address", shop_ask_address),
        _post("/address/look", shop_look_at_address),
        _post("/address/remove", shop_remove_address),
        _get("/quantities", shop_quantities_page),
        _post("/quantities", shop_set_quantity),
        _post("/quantities/remove", shop_take_back_quantity),
        _get("/storefront", shop_storefront_page),
        _post("/storefront/state", shop_move_storefront),
        _post("/storefront/name", shop_set_name),
        _post("/storefront/email", shop_set_email),
        _post("/storefront/marketplace", shop_set_marketplace),
        _get("/share", shop_share),
    ]
    # A storefront's host has these pages alone, plain and under a preview's link.
    storefront_pages: list[BaseRoute] = [
        _get("/", storefront_pick_country),
        _get("/products/{product_id}", storefront_pick_country),
        _get("/{language}/{country}", storefront_home),
        _get("/{language}/{country}/products/{product_id}", storefront_product),
        _get("/{language}/{country}/cart", storefront_cart),
        _post("/{language}/{country}/cart/lines", storefront_set_line),
        _post("/{language}/{country}/cart/total", storefront_total),
        _post("/{language}/{country}/cart/checkout", storefront_checkout),
        _get("/{language}/{country}/terms", storefront_terms),
        _get("/{language}/{country}/returns", storefront_returns),
        _get("/{language}/{country}/contact", storefront_contact),
    ]
    # What a buyer opens from us, at our host or its merchant's own.
    buyer_pages: list[Route] = [
        # The buyer's checkout page: its link is its own bearer token.
        _get("/c/{session_id}", buyer_page),
        _post("/c/{session_id}/address", buyer_address),
        _post("/c/{session_id}/refresh", buyer_refresh),
        _post("/c/{session_id}/pay", buyer_pay),
        _post("/c/{session_id}/pay-another-way", buyer_another_way),
        _get("/c/{session_id}/events", buyer_events),
        # The buyer's order page and invoice: its token is the bearer secret.
        _get("/o/{token}", order_page),
        _get("/o/{token}/events", order_events),
        _get("/o/{token}/cancel", order_cancel_page),
        _post("/o/{token}/cancel", order_cancel),
        _get("/o/{token}/withdraw", withdraw_page),
        _post("/o/{token}/withdraw", post_withdraw),
        _get("/o/{token}/claim", claim_page),
        _post("/o/{token}/claim", post_claim),
        _get("/o/{token}/returns/{number}/label.pdf", return_label),
        _get("/o/{token}/invoice", invoice_page),
        _get("/o/{token}/invoice.pdf", invoice_pdf),
        # The PDF first: the page's path would take its name too.
        _get("/o/{token}/credit-notes/{number}.pdf", credit_note_pdf),
        _get("/o/{token}/credit-notes/{number}", credit_note_page),
    ]
    checkout_pages: list[Route] = []
    for buyers in buyer_pages:
        own = of_its_merchant(buyers.endpoint, settings, open_connection)
        checkout_pages.append(Route(buyers.path, own, methods=buyers.methods))
    static = Mount(
        "/static", StaticFiles(directory=STATIC_DIR, check_dir=False), name="static"
    )
    storefronts = Starlette(
        routes=[
            static,
            _get("/.well-known/merchant-address", open_page),
            # Before the pages: `/{language}/{country}` would take it.
            _get("/brand/{color}.css", storefront.brand_stylesheet),
            Mount("/preview/{token}", routes=storefront_pages),
            *storefront_pages,
        ]
    )
    checkouts = Starlette(
        routes=[
            static,
            Route(SCRIPT_PATH, sync_js_response),
            _get("/.well-known/merchant-address", open_page),
            *checkout_pages,
        ]
    )

    routes: list[BaseRoute] = [
        _get("/healthz", healthz),
        Route(SCRIPT_PATH, sync_js_response),
        _post("/webhooks/psp/{account_id}", psp_webhook),
        _post("/webhooks/carrier/{account_id}", carrier_webhook),
        _post("/webhooks/rail/{account_id}", rail_webhook),
        _post("/webhooks/shop/{app_id}", shop_webhook),
        # Asked by what fetches the certificates of merchants' own addresses.
        _get("/hosts/certificate", host_certificate),
        # A merchant that signs in to us.
        _get("/sign-in", sign_in_page),
        _post("/sign-in", sign_in_ask),
        _get("/sign-in/{code_id}", sign_in_code_page),
        _post("/sign-in/{code_id}", sign_in_answer),
        _post("/sign-out", sign_out),
        _get("/merchant", merchant_home),
        # Our app in a shop's admin: the shell without data, then every other with the
        # platform's session as the bearer.
        _get("/shops/{app_id}", shop_shell),
        _post("/shops/{app_id}/open", open_shop_app),
        Mount("/shops/{app_id}", routes=merchant_pages),
        # The same pages, signed in to us, and who else may.
        _get("/merchant/{place}/people", merchant_people),
        _post("/merchant/{place}/people", merchant_add_person),
        _post("/merchant/{place}/people/end", merchant_end_person),
        Mount("/merchant/{place}", routes=merchant_pages),
        # The merchant API, in every environment: each has its own keys.
        _post("/v1/checkout_sessions", api_create_checkout_session),
        _get("/v1/checkout_sessions/{session_id}", api_get_checkout_session),
        _post("/v1/estimates", api_create_estimate),
        _get("/v1/orders/{order_id}", api_get_order),
        _get("/v1/orders/{order_id}/label", api_get_order_label),
        _post("/v1/orders/{order_id}/cancel", api_cancel_order),
        _post("/v1/refunds", api_create_refund),
        _get("/v1/refunds/{refund_id}", api_get_refund),
        _get("/v1/returns", api_list_returns),
        _get("/v1/returns/{return_id}", api_get_return),
        _post("/v1/returns/{return_id}/approve", api_approve_return),
        _post("/v1/returns/{return_id}/reject", api_reject_return),
        _get("/v1/merchant", api_get_merchant),
        _post("/v1/merchant/settings", api_merchant_settings),
        _get("/v1/balance", api_get_balance),
        _get("/v1/payouts", api_list_payouts),
        _get("/v1/disputes", api_list_disputes),
        _get("/v1/disputes/{dispute_id}", api_get_dispute),
        _post("/v1/disputes/{dispute_id}/statements", api_add_statement),
        _get("/v1/merchant/returns", api_get_returns),
        _post("/v1/merchant/returns", api_post_returns),
        # Our extension in a merchant's own shop.
        _post("/extension/v1/checkouts", extension_checkout),
        _get("/extension/v1/checkouts/{session_id}", extension_standing),
        *buyer_pages,
        # Stylesheets and compiled scripts (static/js/ comes from ts/).
        static,
    ]
    # Staff pages, behind two-factor staff sign-in outside dev
    # (docs/design-sign-in.md §6).
    routes.extend(
        [
            _get("/staff/sign-in", staff_sign_in_page),
            _post("/staff/sign-in", staff_sign_in_ask),
            _get("/staff/sign-in/{code_id}", staff_sign_in_code_page),
            _post("/staff/sign-in/{code_id}", staff_sign_in_answer),
            _post("/staff/sign-out", staff_sign_out),
            _get("/staff/markets", staff_quote_page),
            _get("/staff/markets/answers", staff_answers_page),
            _get("/staff/markets/data", staff_data_page),
            _get("/staff/markets/sessions", staff_sessions_page),
            _get("/staff/markets/sessions/{session_id}", staff_session_page),
            _post("/staff/markets/duty_lookups", staff_ask_vendor),
            _post("/staff/markets/shipping_prices", staff_ask_carrier),
            _get("/staff/refunds", staff_refunds_page),
            _get("/staff/refunds/{refund_id}", staff_one_refund),
            _post("/staff/refunds/{refund_id}/again", staff_refund_again),
            _get("/staff/disputes", staff_disputes_page),
            _get("/staff/disputes/{dispute_id}", staff_one_dispute),
            _post("/staff/disputes/{dispute_id}/evidence", staff_dispute_evidence),
            _post("/staff/disputes/{dispute_id}/accept", staff_accept_dispute),
            _post("/staff/disputes/{dispute_id}/decide", staff_decide_dispute),
            _get("/staff/returns", staff_returns_page),
            _get("/staff/returns/{return_id}", staff_one_return),
            _post("/staff/returns/{return_id}", staff_decide_return),
            _get("/staff/settlement", staff_settlement_accounts),
            _get("/staff/settlement/{account_id:uuid}", staff_settlement_account),
            _post(
                "/staff/settlement/{account_id:uuid}/exceptions/{exception_id:uuid}",
                staff_settlement_resolve,
            ),
            _post(
                "/staff/settlement/{account_id:uuid}/payouts/{payout_id:uuid}/note",
                staff_settlement_payout_note,
            ),
            _get("/staff/merchants", staff_merchants_page),
            _get("/staff/merchants/{merchant_id}", staff_one_merchant),
            _post("/staff/merchants/{merchant_id}", staff_settle_merchant),
            _post("/staff/merchants/{merchant_id}/copy", staff_ask_copy),
            _post("/staff/merchants/{merchant_id}/people", staff_give_access),
            _post("/staff/merchants/{merchant_id}/people/end", staff_end_access),
            _get("/staff/classifications", staff_classifications_page),
            _post("/staff/classifications", staff_classify),
            _get("/staff/products", staff_products_page),
            _post("/staff/products/compare", staff_compare_shop),
            _get("/staff/products/{product_id}", staff_one_product),
            _post("/staff/products/{product_id}/classify", staff_classify_product),
            _post("/staff/products/{product_id}/category", staff_choose_category),
            _post("/staff/products/{product_id}/ask", staff_ask_prices),
            _get("/staff/shipments", staff_shipments_page),
            _get("/staff/shipments/{shipment_id}", staff_one_shipment),
            _get("/staff/shipments/{shipment_id}/correct", staff_preview_correction),
            _post("/staff/shipments/{shipment_id}/correct", staff_correct_shipment),
            _post("/staff/shipments/{shipment_id}/cancel", staff_cancel_shipment),
            _post("/staff/shipments/{shipment_id}/refund", staff_refund_undelivered),
            _post("/staff/shipments/{shipment_id}/book", staff_book_again),
            _post("/staff/shipments/{shipment_id}/poll", staff_poll_again),
            _get("/staff/payouts", staff_payout_merchants),
            _get("/staff/payouts/{merchant_id}", staff_payout_merchant),
            _post("/staff/payouts/{merchant_id}/terms", staff_payout_terms),
            _post("/staff/payouts/{merchant_id}/destination", staff_payout_destination),
            _get("/staff/payout/{payout_id}", staff_one_payout),
            _post("/staff/payout/{payout_id}/approve", staff_payout_approve),
            _post("/staff/payout/{payout_id}/refuse", staff_payout_refuse),
            _post("/staff/payout/{payout_id}/look-again", staff_payout_look_again),
            _post("/staff/payout/{payout_id}/give-up", staff_payout_give_up),
            _post(
                "/staff/payout/{payout_id}/look-for-money",
                staff_payout_look_for_money,
            ),
            _post(
                "/staff/payout/{payout_id}/look-for-conversion",
                staff_payout_look_for_conversion,
            ),
            _post(
                "/staff/payout/{payout_id}/give-up-conversion",
                staff_payout_give_up_conversion,
            ),
            _get("/staff/bank", staff_bank_accounts),
            _get("/staff/bank/{account_id:uuid}", staff_bank_account),
            _post(
                "/staff/bank/{account_id:uuid}/entries/{entry_id:uuid}/link",
                staff_bank_link,
            ),
            _post(
                "/staff/bank/{account_id:uuid}/entries/{entry_id:uuid}/note",
                staff_bank_note,
            ),
            _get("/staff/carrier-invoices", staff_carrier_invoices_page),
            _post("/staff/carrier-invoices", staff_upload_carrier_invoices),
            _get(
                "/staff/carrier-invoices/{invoice_id:uuid}",
                staff_one_carrier_invoice,
            ),
            _post(
                "/staff/carrier-invoices/{invoice_id:uuid}/lines/{line_id:uuid}/link",
                staff_link_carrier_line,
            ),
            _post(
                "/staff/carrier-invoices/{invoice_id:uuid}/lines/{line_id:uuid}/take",
                staff_take_carrier_line,
            ),
            _get("/staff/carrier-differences", staff_carrier_differences),
            _post("/staff/carrier-differences/small", staff_take_small_differences),
            _get(
                "/staff/carrier-differences/{case_id:uuid}",
                staff_carrier_difference,
            ),
            _post("/staff/carrier-differences/{case_id:uuid}", staff_decide_difference),
            _get("/staff/carrier-unbilled", staff_carrier_unbilled),
        ]
    )
    if fakes is not None:
        if settings.environment == Environment.PROD:
            raise FakesInProd("the fakes never run in prod")
        fakes_http = fakes.http

        async def sandbox_page(request: Request) -> Response:
            visitor = await staff_sign_in.staff_visitor(
                request, settings, open_connection, clock()
            )
            if isinstance(visitor, Response):
                return visitor
            return await sandbox.show(request, url, open_connection)

        async def sandbox_settlement(request: Request) -> Response:
            visitor = await staff_sign_in.staff_visitor(
                request, settings, open_connection, clock()
            )
            if isinstance(visitor, Response):
                return visitor
            return await sandbox.cut_settlement(
                request, url, open_connection, fakes_http
            )

        async def sandbox_dispute(request: Request) -> Response:
            visitor = await staff_sign_in.staff_visitor(
                request, settings, open_connection, clock()
            )
            if isinstance(visitor, Response):
                return visitor
            return await sandbox.open_dispute(request, url, open_connection, fakes_http)

        async def sandbox_dispute_end(request: Request) -> Response:
            visitor = await staff_sign_in.staff_visitor(
                request, settings, open_connection, clock()
            )
            if isinstance(visitor, Response):
                return visitor
            return await sandbox.end_dispute(request, url, open_connection, fakes_http)

        async def sandbox_refund(request: Request) -> Response:
            visitor = await staff_sign_in.staff_visitor(
                request, settings, open_connection, clock()
            )
            if isinstance(visitor, Response):
                return visitor
            return await sandbox.end_refund(request, url, open_connection, fakes_http)

        async def sandbox_transfer(request: Request) -> Response:
            visitor = await staff_sign_in.staff_visitor(
                request, settings, open_connection, clock()
            )
            if isinstance(visitor, Response):
                return visitor
            return await sandbox.end_transfer(request, url, open_connection, fakes_http)

        async def sandbox_top_up(request: Request) -> Response:
            visitor = await staff_sign_in.staff_visitor(
                request, settings, open_connection, clock()
            )
            if isinstance(visitor, Response):
                return visitor
            return await sandbox.top_up(request, url, open_connection, fakes_http)

        async def sandbox_settle(request: Request) -> Response:
            visitor = await staff_sign_in.staff_visitor(
                request, settings, open_connection, clock()
            )
            if isinstance(visitor, Response):
                return visitor
            return await sandbox.settle_conversions(
                request, url, open_connection, fakes_http
            )

        async def sandbox_bank_book(request: Request) -> Response:
            visitor = await staff_sign_in.staff_visitor(
                request, settings, open_connection, clock()
            )
            if isinstance(visitor, Response):
                return visitor
            return await sandbox.book_at_bank(request, url, open_connection, fakes_http)

        async def sandbox_carrier_invoice(request: Request) -> Response:
            visitor = await staff_sign_in.staff_visitor(
                request, settings, open_connection, clock()
            )
            if isinstance(visitor, Response):
                return visitor
            return await sandbox.cut_carrier_invoice(
                request, url, open_connection, fakes_http
            )

        routes.extend(
            [
                _get("/_fake/", sandbox_page),
                _post("/_fake/sandbox/settlement", sandbox_settlement),
                _post("/_fake/sandbox/refund", sandbox_refund),
                _post("/_fake/sandbox/dispute", sandbox_dispute),
                _post("/_fake/sandbox/dispute-end", sandbox_dispute_end),
                _post("/_fake/sandbox/transfer", sandbox_transfer),
                _post("/_fake/sandbox/top-up", sandbox_top_up),
                _post("/_fake/sandbox/settle", sandbox_settle),
                _post("/_fake/sandbox/bank-book", sandbox_bank_book),
                _post("/_fake/sandbox/carrier-invoice", sandbox_carrier_invoice),
            ]
        )
        routes.extend(fakes.app.routes)

    @contextlib.asynccontextmanager
    async def app_lifespan(app: Starlette) -> AsyncGenerator[None]:
        async with contextlib.AsyncExitStack() as stack:
            if lifespan is not None:
                await stack.enter_async_context(lifespan(app))
            if runtime is None:
                yield
                return
            if drain_on_signal:
                stack.enter_context(drain_streams_on_shutdown(runtime))
            listener = runtime.tasks["spawn"](
                "live update bridge",
                bridge(
                    runtime.hub,
                    url,
                    live_connect if live_connect is not None else open_connection,
                    runtime.tasks,
                    runtime.sleep,
                    make_rng(),
                ),
            )
            try:
                yield
            finally:
                close_hub(runtime.hub)
                await runtime.tasks["wait_any"](
                    "live update bridge shutdown", [listener]
                )
                runtime.tasks["result"](listener)

    header = csp.policy(mor.psp.registry.browser_origins(settings))
    return by_host(
        settings,
        open_connection,
        HostApps(
            ours=csp.with_policy(
                Starlette(routes=routes, lifespan=app_lifespan), header=header
            ),
            storefronts=csp.with_policy(
                storefronts,
                header=csp.storefront_policy(
                    settings.self_url, mor.shops.registry.image_origins()
                ),
            ),
            checkouts=csp.with_policy(checkouts, header=header),
        ),
    )

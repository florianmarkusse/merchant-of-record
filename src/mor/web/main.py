"""The route table: every route of the web app, in one place.

Outside prod the fakes' routes (under `/_fake/`) and the test setup's page
are part of the same app (design-architecture.md §6, design-test-setup.md §4),
so local development is one web server.
"""

import random
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime

import httpx2
from postgresql_kit.connection import Connect
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import BaseRoute, Mount, Route
from starlette.staticfiles import StaticFiles
from starlette.types import ASGIApp, Lifespan

import mor.psp.registry
import mor.shops.registry
from mor.config import Environment, Settings
from mor.web import (
    api,
    buyer,
    csp,
    order_pages,
    order_return_form,
    sandbox,
    shop_orders,
    shop_pages,
    shop_quantities,
    shop_storefront,
    shops,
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
    storefront,
    webhooks,
)
from mor.web.api_wire import ApproveIn, RejectIn
from mor.web.hosts import by_host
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


def make_app(
    settings: Settings,
    fakes: Fakes | None,
    clock: Callable[[], datetime],
    make_rng: Callable[[], random.Random],
    open_connection: Connect,
    http: httpx2.AsyncClient,
    lifespan: Lifespan[Starlette] | None = None,
) -> ASGIApp:
    """`clock` gives the current time, aware UTC: `datetime.now(UTC)` when
    serving, a controlled one in tests, so time is an argument here too;
    `make_rng` gives a request its random source the same way, and
    `open_connection` how a handler opens its connection: the kit's `connect`,
    or in a parallel fuzzer its scheduler's. `http` is how a handler reaches a
    vendor (`mor.web.shops` alone does)."""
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

    async def buyer_status(request: Request) -> Response:
        return await buyer.get_status(request, settings, open_connection)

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

    async def order_status(request: Request) -> Response:
        return await order_pages.order_status_route(request, settings, open_connection)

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

    async def staff_quote_page(request: Request) -> Response:
        return await staff_markets.quote_page(request, url, open_connection, clock())

    async def staff_answers_page(request: Request) -> Response:
        return await staff_markets.answers_page(url, open_connection, clock())

    async def staff_data_page(request: Request) -> Response:
        return await staff_markets.data_page(request, url, open_connection, clock())

    async def staff_sessions_page(request: Request) -> Response:
        return await staff_markets.sessions_page(url, open_connection, clock())

    async def staff_session_page(request: Request) -> Response:
        return await staff_markets.session_page(request, url, open_connection)

    async def staff_ask_vendor(request: Request) -> Response:
        return await staff_markets.ask_vendor(
            request, url, open_connection, clock(), make_rng()
        )

    async def staff_ask_carrier(request: Request) -> Response:
        return await staff_markets.ask_carrier(
            request, url, open_connection, clock(), make_rng()
        )

    async def staff_refunds_page(request: Request) -> Response:
        return await staff_refunds.page(url, open_connection)

    async def staff_one_refund(request: Request) -> Response:
        return await staff_refunds.refund_page(request, url, open_connection)

    async def staff_refund_again(request: Request) -> Response:
        return await staff_refunds.again(
            request, url, open_connection, clock(), make_rng()
        )

    async def staff_disputes_page(request: Request) -> Response:
        return await staff_disputes.page(url, open_connection, clock())

    async def staff_one_dispute(request: Request) -> Response:
        return await staff_disputes.dispute_page(request, url, open_connection, clock())

    async def staff_dispute_evidence(request: Request) -> Response:
        return await staff_disputes.answer(
            request,
            url,
            open_connection,
            staff_disputes.EvidenceForm,
            clock(),
            make_rng(),
        )

    async def staff_accept_dispute(request: Request) -> Response:
        return await staff_disputes.answer(
            request,
            url,
            open_connection,
            staff_disputes.AcceptForm,
            clock(),
            make_rng(),
        )

    async def staff_decide_dispute(request: Request) -> Response:
        return await staff_disputes.decide(
            request, url, open_connection, clock(), make_rng()
        )

    async def staff_returns_page(request: Request) -> Response:
        return await staff_returns.page(url, open_connection, clock())

    async def staff_one_return(request: Request) -> Response:
        return await staff_returns.return_page(request, url, open_connection, clock())

    async def staff_decide_return(request: Request) -> Response:
        return await staff_returns.decide(
            request, url, open_connection, clock(), make_rng()
        )

    async def staff_settlement_accounts(request: Request) -> Response:
        return await staff_settlement.accounts_page(url, open_connection)

    async def staff_settlement_account(request: Request) -> Response:
        return await staff_settlement.account_page(
            request, url, open_connection, clock()
        )

    async def staff_settlement_resolve(request: Request) -> Response:
        return await staff_settlement.resolve(request, url, open_connection, clock())

    async def staff_settlement_payout_note(request: Request) -> Response:
        return await staff_settlement.note_on_payout(
            request, url, open_connection, clock()
        )

    async def staff_bank_accounts(request: Request) -> Response:
        return await staff_bank.accounts_page(url, open_connection)

    async def staff_bank_account(request: Request) -> Response:
        return await staff_bank.account_page(request, url, open_connection)

    async def staff_bank_link(request: Request) -> Response:
        return await staff_bank.link_entry(
            request, url, open_connection, clock(), make_rng()
        )

    async def staff_bank_note(request: Request) -> Response:
        return await staff_bank.note_on_entry(request, url, open_connection, clock())

    async def staff_payout_merchants(request: Request) -> Response:
        return await staff_payouts.merchants_page(url, open_connection, clock())

    async def staff_payout_merchant(request: Request) -> Response:
        return await staff_payouts.merchant_page(request, url, open_connection, clock())

    async def staff_payout_terms(request: Request) -> Response:
        return await staff_payout_settings.post_terms(
            request, url, open_connection, clock(), make_rng()
        )

    async def staff_payout_destination(request: Request) -> Response:
        return await staff_payout_settings.post_destination(
            request, url, settings.secret_keys, open_connection, clock(), make_rng()
        )

    async def staff_one_payout(request: Request) -> Response:
        return await staff_payout.page(request, url, open_connection, clock())

    async def staff_payout_approve(request: Request) -> Response:
        return await staff_payout.post_approve(
            request, url, open_connection, clock(), make_rng()
        )

    async def staff_payout_refuse(request: Request) -> Response:
        return await staff_payout.post_refuse(
            request, url, open_connection, clock(), make_rng()
        )

    async def staff_payout_look_again(request: Request) -> Response:
        return await staff_payout.post_look_again(
            request, url, open_connection, clock(), make_rng()
        )

    async def staff_payout_give_up(request: Request) -> Response:
        return await staff_payout.post_give_up(
            request, url, open_connection, clock(), make_rng()
        )

    async def staff_payout_look_for_money(request: Request) -> Response:
        return await staff_payout.post_look_for_money(
            request, url, open_connection, clock(), make_rng()
        )

    async def staff_payout_look_for_conversion(request: Request) -> Response:
        return await staff_payout.post_look_for_conversion(
            request, url, open_connection, clock(), make_rng()
        )

    async def staff_payout_give_up_conversion(request: Request) -> Response:
        return await staff_payout.post_give_up_conversion(
            request, url, open_connection, clock(), make_rng()
        )

    async def staff_carrier_invoices_page(request: Request) -> Response:
        return await staff_carrier_invoices.page(request, url, open_connection)

    async def staff_upload_carrier_invoices(request: Request) -> Response:
        return await staff_carrier_invoices.upload(
            request, url, open_connection, clock(), make_rng()
        )

    async def staff_one_carrier_invoice(request: Request) -> Response:
        return await staff_carrier_invoice.page(request, url, open_connection)

    async def staff_link_carrier_line(request: Request) -> Response:
        return await staff_carrier_invoice.link(
            request, url, open_connection, clock(), make_rng()
        )

    async def staff_take_carrier_line(request: Request) -> Response:
        return await staff_carrier_invoice.take(
            request, url, open_connection, clock(), make_rng()
        )

    async def staff_carrier_differences(request: Request) -> Response:
        return await staff_carrier_cases.cases_page(request, url, open_connection)

    async def staff_take_small_differences(request: Request) -> Response:
        return await staff_carrier_cases.take_small(
            request, url, open_connection, clock()
        )

    async def staff_carrier_difference(request: Request) -> Response:
        return await staff_carrier_cases.case_page(request, url, open_connection)

    async def staff_decide_difference(request: Request) -> Response:
        return await staff_carrier_cases.decide_case(
            request, url, open_connection, clock(), make_rng()
        )

    async def staff_carrier_unbilled(request: Request) -> Response:
        return await staff_carrier_cases.unbilled_page(
            request, url, open_connection, clock()
        )

    async def staff_merchants_page(request: Request) -> Response:
        return await staff_merchants.page(settings, open_connection)

    async def staff_one_merchant(request: Request) -> Response:
        return await staff_merchants.merchant_page(request, settings, open_connection)

    async def staff_settle_merchant(request: Request) -> Response:
        return await staff_merchants.post_merchant(
            request, settings, open_connection, clock(), make_rng()
        )

    async def staff_classifications_page(request: Request) -> Response:
        return await staff_classifications.page(request, url, open_connection)

    async def staff_classify(request: Request) -> Response:
        return await staff_classifications.set_code(
            request, url, open_connection, clock(), make_rng()
        )

    async def staff_products_page(request: Request) -> Response:
        return await staff_products.page(request, url, open_connection)

    async def staff_compare_shop(request: Request) -> Response:
        return await staff_products.compare_shop(
            request, url, open_connection, clock(), make_rng()
        )

    async def staff_one_product(request: Request) -> Response:
        return await staff_products.product_page(
            request, url, settings.environment, open_connection, clock()
        )

    async def staff_classify_product(request: Request) -> Response:
        return await staff_products.set_code(
            request, url, open_connection, clock(), make_rng()
        )

    async def staff_choose_category(request: Request) -> Response:
        return await staff_products.set_category(request, url, open_connection, clock())

    async def staff_ask_prices(request: Request) -> Response:
        return await staff_products.ask_prices(
            request, url, settings.environment, open_connection, clock(), make_rng()
        )

    async def staff_shipments_page(request: Request) -> Response:
        return await staff_shipments.page(request, url, open_connection, clock())

    async def staff_one_shipment(request: Request) -> Response:
        return await staff_shipment.page(request, url, open_connection, clock())

    async def staff_preview_correction(request: Request) -> Response:
        return await staff_shipment.preview(request, url, open_connection, clock())

    async def staff_cancel_shipment(request: Request) -> Response:
        return await staff_shipment.post_cancel(
            request, url, open_connection, clock(), make_rng()
        )

    async def staff_refund_undelivered(request: Request) -> Response:
        return await staff_shipment.post_refund(
            request, url, open_connection, clock(), make_rng()
        )

    async def staff_correct_shipment(request: Request) -> Response:
        return await staff_shipment.post_correction(
            request, url, open_connection, clock(), make_rng()
        )

    async def staff_book_again(request: Request) -> Response:
        return await staff_shipments.book(
            request, url, open_connection, clock(), make_rng()
        )

    async def staff_poll_again(request: Request) -> Response:
        return await staff_shipments.poll(
            request, url, open_connection, clock(), make_rng()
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

    # A storefront's host has these pages alone, plain and under a preview's link.
    storefront_pages: list[BaseRoute] = [
        Route("/", storefront_pick_country, methods=["GET"]),
        Route("/products/{product_id}", storefront_pick_country, methods=["GET"]),
        Route("/{language}/{country}", storefront_home, methods=["GET"]),
        Route(
            "/{language}/{country}/products/{product_id}",
            storefront_product,
            methods=["GET"],
        ),
        Route("/{language}/{country}/cart", storefront_cart, methods=["GET"]),
        Route(
            "/{language}/{country}/cart/lines", storefront_set_line, methods=["POST"]
        ),
        Route("/{language}/{country}/cart/total", storefront_total, methods=["POST"]),
        Route(
            "/{language}/{country}/cart/checkout", storefront_checkout, methods=["POST"]
        ),
        Route("/{language}/{country}/terms", storefront_terms, methods=["GET"]),
        Route("/{language}/{country}/returns", storefront_returns, methods=["GET"]),
        Route("/{language}/{country}/contact", storefront_contact, methods=["GET"]),
    ]
    static = Mount(
        "/static", StaticFiles(directory=STATIC_DIR, check_dir=False), name="static"
    )
    storefronts = Starlette(
        routes=[
            static,
            # Before the pages: `/{language}/{country}` would take it.
            Route("/brand/{color}.css", storefront.brand_stylesheet, methods=["GET"]),
            Mount("/preview/{token}", routes=storefront_pages),
            *storefront_pages,
        ]
    )

    routes: list[BaseRoute] = [
        Route("/webhooks/psp/{account_id}", psp_webhook, methods=["POST"]),
        Route("/webhooks/carrier/{account_id}", carrier_webhook, methods=["POST"]),
        Route("/webhooks/rail/{account_id}", rail_webhook, methods=["POST"]),
        Route("/webhooks/shop/{app_id}", shop_webhook, methods=["POST"]),
        # Our app in a shop's admin: the shell without data, then every other with the
        # platform's session as the bearer.
        Route("/shops/{app_id}", shop_shell, methods=["GET"]),
        Route("/shops/{app_id}/open", open_shop_app, methods=["POST"]),
        Route("/shops/{app_id}/products", shop_products, methods=["GET"]),
        Route(
            "/shops/{app_id}/products/{product_id}", shop_one_product, methods=["GET"]
        ),
        Route(
            "/shops/{app_id}/products/{product_id}/own", shop_set_own, methods=["POST"]
        ),
        Route("/shops/{app_id}/products/{product_id}/ask", shop_ask, methods=["POST"]),
        Route("/shops/{app_id}/defaults", shop_defaults, methods=["GET"]),
        Route("/shops/{app_id}/defaults", shop_set_defaults, methods=["POST"]),
        Route("/shops/{app_id}/makers", shop_add_maker, methods=["POST"]),
        Route("/shops/{app_id}/type-weights", shop_set_type_weight, methods=["POST"]),
        Route("/shops/{app_id}/prices", shop_answer_prices, methods=["POST"]),
        Route("/shops/{app_id}/boxes", shop_boxes, methods=["GET"]),
        Route("/shops/{app_id}/boxes", shop_save_box, methods=["POST"]),
        Route("/shops/{app_id}/boxes/remove", shop_remove_box, methods=["POST"]),
        Route("/shops/{app_id}/orders", shop_orders_page, methods=["GET"]),
        Route("/shops/{app_id}/orders/sell-again", shop_sell_again, methods=["POST"]),
        Route("/shops/{app_id}/orders/{order_id}/label", shop_label, methods=["GET"]),
        Route(
            "/shops/{app_id}/orders/{order_id}/answer",
            shop_answer_order,
            methods=["POST"],
        ),
        Route(
            "/shops/{app_id}/orders/{order_id}/cancel",
            shop_cancel_order,
            methods=["POST"],
        ),
        Route("/shops/{app_id}/quantities", shop_quantities_page, methods=["GET"]),
        Route("/shops/{app_id}/quantities", shop_set_quantity, methods=["POST"]),
        Route(
            "/shops/{app_id}/quantities/remove",
            shop_take_back_quantity,
            methods=["POST"],
        ),
        Route("/shops/{app_id}/storefront", shop_storefront_page, methods=["GET"]),
        Route(
            "/shops/{app_id}/storefront/state", shop_move_storefront, methods=["POST"]
        ),
        Route("/shops/{app_id}/storefront/name", shop_set_name, methods=["POST"]),
        Route("/shops/{app_id}/storefront/email", shop_set_email, methods=["POST"]),
        Route(
            "/shops/{app_id}/storefront/marketplace",
            shop_set_marketplace,
            methods=["POST"],
        ),
        Route("/shops/{app_id}/share", shop_share, methods=["GET"]),
        # The merchant API, in every environment: each has its own keys.
        Route("/v1/checkout_sessions", api_create_checkout_session, methods=["POST"]),
        Route(
            "/v1/checkout_sessions/{session_id}",
            api_get_checkout_session,
            methods=["GET"],
        ),
        Route("/v1/estimates", api_create_estimate, methods=["POST"]),
        Route("/v1/orders/{order_id}", api_get_order, methods=["GET"]),
        Route("/v1/orders/{order_id}/label", api_get_order_label, methods=["GET"]),
        Route("/v1/orders/{order_id}/cancel", api_cancel_order, methods=["POST"]),
        Route("/v1/refunds", api_create_refund, methods=["POST"]),
        Route("/v1/refunds/{refund_id}", api_get_refund, methods=["GET"]),
        Route("/v1/returns", api_list_returns, methods=["GET"]),
        Route("/v1/returns/{return_id}", api_get_return, methods=["GET"]),
        Route("/v1/returns/{return_id}/approve", api_approve_return, methods=["POST"]),
        Route("/v1/returns/{return_id}/reject", api_reject_return, methods=["POST"]),
        Route("/v1/merchant", api_get_merchant, methods=["GET"]),
        Route("/v1/merchant/settings", api_merchant_settings, methods=["POST"]),
        Route("/v1/balance", api_get_balance, methods=["GET"]),
        Route("/v1/payouts", api_list_payouts, methods=["GET"]),
        Route("/v1/disputes", api_list_disputes, methods=["GET"]),
        Route("/v1/disputes/{dispute_id}", api_get_dispute, methods=["GET"]),
        Route(
            "/v1/disputes/{dispute_id}/statements", api_add_statement, methods=["POST"]
        ),
        Route("/v1/merchant/returns", api_get_returns, methods=["GET"]),
        Route("/v1/merchant/returns", api_post_returns, methods=["POST"]),
        # The buyer's checkout page: its link is its own bearer token.
        Route("/c/{session_id}", buyer_page, methods=["GET"]),
        Route("/c/{session_id}/address", buyer_address, methods=["POST"]),
        Route("/c/{session_id}/refresh", buyer_refresh, methods=["POST"]),
        Route("/c/{session_id}/pay", buyer_pay, methods=["POST"]),
        Route("/c/{session_id}/pay-another-way", buyer_another_way, methods=["POST"]),
        Route("/c/{session_id}/status", buyer_status, methods=["GET"]),
        # The buyer's order page and invoice: its token is the bearer secret.
        Route("/o/{token}", order_page, methods=["GET"]),
        Route("/o/{token}/status", order_status, methods=["GET"]),
        Route("/o/{token}/cancel", order_cancel_page, methods=["GET"]),
        Route("/o/{token}/cancel", order_cancel, methods=["POST"]),
        Route("/o/{token}/withdraw", withdraw_page, methods=["GET"]),
        Route("/o/{token}/withdraw", post_withdraw, methods=["POST"]),
        Route("/o/{token}/claim", claim_page, methods=["GET"]),
        Route("/o/{token}/claim", post_claim, methods=["POST"]),
        Route("/o/{token}/returns/{number}/label.pdf", return_label, methods=["GET"]),
        Route("/o/{token}/invoice", invoice_page, methods=["GET"]),
        Route("/o/{token}/invoice.pdf", invoice_pdf, methods=["GET"]),
        # The PDF first: the page's path would take its name too.
        Route("/o/{token}/credit-notes/{number}.pdf", credit_note_pdf, methods=["GET"]),
        Route("/o/{token}/credit-notes/{number}", credit_note_page, methods=["GET"]),
        # Stylesheets and compiled scripts (static/js/ comes from ts/).
        static,
    ]
    # Staff pages: outside prod only until staff sign-in exists
    # (design-quote.md §5b); then mounted in prod behind it.
    if settings.environment != Environment.PROD:
        routes.extend(
            [
                Route("/staff/markets", staff_quote_page, methods=["GET"]),
                Route("/staff/markets/answers", staff_answers_page, methods=["GET"]),
                Route("/staff/markets/data", staff_data_page, methods=["GET"]),
                Route("/staff/markets/sessions", staff_sessions_page, methods=["GET"]),
                Route(
                    "/staff/markets/sessions/{session_id}",
                    staff_session_page,
                    methods=["GET"],
                ),
                Route(
                    "/staff/markets/duty_lookups", staff_ask_vendor, methods=["POST"]
                ),
                Route(
                    "/staff/markets/shipping_prices",
                    staff_ask_carrier,
                    methods=["POST"],
                ),
                Route("/staff/refunds", staff_refunds_page, methods=["GET"]),
                Route("/staff/refunds/{refund_id}", staff_one_refund, methods=["GET"]),
                Route(
                    "/staff/refunds/{refund_id}/again",
                    staff_refund_again,
                    methods=["POST"],
                ),
                Route("/staff/disputes", staff_disputes_page, methods=["GET"]),
                Route(
                    "/staff/disputes/{dispute_id}", staff_one_dispute, methods=["GET"]
                ),
                Route(
                    "/staff/disputes/{dispute_id}/evidence",
                    staff_dispute_evidence,
                    methods=["POST"],
                ),
                Route(
                    "/staff/disputes/{dispute_id}/accept",
                    staff_accept_dispute,
                    methods=["POST"],
                ),
                Route(
                    "/staff/disputes/{dispute_id}/decide",
                    staff_decide_dispute,
                    methods=["POST"],
                ),
                Route("/staff/returns", staff_returns_page, methods=["GET"]),
                Route("/staff/returns/{return_id}", staff_one_return, methods=["GET"]),
                Route(
                    "/staff/returns/{return_id}", staff_decide_return, methods=["POST"]
                ),
                Route("/staff/settlement", staff_settlement_accounts, methods=["GET"]),
                Route(
                    "/staff/settlement/{account_id:uuid}",
                    staff_settlement_account,
                    methods=["GET"],
                ),
                Route(
                    "/staff/settlement/{account_id:uuid}/exceptions/{exception_id:uuid}",
                    staff_settlement_resolve,
                    methods=["POST"],
                ),
                Route(
                    "/staff/settlement/{account_id:uuid}/payouts/{payout_id:uuid}/note",
                    staff_settlement_payout_note,
                    methods=["POST"],
                ),
                Route("/staff/merchants", staff_merchants_page, methods=["GET"]),
                Route(
                    "/staff/merchants/{merchant_id}",
                    staff_one_merchant,
                    methods=["GET"],
                ),
                Route(
                    "/staff/merchants/{merchant_id}",
                    staff_settle_merchant,
                    methods=["POST"],
                ),
                Route(
                    "/staff/classifications",
                    staff_classifications_page,
                    methods=["GET"],
                ),
                Route("/staff/classifications", staff_classify, methods=["POST"]),
                Route("/staff/products", staff_products_page, methods=["GET"]),
                Route("/staff/products/compare", staff_compare_shop, methods=["POST"]),
                Route(
                    "/staff/products/{product_id}", staff_one_product, methods=["GET"]
                ),
                Route(
                    "/staff/products/{product_id}/classify",
                    staff_classify_product,
                    methods=["POST"],
                ),
                Route(
                    "/staff/products/{product_id}/category",
                    staff_choose_category,
                    methods=["POST"],
                ),
                Route(
                    "/staff/products/{product_id}/ask",
                    staff_ask_prices,
                    methods=["POST"],
                ),
                Route("/staff/shipments", staff_shipments_page, methods=["GET"]),
                Route(
                    "/staff/shipments/{shipment_id}",
                    staff_one_shipment,
                    methods=["GET"],
                ),
                Route(
                    "/staff/shipments/{shipment_id}/correct",
                    staff_preview_correction,
                    methods=["GET"],
                ),
                Route(
                    "/staff/shipments/{shipment_id}/correct",
                    staff_correct_shipment,
                    methods=["POST"],
                ),
                Route(
                    "/staff/shipments/{shipment_id}/cancel",
                    staff_cancel_shipment,
                    methods=["POST"],
                ),
                Route(
                    "/staff/shipments/{shipment_id}/refund",
                    staff_refund_undelivered,
                    methods=["POST"],
                ),
                Route(
                    "/staff/shipments/{shipment_id}/book",
                    staff_book_again,
                    methods=["POST"],
                ),
                Route(
                    "/staff/shipments/{shipment_id}/poll",
                    staff_poll_again,
                    methods=["POST"],
                ),
                Route("/staff/payouts", staff_payout_merchants, methods=["GET"]),
                Route(
                    "/staff/payouts/{merchant_id}",
                    staff_payout_merchant,
                    methods=["GET"],
                ),
                Route(
                    "/staff/payouts/{merchant_id}/terms",
                    staff_payout_terms,
                    methods=["POST"],
                ),
                Route(
                    "/staff/payouts/{merchant_id}/destination",
                    staff_payout_destination,
                    methods=["POST"],
                ),
                Route("/staff/payout/{payout_id}", staff_one_payout, methods=["GET"]),
                Route(
                    "/staff/payout/{payout_id}/approve",
                    staff_payout_approve,
                    methods=["POST"],
                ),
                Route(
                    "/staff/payout/{payout_id}/refuse",
                    staff_payout_refuse,
                    methods=["POST"],
                ),
                Route(
                    "/staff/payout/{payout_id}/look-again",
                    staff_payout_look_again,
                    methods=["POST"],
                ),
                Route(
                    "/staff/payout/{payout_id}/give-up",
                    staff_payout_give_up,
                    methods=["POST"],
                ),
                Route(
                    "/staff/payout/{payout_id}/look-for-money",
                    staff_payout_look_for_money,
                    methods=["POST"],
                ),
                Route(
                    "/staff/payout/{payout_id}/look-for-conversion",
                    staff_payout_look_for_conversion,
                    methods=["POST"],
                ),
                Route(
                    "/staff/payout/{payout_id}/give-up-conversion",
                    staff_payout_give_up_conversion,
                    methods=["POST"],
                ),
                Route("/staff/bank", staff_bank_accounts, methods=["GET"]),
                Route(
                    "/staff/bank/{account_id:uuid}", staff_bank_account, methods=["GET"]
                ),
                Route(
                    "/staff/bank/{account_id:uuid}/entries/{entry_id:uuid}/link",
                    staff_bank_link,
                    methods=["POST"],
                ),
                Route(
                    "/staff/bank/{account_id:uuid}/entries/{entry_id:uuid}/note",
                    staff_bank_note,
                    methods=["POST"],
                ),
                Route(
                    "/staff/carrier-invoices",
                    staff_carrier_invoices_page,
                    methods=["GET"],
                ),
                Route(
                    "/staff/carrier-invoices",
                    staff_upload_carrier_invoices,
                    methods=["POST"],
                ),
                Route(
                    "/staff/carrier-invoices/{invoice_id:uuid}",
                    staff_one_carrier_invoice,
                    methods=["GET"],
                ),
                Route(
                    "/staff/carrier-invoices/{invoice_id:uuid}/lines/{line_id:uuid}/link",
                    staff_link_carrier_line,
                    methods=["POST"],
                ),
                Route(
                    "/staff/carrier-invoices/{invoice_id:uuid}/lines/{line_id:uuid}/take",
                    staff_take_carrier_line,
                    methods=["POST"],
                ),
                Route(
                    "/staff/carrier-differences",
                    staff_carrier_differences,
                    methods=["GET"],
                ),
                Route(
                    "/staff/carrier-differences/small",
                    staff_take_small_differences,
                    methods=["POST"],
                ),
                Route(
                    "/staff/carrier-differences/{case_id:uuid}",
                    staff_carrier_difference,
                    methods=["GET"],
                ),
                Route(
                    "/staff/carrier-differences/{case_id:uuid}",
                    staff_decide_difference,
                    methods=["POST"],
                ),
                Route(
                    "/staff/carrier-unbilled", staff_carrier_unbilled, methods=["GET"]
                ),
            ]
        )
    if fakes is not None:
        if settings.environment == Environment.PROD:
            raise FakesInProd("the fakes never run in prod")
        fakes_http = fakes.http

        async def sandbox_page(request: Request) -> Response:
            return await sandbox.show(request, url, open_connection)

        async def sandbox_settlement(request: Request) -> Response:
            return await sandbox.cut_settlement(
                request, url, open_connection, fakes_http
            )

        async def sandbox_dispute(request: Request) -> Response:
            return await sandbox.open_dispute(request, url, open_connection, fakes_http)

        async def sandbox_dispute_end(request: Request) -> Response:
            return await sandbox.end_dispute(request, url, open_connection, fakes_http)

        async def sandbox_refund(request: Request) -> Response:
            return await sandbox.end_refund(request, url, open_connection, fakes_http)

        async def sandbox_transfer(request: Request) -> Response:
            return await sandbox.end_transfer(request, url, open_connection, fakes_http)

        async def sandbox_top_up(request: Request) -> Response:
            return await sandbox.top_up(request, url, open_connection, fakes_http)

        async def sandbox_settle(request: Request) -> Response:
            return await sandbox.settle_conversions(
                request, url, open_connection, fakes_http
            )

        async def sandbox_bank_book(request: Request) -> Response:
            return await sandbox.book_at_bank(request, url, open_connection, fakes_http)

        async def sandbox_carrier_invoice(request: Request) -> Response:
            return await sandbox.cut_carrier_invoice(
                request, url, open_connection, fakes_http
            )

        routes.extend(
            [
                Route("/_fake/", sandbox_page, methods=["GET"]),
                Route(
                    "/_fake/sandbox/settlement", sandbox_settlement, methods=["POST"]
                ),
                Route("/_fake/sandbox/refund", sandbox_refund, methods=["POST"]),
                Route("/_fake/sandbox/dispute", sandbox_dispute, methods=["POST"]),
                Route(
                    "/_fake/sandbox/dispute-end", sandbox_dispute_end, methods=["POST"]
                ),
                Route("/_fake/sandbox/transfer", sandbox_transfer, methods=["POST"]),
                Route("/_fake/sandbox/top-up", sandbox_top_up, methods=["POST"]),
                Route("/_fake/sandbox/settle", sandbox_settle, methods=["POST"]),
                Route("/_fake/sandbox/bank-book", sandbox_bank_book, methods=["POST"]),
                Route(
                    "/_fake/sandbox/carrier-invoice",
                    sandbox_carrier_invoice,
                    methods=["POST"],
                ),
            ]
        )
        routes.extend(fakes.app.routes)
    header = csp.policy(mor.psp.registry.browser_origins(settings))
    return by_host(
        settings,
        csp.with_policy(Starlette(routes=routes, lifespan=lifespan), header=header),
        csp.with_policy(
            storefronts,
            header=csp.storefront_policy(
                settings.self_url, mor.shops.registry.image_origins()
            ),
        ),
    )

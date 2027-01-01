"""Every flow that opens a transaction, appends a fact or books a journal entry
names its fuzzer, or the reason it needs none (the conventions' fuzzing.md)."""

import types
from collections.abc import Mapping
from pathlib import Path

from fuzz_check.coverage_ledger import assert_flow_coverage


REPO = Path(__file__).resolve().parent.parent
FLOW_CALLS = ("transaction", "append_fact", "record_entry")
EXCLUDE_MODULES = ("db/connect.py", "dev_vendors/*.py")

FUZZED: Mapping[str, str] = types.MappingProxyType(
    {
        "web/sign_in.py::post_email": "flow/test_sign_in_flow_fuzz.py",
        "web/sign_in.py::post_code": "flow/test_sign_in_flow_fuzz.py",
        "web/sign_in.py::post_sign_out": "flow/test_sign_in_flow_fuzz.py",
        "web/shop_people.py::post_person": "flow/test_sign_in_flow_fuzz.py",
        "web/shop_people.py::post_person_end": "flow/test_sign_in_flow_fuzz.py",
        "web/staff_merchants.py::post_person": "flow/test_sign_in_flow_fuzz.py",
        "web/staff_merchants.py::post_person_end": "flow/test_sign_in_flow_fuzz.py",
        "hosts/flow.py::ask_for_host": "flow/test_merchant_host_fuzz.py",
        "hosts/flow.py::look_now": "flow/test_merchant_host_fuzz.py",
        "hosts/flow.py::complete_look": "flow/test_merchant_host_fuzz.py",
        "bank/fetch.py::start_reading": "flow/test_settlement_flow_fuzz.py",
        "bank/fetch.py::complete_fetch": "flow/test_settlement_flow_fuzz.py",
        "bank/fetch.py::_look_later": "flow/test_settlement_flow_fuzz.py",
        "bank/inbound.py::store_inbox": "flow/test_settlement_flow_fuzz.py",
        "bank/inbound.py::decode_inbox": "flow/test_settlement_flow_fuzz.py",
        "bank/matching.py::_book_match": "flow/test_settlement_flow_fuzz.py",
        "carrier_invoices/inbound.py::store_inbox": (
            "flow/test_carrier_invoice_flow_fuzz.py"
        ),
        "carrier_invoices/inbound.py::_insert_lines": (
            "flow/test_carrier_invoice_flow_fuzz.py"
        ),
        "carrier_invoices/inbound.py::_store_invoice": (
            "flow/test_carrier_invoice_flow_fuzz.py"
        ),
        "carrier_invoices/decisions.py::decide": (
            "flow/test_carrier_invoice_flow_fuzz.py"
        ),
        "carrier_invoices/matching.py::_book_line": (
            "flow/test_carrier_invoice_flow_fuzz.py"
        ),
        "carrier_invoices/matching.py::undo_clearings": (
            "flow/test_carrier_invoice_flow_fuzz.py"
        ),
        "carrier_invoices/matching.py::take_line": (
            "flow/test_carrier_invoice_flow_fuzz.py"
        ),
        "web/staff_carrier_cases.py::decide_case": (
            "flow/test_carrier_invoice_flow_fuzz.py"
        ),
        "web/staff_carrier_cases.py::take_small": (
            "flow/test_carrier_invoice_flow_fuzz.py"
        ),
        "web/staff_carrier_invoice.py::link": (
            "flow/test_carrier_invoice_flow_fuzz.py"
        ),
        "web/staff_carrier_invoice.py::take": (
            "flow/test_carrier_invoice_flow_fuzz.py"
        ),
        "web/staff_carrier_invoices.py::upload": (
            "flow/test_carrier_invoice_flow_fuzz.py"
        ),
        "carriers/prices.py::request_shipping_price": (
            "flow/test_shipping_price_fuzz.py"
        ),
        "carriers/prices.py::complete_rate": "flow/test_shipping_price_fuzz.py",
        "checkout/flow.py::_refuse": "flow/test_quote_flow_fuzz.py",
        "checkout/flow.py::_attempt": "flow/test_quote_flow_fuzz.py",
        "checkout/flow.py::submit_address": "flow/test_quote_flow_fuzz.py",
        "checkout/flow.py::notify_waiting": "flow/test_quote_flow_fuzz.py",
        "checkout/flow.py::expire_session": "flow/test_order_flow_fuzz.py",
        "checkout/flow.py::_expire": "flow/test_payment_flow_fuzz.py",
        "checkout/erasure.py::schedule_erasure": "flow/test_payment_flow_fuzz.py",
        "checkout/sessions.py::create_session": "flow/test_quote_flow_fuzz.py",
        "duties/lookups.py::request_duty_rate": "flow/test_duty_lookup_fuzz.py",
        "duties/lookups.py::complete_ask": "flow/test_duty_lookup_fuzz.py",
        "duties/lookups.py::_store_answers": "flow/test_duty_lookup_fuzz.py",
        "invoices/store.py::issue_invoice": "flow/test_order_flow_fuzz.py",
        "messaging/store.py::append_fact": "flow/test_probe_flow.py",
        "messaging/worker.py::run_one": "flow/test_probe_flow.py",
        "messaging/worker.py::_record_failure": "flow/test_probe_flow.py",
        "order_copies/store.py::ask_copies": "flow/test_catalog_flow_fuzz.py",
        "order_copies/flow.py::end_copies": "flow/test_catalog_flow_fuzz.py",
        "order_copies/flow.py::_ask": "flow/test_catalog_flow_fuzz.py",
        "order_copies/flow.py::_made": "flow/test_catalog_flow_fuzz.py",
        "orders/flow.py::create_order": "flow/test_order_flow_fuzz.py",
        "payments/attempts.py::insert_attempt": "flow/test_payment_flow_fuzz.py",
        "payments/attempts.py::move": "flow/test_payment_flow_fuzz.py",
        "payments/attempts.py::_schedule_polls": "flow/test_payment_flow_fuzz.py",
        "payments/flow.py::complete_poll": "flow/test_payment_flow_fuzz.py",
        "payments/inbound.py::store_inbox": "flow/test_payment_flow_fuzz.py",
        "payments/inbound.py::decode_inbox": "flow/test_payment_flow_fuzz.py",
        "probe/flow.py::start_probe": "flow/test_probe_flow.py",
        "probe/flow.py::echo": "flow/test_probe_flow.py",
        "settlement/fetch.py::start_settlement_reading": (
            "flow/test_settlement_flow_fuzz.py"
        ),
        "settlement/fetch.py::_look_now": "flow/test_settlement_flow_fuzz.py",
        "settlement/fetch.py::_look_later": "flow/test_settlement_flow_fuzz.py",
        "settlement/store.py::record_document": "flow/test_settlement_flow_fuzz.py",
        "settlement/store.py::book_fee": "flow/test_settlement_flow_fuzz.py",
        "settlement/store.py::_settle": "flow/test_settlement_flow_fuzz.py",
        "settlement/store.py::book_payout": "flow/test_settlement_flow_fuzz.py",
        "settlement/store.py::reconcile_payout": "flow/test_settlement_flow_fuzz.py",
        "shipments/cancellations.py::start_cancelling": (
            "flow/test_shipment_flow_fuzz.py"
        ),
        "shipments/cancellations.py::end_cancelled": "flow/test_shipment_flow_fuzz.py",
        "shipments/cancellations.py::end_too_late": "flow/test_shipment_flow_fuzz.py",
        "shipments/cancelling.py::complete_cancel": "flow/test_shipment_flow_fuzz.py",
        "shipments/flow.py::create_shipment": "flow/test_shipment_flow_fuzz.py",
        "shipments/flow.py::book_again": "flow/test_shipment_flow_fuzz.py",
        "shipments/flow.py::_labelled": "flow/test_shipment_flow_fuzz.py",
        "shipments/flow.py::_label_failed": "flow/test_shipment_flow_fuzz.py",
        "shipments/flow.py::_needs_person": "flow/test_shipment_flow_fuzz.py",
        "shipments/inbound.py::store_inbox": "flow/test_shipment_flow_fuzz.py",
        "shipments/inbound.py::_unmatched": "flow/test_shipment_flow_fuzz.py",
        "shipments/inbound.py::decode_inbox": "flow/test_shipment_flow_fuzz.py",
        "shipments/inbound.py::match_unmatched": "flow/test_shipment_flow_fuzz.py",
        "shipments/polling.py::_poll_now": "flow/test_shipment_flow_fuzz.py",
        "shipments/polling.py::complete_poll": "flow/test_shipment_flow_fuzz.py",
        "shipments/tracking.py::move_tracking": "flow/test_shipment_flow_fuzz.py",
        "invoices/credit_notes.py::_issue": "flow/test_refund_flow_fuzz.py",
        "disputes/answering.py::_end": "flow/test_dispute_flow_fuzz.py",
        "disputes/answers.py::decide_answer": "flow/test_dispute_flow_fuzz.py",
        "disputes/decisions.py::decide_dispute": "flow/test_dispute_flow_fuzz.py",
        "disputes/inbound.py::_book_funds": "flow/test_dispute_flow_fuzz.py",
        "disputes/inbound.py::apply_event": "flow/test_dispute_flow_fuzz.py",
        "disputes/polling.py::start_dispute_listing": "flow/test_dispute_flow_fuzz.py",
        "disputes/polling.py::complete_list": "flow/test_dispute_flow_fuzz.py",
        "disputes/polling.py::complete_poll": "flow/test_dispute_flow_fuzz.py",
        "disputes/store.py::undo_decision": "flow/test_dispute_flow_fuzz.py",
        "disputes/store.py::stand": "flow/test_dispute_flow_fuzz.py",
        "settlement/dispute_lines.py::_settle": "flow/test_dispute_flow_fuzz.py",
        "refunds/flow.py::complete_poll": "flow/test_refund_flow_fuzz.py",
        "refunds/requests.py::_insert_refund": "flow/test_refund_flow_fuzz.py",
        "refunds/requests.py::refund_second_capture": "flow/test_refund_flow_fuzz.py",
        "refunds/requests.py::request_refund": "flow/test_refund_flow_fuzz.py",
        "refunds/requests.py::_release_held": "flow/test_shipment_flow_fuzz.py",
        "refunds/requests.py::try_again": "flow/test_refund_flow_fuzz.py",
        "refunds/store.py::apply_news": "flow/test_refund_flow_fuzz.py",
        "refunds/store.py::settle_try": "flow/test_refund_flow_fuzz.py",
        "shipments/tracking.py::_return_sent_or_not": "flow/test_return_flow_fuzz.py",
        "returns/flow.py::create_label": "flow/test_return_flow_fuzz.py",
        "returns/flow.py::close_return": "flow/test_return_flow_fuzz.py",
        "returns/requests.py::ask_return": "flow/test_return_flow_fuzz.py",
        "returns/requests.py::_approved": "flow/test_return_flow_fuzz.py",
        "returns/requests.py::reject_claim": "flow/test_return_flow_fuzz.py",
        "returns/requests.py::reopen_return": "flow/test_return_flow_fuzz.py",
        "returns/requests.py::schedule_close": "flow/test_return_flow_fuzz.py",
        "settlement/refund_lines.py::_settle": "flow/test_refund_flow_fuzz.py",
        "shops/comparing.py::_start": "flow/test_catalog_flow_fuzz.py",
        "shops/comparing.py::complete_page": "flow/test_catalog_flow_fuzz.py",
        "shops/inbound.py::_doubt_stock": "flow/test_catalog_flow_fuzz.py",
        "shops/syncing.py::complete_read": "flow/test_catalog_flow_fuzz.py",
        "shops/syncing.py::doubt_product": "flow/test_catalog_flow_fuzz.py",
        "shops/syncing.py::no_answer": "flow/test_catalog_flow_fuzz.py",
        "orders/confirming.py::confirm": "flow/test_catalog_flow_fuzz.py",
        "orders/confirming.py::confirm_taken": "flow/test_catalog_flow_fuzz.py",
        "orders/confirming.py::say_out_of_stock": "flow/test_catalog_flow_fuzz.py",
        "orders/confirming.py::time_out": "flow/test_catalog_flow_fuzz.py",
        "orders/confirming.py::cancel_order": "flow/test_catalog_flow_fuzz.py",
        "storefront/carts.py::open_cart": "flow/test_catalog_flow_fuzz.py",
        "storefront/carts.py::expire_cart": "flow/test_catalog_flow_fuzz.py",
        "shops/inbound.py::store_inbox": "flow/test_connecting_flow_fuzz.py",
        "shops/inbound.py::_doubt": "flow/test_connecting_flow_fuzz.py",
        "shops/inbound.py::_ask_redaction": "flow/test_connecting_flow_fuzz.py",
        "shops/store.py::end_access": "flow/test_connecting_flow_fuzz.py",
        "shops/inbound.py::decode_inbox": "flow/test_connecting_flow_fuzz.py",
        "shops/store.py::connect_shop": "flow/test_connecting_flow_fuzz.py",
        "shops/store.py::store_access": "flow/test_connecting_flow_fuzz.py",
        "shops/store.py::_schedule_renewal": "flow/test_connecting_flow_fuzz.py",
        "web/shops.py::_open_first": "flow/test_connecting_flow_fuzz.py",
        "web/shops.py::_open_again": "flow/test_connecting_flow_fuzz.py",
        "payouts/approving.py::_withdraw": "flow/test_payout_flow_fuzz.py",
        "payouts/approving.py::look_again": "flow/test_payout_flow_fuzz.py",
        "payouts/approving.py::approve": "flow/test_payout_flow_fuzz.py",
        "payouts/approving.py::look_for_money": "flow/test_payout_flow_fuzz.py",
        "payouts/approving.py::look_for_conversion": "flow/test_payout_flow_fuzz.py",
        "payouts/conversions.py::insert_conversion": "flow/test_payout_flow_fuzz.py",
        "payouts/conversions.py::settle_conversion": "flow/test_payout_flow_fuzz.py",
        "payouts/conversions.py::book_conversion": "flow/test_payout_flow_fuzz.py",
        "payouts/funding.py::_write_transfers": "flow/test_payout_flow_fuzz.py",
        "payouts/funding.py::complete_fund": "flow/test_payout_flow_fuzz.py",
        "payouts/converting.py::_schedule_poll": "flow/test_payout_flow_fuzz.py",
        "payouts/inbound.py::store_inbox": "flow/test_payout_flow_fuzz.py",
        "payouts/inbound.py::decode_inbox": "flow/test_payout_flow_fuzz.py",
        "payouts/run.py::_write_payout": "flow/test_payout_flow_fuzz.py",
        "payouts/run.py::_write_uses": "flow/test_payout_flow_fuzz.py",
        "payouts/settings.py::schedule_run": "flow/test_payout_flow_fuzz.py",
        "payouts/store.py::insert_instruction": "flow/test_payout_flow_fuzz.py",
        "payouts/store.py::apply_news": "flow/test_payout_flow_fuzz.py",
        "payouts/store.py::settle_transfer": "flow/test_payout_flow_fuzz.py",
        "payouts/store.py::schedule_poll": "flow/test_payout_flow_fuzz.py",
    }
)

HTTP_DELEGATES = "HTTP handler delegating to fuzzed flow, tested via web tests"
IN_SHOP = (
    "what it calls is fuzzed in catalog-flow, shop-runs and confirming-runs"
    " (`tests.flow.storefront_actions.check_out`), and it is tested in tests/extension"
)
# `tests/flow/entering_actions.py` calls the writers these forms call.
ENTERED = (
    "a merchant's form, under the locks of `mor.catalog.entering`: what it writes is"
    " fuzzed against its shop's deletion, and the form itself is tested in"
    " tests/shops/test_shop_pages.py and tests/people/test_merchant_pages.py"
)

SETTLED = (
    "one write of a merchant's setting under its row lock:"
    " tests/storefront/test_settling.py"
)
NO_FUZZER_NEEDED: Mapping[str, str] = types.MappingProxyType(
    {
        "markets/load.py::_main": "CLI loader for static market files",
        "merchants/__main__.py::_main": "CLI setup for merchant records",
        "merchants/__main__.py::_link": (
            "one more shop_link, numbered under the shop's opening lock: sent twice,"
            " the shop is still the same merchant's"
        ),
        "probe/__main__.py::_main": "CLI entry point for the fuzzed probe flow",
        "seed.py::_main": "dev-only seed script",
        "shipments/__main__.py::rule_run": (
            "the command's loop over run_rule, which the shipment fuzzers run"
        ),
        "shops/__main__.py::_main": (
            "CLI that registers our app at a platform: one row under a unique name,"
            " which sends no fact"
        ),
        "shops/__main__.py::connect_static_shop": (
            "staff CLI connecting or reconnecting a static-credential shop"
            " through connect_shop and store_access, which the catalog and shop"
            " fuzzers run on the static flavour"
        ),
        "web/api.py::create_checkout_session": HTTP_DELEGATES,
        "web/api.py::cancel_order": HTTP_DELEGATES,
        "web/api.py::create_refund": HTTP_DELEGATES,
        "web/api.py::add_dispute_statement": HTTP_DELEGATES,
        "web/api.py::decide_return": HTTP_DELEGATES,
        "web/api.py::post_merchant_settings": (
            "overwrites the merchant's own row with the values sent: sending them"
            " again leaves the same settings"
        ),
        "web/api.py::post_returns": (
            "one more merchant_return_settings, whole, numbered under the merchant's"
            " lock and unique on (merchant_id, number): sent twice, it is written once"
        ),
        "web/api.py::_ask": HTTP_DELEGATES,
        "web/buyer.py::post_address": HTTP_DELEGATES,
        "web/buyer.py::post_refresh": HTTP_DELEGATES,
        "web/buyer.py::post_pay": HTTP_DELEGATES,
        "web/buyer.py::post_another_way": HTTP_DELEGATES,
        "web/staff_bank.py::link_entry": HTTP_DELEGATES,
        "web/staff_bank.py::note_on_entry": (
            "one bank_entry_note, booking nothing: its primary key (entry_id)"
            " keeps the first note"
        ),
        "web/staff_classifications.py::set_code": (
            "one more sku_classification, numbered under the merchant's lock and"
            " unique on (merchant_id, merchant_sku, number): sent twice, the same"
            " code is in force, and lines already sold keep theirs"
        ),
        "web/staff_products.py::ask_prices": HTTP_DELEGATES,
        "web/shop_pages.py::post_ask": HTTP_DELEGATES,
        "web/extension.py::post_checkout": IN_SHOP,
        "web/extension.py::get_checkout": IN_SHOP,
        "web/extension.py::get_countries": IN_SHOP,
        "web/shop_selling.py::post_step": IN_SHOP,
        "web/storefront.py::_work_out": HTTP_DELEGATES,
        "web/storefront.py::_change_line": HTTP_DELEGATES,
        "web/storefront.py::post_checkout": HTTP_DELEGATES,
        "web/shop_pages.py::post_own": ENTERED,
        "web/shop_pages.py::post_defaults": ENTERED,
        "web/shop_pages.py::post_maker": ENTERED,
        "web/shop_pages.py::post_type_weight": ENTERED,
        "web/shop_pages.py::post_prices": ENTERED,
        "web/shop_pages.py::post_box": ENTERED,
        "web/shop_pages.py::post_box_removal": ENTERED,
        "web/shop_quantities.py::_say": (
            "a merchant's number for our storefront, whose writer the catalog fuzzers"
            " call beside payments; the forms: tests/storefront/test_quantity_page.py"
        ),
        "web/shop_orders.py::post_answer": HTTP_DELEGATES,
        "web/shop_orders.py::post_cancel": HTTP_DELEGATES,
        "web/shop_orders.py::post_sell_again": HTTP_DELEGATES,
        "web/shop_orders.py::post_copy": HTTP_DELEGATES,
        "web/shop_keeping.py::post_keeping": HTTP_DELEGATES,
        "web/shop_address.py::post_address": HTTP_DELEGATES,
        "web/shop_address.py::post_step": HTTP_DELEGATES,
        "web/shop_storefront.py::post_state": HTTP_DELEGATES,
        "web/shop_storefront.py::post_name": SETTLED,
        "web/shop_storefront.py::post_email": SETTLED,
        "web/shop_storefront.py::post_marketplace": SETTLED,
        "staff/__main__.py::_main": (
            "staff CLI (enroll, revoke, list), under row locks; tested in"
            " tests/staff/test_staff_sign_in.py and tests_browser/"
        ),
        "web/staff_sign_in.py::post_email": (
            "staff two-factor sign-in email step, under person lock; tested in"
            " tests/staff/test_staff_sign_in.py and tests_browser/"
        ),
        "web/staff_sign_in.py::post_code": (
            "staff two-factor sign-in code + TOTP step, under code and totp locks;"
            " tested (with race) in tests/staff/test_staff_sign_in.py"
        ),
        "web/staff_sign_in.py::post_sign_out": (
            "deletes one staff_session row by token digest; tested in"
            " tests/staff/test_staff_sign_in.py"
        ),
        "web/staff_merchants.py::post_merchant": HTTP_DELEGATES,
        "web/staff_merchants.py::post_copy": HTTP_DELEGATES,
        "web/staff_products.py::set_category": (
            "one product_category_choice, numbered under the product's lock: sent"
            " twice, the second is refused, as the first changed what its form was"
            " shown"
        ),
        "web/staff_products.py::set_code": (
            "one product_classification with its SKUs' codes, numbered under the"
            " merchant's and the product's lock: sent twice, the second is refused,"
            " as the first changed what its form was shown"
        ),
        "web/staff_markets.py::ask_vendor": HTTP_DELEGATES,
        "web/staff_markets.py::ask_carrier": HTTP_DELEGATES,
        "web/order_pages.py::post_cancel": HTTP_DELEGATES,
        "web/order_return_form.py::post_return": HTTP_DELEGATES,
        "web/staff_shipment.py::post_cancel": HTTP_DELEGATES,
        "web/staff_refunds.py::again": HTTP_DELEGATES,
        "web/staff_products.py::compare_shop": HTTP_DELEGATES,
        "web/staff_disputes.py::answer": HTTP_DELEGATES,
        "web/staff_disputes.py::decide": HTTP_DELEGATES,
        "web/staff_payout.py::post_look_for_money": HTTP_DELEGATES,
        "web/staff_payout.py::post_look_for_conversion": HTTP_DELEGATES,
        "web/staff_payout.py::post_give_up_conversion": HTTP_DELEGATES,
        "web/staff_payout.py::post_approve": HTTP_DELEGATES,
        "web/staff_payout.py::post_refuse": HTTP_DELEGATES,
        "web/staff_payout.py::post_look_again": HTTP_DELEGATES,
        "web/staff_payout.py::post_give_up": HTTP_DELEGATES,
        "web/webhooks.py::rail_webhook": HTTP_DELEGATES,
        "web/staff_payout_settings.py::post_destination": HTTP_DELEGATES,
        "web/staff_payout_settings.py::post_terms": HTTP_DELEGATES,
        "web/staff_returns.py::decide": HTTP_DELEGATES,
        "web/staff_settlement.py::resolve": (
            "one settlement_exception_resolved, booking nothing: its primary key"
            " (exception_id) keeps the first note"
        ),
        "web/staff_settlement.py::note_on_payout": (
            "one settlement_payout_note, booking nothing: its primary key"
            " (payout_id) keeps the first note"
        ),
        "web/staff_shipment.py::post_correction": HTTP_DELEGATES,
        "web/staff_shipment.py::post_refund": HTTP_DELEGATES,
        "web/staff_shipments.py::book": HTTP_DELEGATES,
        "web/staff_shipments.py::poll": HTTP_DELEGATES,
        "web/webhooks.py::psp_webhook": HTTP_DELEGATES,
        "web/webhooks.py::carrier_webhook": HTTP_DELEGATES,
        "web/webhooks.py::shop_webhook": HTTP_DELEGATES,
    }
)


def test_every_flow_is_fuzzed_or_exempt() -> None:
    assert_flow_coverage(
        REPO,
        src_dir=Path("src/mor"),
        flow_calls=FLOW_CALLS,
        fuzzed=FUZZED,
        no_fuzzer_needed=NO_FUZZER_NEEDED,
        exclude_modules=EXCLUDE_MODULES,
        extra_fuzzer_marks=("run_concurrently",),
    )

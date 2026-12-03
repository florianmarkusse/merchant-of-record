"""Every flow that opens a transaction or appends a fact names its fuzzer, or
the reason it needs none (the conventions' fuzzing.md)."""

import types
from collections.abc import Mapping
from pathlib import Path

from fuzz_check.coverage_ledger import assert_flow_coverage


REPO = Path(__file__).resolve().parent.parent
FLOW_CALLS = ("transaction", "append_fact")
EXCLUDE_MODULES = ("db/connect.py", "fakes/*.py")

FUZZED: Mapping[str, str] = types.MappingProxyType(
    {
        "bank/fetch.py::start_reading": "flow/test_settlement_flow_fuzz.py",
        "bank/fetch.py::complete_fetch": "flow/test_settlement_flow_fuzz.py",
        "bank/fetch.py::_look_later": "flow/test_settlement_flow_fuzz.py",
        "bank/inbound.py::store_inbox": "flow/test_settlement_flow_fuzz.py",
        "bank/inbound.py::decode_inbox": "flow/test_settlement_flow_fuzz.py",
        "carriers/prices.py::request_shipping_price": (
            "flow/test_shipping_price_fuzz.py"
        ),
        "carriers/prices.py::complete_rate": "flow/test_shipping_price_fuzz.py",
        "checkout/flow.py::_refuse": "flow/test_quote_flow_fuzz.py",
        "checkout/flow.py::_attempt": "flow/test_quote_flow_fuzz.py",
        "checkout/flow.py::submit_address": "flow/test_quote_flow_fuzz.py",
        "checkout/flow.py::notify_waiting": "flow/test_quote_flow_fuzz.py",
        "checkout/flow.py::expire_session": "flow/test_order_flow_fuzz.py",
        "checkout/flow.py::end_payment": "flow/test_payment_flow_fuzz.py",
        "checkout/sessions.py::create_session": "flow/test_quote_flow_fuzz.py",
        "duties/lookups.py::request_duty_rate": "flow/test_duty_lookup_fuzz.py",
        "duties/lookups.py::complete_ask": "flow/test_duty_lookup_fuzz.py",
        "duties/lookups.py::_store_answers": "flow/test_duty_lookup_fuzz.py",
        "echo/flow.py::create_echo_job": "flow/test_echo_flow_fuzz.py",
        "echo/flow.py::_echoed": "flow/test_echo_flow_fuzz.py",
        "echo/flow.py::_refused": "flow/test_echo_flow_fuzz.py",
        "echo/flow.py::_complete_lookup": "flow/test_echo_flow_fuzz.py",
        "echo/inbound.py::store_inbox": "flow/test_echo_flow_fuzz.py",
        "echo/inbound.py::decode_inbox": "flow/test_echo_flow_fuzz.py",
        "echo/inbound.py::record_manual_event": "flow/test_echo_flow_fuzz.py",
        "echo/inbound.py::apply_event": "flow/test_echo_flow_fuzz.py",
        "echo/reports.py::start_report_schedule": "flow/test_echo_flow_fuzz.py",
        "echo/reports.py::_listed": "flow/test_echo_flow_fuzz.py",
        "echo/reports.py::_fetched": "flow/test_echo_flow_fuzz.py",
        "echo/tracking.py::start_tracking": "flow/test_echo_flow_fuzz.py",
        "echo/tracking.py::complete_poll": "flow/test_echo_flow_fuzz.py",
        "invoices/store.py::issue_invoice": "flow/test_order_flow_fuzz.py",
        "messaging/delivery.py::run_steps": "flow/test_probe_flow.py",
        "messaging/worker.py::run_one": "flow/test_probe_flow.py",
        "messaging/worker.py::_record_failure": "flow/test_probe_flow.py",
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
        "settlement/store.py::_settle": "flow/test_settlement_flow_fuzz.py",
        "shipments/flow.py::create_shipment": "flow/test_shipment_flow_fuzz.py",
        "shipments/flow.py::book_again": "flow/test_shipment_flow_fuzz.py",
        "shipments/flow.py::_labelled": "flow/test_shipment_flow_fuzz.py",
        "shipments/flow.py::_label_failed": "flow/test_shipment_flow_fuzz.py",
        "shipments/flow.py::_needs_person": "flow/test_shipment_flow_fuzz.py",
        "shipments/inbound.py::store_inbox": "flow/test_shipment_flow_fuzz.py",
        "shipments/inbound.py::_unmatched": "flow/test_shipment_flow_fuzz.py",
        "shipments/inbound.py::decode_inbox": "flow/test_shipment_flow_fuzz.py",
        "shipments/inbound.py::match_unmatched": "flow/test_shipment_flow_fuzz.py",
    }
)

HTTP_DELEGATES = "HTTP handler delegating to fuzzed flow, tested via web tests"
STAFF_CRUD = "staff/merchant CRUD action, tested via web tests"

NO_FUZZER_NEEDED: Mapping[str, str] = types.MappingProxyType(
    {
        "db/migrate.py::migrate": "runs on deploy and before every test",
        "markets/load.py::_main": "CLI loader for static market files",
        "merchants/__main__.py::_main": "CLI setup for merchant records",
        "probe/__main__.py::_main": "CLI entry point for the fuzzed probe flow",
        "seed.py::_main": "dev-only seed script",
        "web/api.py::create_checkout_session": HTTP_DELEGATES,
        "web/api.py::post_merchant_settings": STAFF_CRUD,
        "web/api.py::_ask": HTTP_DELEGATES,
        "web/buyer.py::post_address": HTTP_DELEGATES,
        "web/buyer.py::post_refresh": HTTP_DELEGATES,
        "web/buyer.py::post_pay": HTTP_DELEGATES,
        "web/buyer.py::post_another_way": HTTP_DELEGATES,
        "web/sandbox.py::create_job": HTTP_DELEGATES,
        "web/sandbox.py::record_by_hand": HTTP_DELEGATES,
        "web/staff_bank.py::link_entry": STAFF_CRUD,
        "web/staff_bank.py::note_on_entry": STAFF_CRUD,
        "web/staff_classifications.py::set_code": STAFF_CRUD,
        "web/staff_markets.py::ask_vendor": HTTP_DELEGATES,
        "web/staff_markets.py::ask_carrier": HTTP_DELEGATES,
        "web/staff_settlement.py::resolve": STAFF_CRUD,
        "web/staff_settlement.py::note_on_payout": STAFF_CRUD,
        "web/staff_shipments.py::book": HTTP_DELEGATES,
        "web/webhooks.py::echo_webhook": HTTP_DELEGATES,
        "web/webhooks.py::psp_webhook": HTTP_DELEGATES,
        "web/webhooks.py::carrier_webhook": HTTP_DELEGATES,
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

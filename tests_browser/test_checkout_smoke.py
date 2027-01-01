"""The buyer's checkout in a real browser, end to end against the smoke
setup (tests_browser/conftest.py; docs/design-payments.md §4, card fields):
under the CSP the app sends, each journey fails on any "Refused to …" in
the console or any error on the page. Every buyer and address here is
made up."""

import re

import httpx2
import postgresql_kit.rows_sync
from playwright.sync_api import Browser, expect

from tests.cluster import connect_sync
from tests_browser.conftest import DATABASE_URL, Smoke, enroll_staff
from tests_browser.paying import (
    DECIDED_WITHIN_MS,
    give_address,
    pay,
    reload_until,
    type_card,
)
from tests_browser.signing_in import sign_in_staff
from tests_browser.watched import Watched, open_page


SESSION = {
    "lines": [
        {
            "name": "Cotton T-shirt",
            "quantity": 2,
            "unit_price": {"amount_minor": 2500, "currency": "SGD"},
            "category": "apparel",
            "customs": {
                "description": "Cotton T-shirt, knitted",
                "origin_country": "VN",
                "weight_g": 300,
                "hs_code": "610910",
            },
            # The seed classifies it (src/mor/seed.py, SANDBOX_SKUS).
            "merchant_sku": "SANDBOX-TEE",
        }
    ],
    "parcel": {"weight_g": 1000, "length_mm": 200, "width_mm": 150, "height_mm": 100},
    "return_url": "https://shop.example/thanks",
    "cancel_url": "https://shop.example/cart",
}
PUSHING_SERVICE = "DHL Express Worldwide"


def _checkout(smoke: Smoke, reference: str) -> str:
    """A new checkout session of the Sandbox Shop: its page."""
    answer = httpx2.post(
        f"{smoke.self_url}/v1/checkout_sessions",
        json=SESSION | {"merchant_reference": reference},
        headers={
            "Authorization": f"Bearer {smoke.api_key}",
            "Idempotency-Key": reference,
        },
    )
    assert answer.status_code == 201, answer.text
    return str(answer.json()["url"])


def _ends_on_the_order_page(watched: Watched) -> None:
    watched.page.wait_for_url(re.compile(r"/o/"), timeout=DECIDED_WITHIN_MS)
    expect(watched.page.get_by_text("invoice", exact=False).first).to_be_visible()
    assert watched.refused == [], watched.refused


def test_a_card_typed_in_the_psps_fields_ends_on_the_order_page(
    smoke: Smoke, browser: Browser
) -> None:
    watched = open_page(browser, _checkout(smoke, "smoke-card"))
    give_address(watched.page)
    pay(watched.page, "Card")
    # Only the card form: the link to the PSP's page is hidden.
    expect(watched.page.locator("#card-fields iframe")).to_be_visible()
    expect(watched.page.get_by_role("link", name="Continue to payment")).to_be_hidden()
    type_card(watched.page, "4242424242424242")
    _ends_on_the_order_page(watched)


def test_a_declined_card_lets_the_buyer_pay_again(
    smoke: Smoke, browser: Browser
) -> None:
    watched = open_page(browser, _checkout(smoke, "smoke-declined"))
    give_address(watched.page)
    pay(watched.page, "Card")
    type_card(watched.page, "4000000000000002")
    expect(watched.page.get_by_text("Your payment was declined")).to_be_visible(
        timeout=DECIDED_WITHIN_MS
    )
    pay(watched.page, "Card")
    type_card(watched.page, "4242424242424242")
    _ends_on_the_order_page(watched)


def test_a_card_that_asks_for_3ds_is_paid_once_passed(
    smoke: Smoke, browser: Browser
) -> None:
    watched = open_page(browser, _checkout(smoke, "smoke-3ds"))
    give_address(watched.page)
    pay(watched.page, "Card")
    type_card(watched.page, "4000000000003220")
    watched.page.get_by_role("button", name="Complete authentication").click()
    _ends_on_the_order_page(watched)


def test_without_javascript_the_buyer_pays_on_the_psps_page(
    smoke: Smoke, browser: Browser
) -> None:
    watched = open_page(browser, _checkout(smoke, "smoke-nojs"), javascript=False)
    give_address(watched.page)
    pay(watched.page, "Card")
    watched.page.get_by_role("link", name="Continue to payment").click()
    watched.page.get_by_role("button", name="Approve").click()
    _ends_on_the_order_page(watched)


def test_a_qr_payment_ends_on_the_order_page(smoke: Smoke, browser: Browser) -> None:
    watched = open_page(browser, _checkout(smoke, "smoke-qr"))
    give_address(watched.page)
    pay(watched.page, "QR")
    expect(watched.page.get_by_text("Scan this code")).to_be_visible()
    # The buyer's phone scans the code: the fake's page for that payment.
    with connect_sync(DATABASE_URL) as conn:
        payment_id = postgresql_kit.rows_sync.one_value(
            conn,
            "SELECT id FROM fake_vendor.psp_fake_payment"
            " WHERE method = 'qr' AND status = 'requires_action'"
            " ORDER BY created_at DESC LIMIT 1",
            {},
            str,
        )
    phone = watched.page.context.new_page()
    phone.goto(f"{smoke.self_url}/_fake/psp/pay/{payment_id}")
    phone.get_by_role("button", name="Pay from the app").click()
    phone.close()
    _ends_on_the_order_page(watched)


def test_the_order_page_follows_the_parcel_to_its_delivery(
    smoke: Smoke, browser: Browser
) -> None:
    watched = open_page(browser, _checkout(smoke, "smoke-parcel"))
    page = watched.page
    give_address(page)
    # The seed's account of this carrier pushes its events, so no poll to wait
    # for (src/mor/seed.py, CARRIER_WIRINGS).
    expect(page.get_by_text(PUSHING_SERVICE).first).to_be_visible(
        timeout=DECIDED_WITHIN_MS
    )
    choice = page.get_by_role("link", name=PUSHING_SERVICE)
    if choice.count():
        choice.click()
    pay(page, "Card")
    type_card(page, "4242424242424242")
    _ends_on_the_order_page(watched)
    reload_until(page, "Tracking number:")
    expect(page.get_by_text("is preparing your parcel.")).to_be_visible()

    said = page.get_by_text("Tracking number:").inner_text()
    tracking_number = said.removeprefix("Tracking number: ")
    with connect_sync(DATABASE_URL) as conn:
        carrier = postgresql_kit.rows_sync.one_value(
            conn,
            "SELECT a.base_url FROM carrier_account a"
            " JOIN shipment s ON s.carrier_account_id = a.id"
            " WHERE s.tracking_number = %(number)s",
            {"number": tracking_number},
            str,
        )
    released = httpx2.post(
        f"{carrier}/events/release",
        json={"tracking_number": tracking_number, "all": True},
    )
    assert released.status_code == 200, released.text
    reload_until(page, "Your parcel was delivered.")
    expect(page.get_by_text("Picked up by the carrier:")).to_be_visible()
    assert watched.refused == [], watched.refused


def test_the_buyer_cancels_the_order_and_gets_the_money_back(
    smoke: Smoke, browser: Browser
) -> None:
    """The form's POST passes our own origin check in a real browser."""
    watched = open_page(browser, _checkout(smoke, "smoke-cancel"))
    page = watched.page
    give_address(page)
    pay(page, "Card")
    type_card(page, "4242424242424242")
    _ends_on_the_order_page(watched)
    reload_until(page, "Tracking number:")

    page.get_by_role("link", name="Cancel this order").click()
    page.get_by_role("button", name="Cancel this order").click()
    page.wait_for_url(re.compile(r"/o/[^/]+$"))
    reload_until(page, "Your order is cancelled and will not be sent.")
    reload_until(page, re.compile(r"^We (are refunding|refunded) "))
    assert watched.refused == [], watched.refused


def test_a_carriers_bill_is_uploaded_and_a_difference_decided(
    smoke: Smoke, browser: Browser
) -> None:
    """The sandbox's carrier bills the parcels of the journeys above, by its own
    prices; the staff pages take its file, and a person takes a difference as ours."""
    email = "carrier-staff@example.com"
    secret = enroll_staff(email)
    watched = sign_in_staff(browser, smoke.self_url, email, secret)
    page = watched.page
    page.goto(f"{smoke.self_url}/_fake/")
    with connect_sync(DATABASE_URL) as conn:
        carrier = postgresql_kit.rows_sync.one_value(
            conn,
            "SELECT s.carrier FROM shipment s WHERE s.tracking_number IS NOT NULL"
            " ORDER BY s.created_at, s.id LIMIT 1",
            {},
            str,
        )
    bill = page.get_by_role("button", name=f"bill {carrier}'s labels", exact=True)
    row = page.get_by_role("listitem").filter(has=bill)
    row.get_by_label("invoice fault").select_option("heavier_weight")
    bill.click()
    with page.expect_download() as download:
        page.get_by_role("link", name=re.compile(r"\.csv$")).first.click()
    file = download.value.path()

    page.goto(f"{smoke.self_url}/staff/carrier-invoices")
    page.get_by_role("combobox", name="Carrier").select_option(label=carrier)
    page.get_by_label("Invoice file, as the carrier gives it").set_input_files(file)
    page.get_by_role("button", name="Upload").click()
    reload_until(page, re.compile(r"^Differences to decide \([1-9]"))
    number = download.value.suggested_filename.removesuffix(".csv")
    page.get_by_role("link", name=number).click()
    page.get_by_role("link", name=re.compile("to decide$")).first.click()
    page.get_by_label("Who bears it").select_option("ours")
    page.get_by_label("Cause").select_option("our_rate_table")
    page.get_by_role("button", name="Decide").click()
    expect(page.get_by_role("status")).to_have_text("decided: ours")
    assert watched.refused == [], watched.refused


def test_the_staff_pages_load_under_the_policy(smoke: Smoke, browser: Browser) -> None:
    """Each staff page, the quote's share bar among them, with rows from
    the journeys above."""
    email = "policy-staff@example.com"
    secret = enroll_staff(email)
    watched = sign_in_staff(browser, smoke.self_url, email, secret)
    for link in (
        "/staff/markets",
        "/staff/markets?country=SG&goods=500.00&currency=SGD&hs=610910"
        "&origin=VN&weight=1000&length=200&width=150&height=100",
        "/staff/markets/answers",
        "/staff/markets/data",
        "/staff/markets/sessions",
        "/staff/settlement",
        "/staff/bank",
        "/staff/carrier-invoices",
        "/staff/carrier-differences",
        "/staff/carrier-unbilled?days=0",
        "/staff/shipments",
    ):
        answer = watched.page.goto(f"{smoke.self_url}{link}")
        assert answer is not None and answer.status == 200, link
    assert watched.refused == [], watched.refused

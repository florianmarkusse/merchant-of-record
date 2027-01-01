"""A storefront in a real browser (docs/design-storefront.md §6), at a host of its own
under `localhost`: our example, which the seed makes, and the Sandbox Shop's, from its
products to our checkout, without a script and under the pages' own policy. Its merchant
takes it live in our app first."""

import re

from playwright.sync_api import Browser, expect

from tests_browser.conftest import PORT, Smoke, enroll_staff
from tests_browser.paying import (
    DECIDED_WITHIN_MS,
    give_address,
    pay,
    reload_until,
    type_card,
)
from tests_browser.signing_in import (
    grant_merchant_access,
    sign_in_merchant,
    sign_in_staff,
)
from tests_browser.watched import open_page


def test_our_example_shows_made_up_goods_and_sells_none(
    smoke: Smoke, browser: Browser
) -> None:
    opened = open_page(browser, f"http://example.localhost:{PORT}/", javascript=False)
    page = opened.page
    page.get_by_role("link", name="Singapore").click()
    expect(page.get_by_text("This is an example shop")).to_be_visible()
    page.get_by_role("link", name="Linen dress").click()
    page.get_by_role("button", name="Put in cart").click()
    expect(page.get_by_role("heading", name="Your cart")).to_be_visible()
    expect(page.get_by_text("Linen dress (S)", exact=True)).to_be_visible()
    expect(page.get_by_role("button", name="Go to checkout")).to_have_count(0)
    assert opened.refused == []


ADMIN = "_fake/shop/signed/sandbox-signed/sandbox-shop.example/admin"


def _go_live(smoke: Smoke, browser: Browser) -> None:
    opened = open_page(browser, f"{smoke.self_url}/{ADMIN}")
    app = opened.page.frame_locator("#app")
    app.get_by_role("link", name="Storefront", exact=True).click()
    app.get_by_role("button", name="Go live").click()
    expect(app.get_by_role("status")).to_contain_text("Your storefront is live")
    app.get_by_role("link", name="Share your store").click()
    address = app.get_by_label("Your storefront")
    expect(address).to_have_value(f"http://sandbox-shop.localhost:{PORT}")
    # Selected whole, to be copied.
    address.focus()
    selected = address.evaluate("each => each.selectionEnd - each.selectionStart")
    assert selected == len(address.input_value())
    assert opened.refused == [], opened.refused


def test_a_cart_leads_from_the_merchants_host_to_our_checkout(
    smoke: Smoke, browser: Browser
) -> None:
    """The policy has to let the form through to another host, which only a browser
    holds it to."""
    _go_live(smoke, browser)
    home = f"http://sandbox-shop.localhost:{PORT}/?country=SG"
    opened = open_page(browser, home, javascript=False)
    page = opened.page
    page.get_by_role("link", name="Cotton T-shirt").click()
    page.get_by_label("Quantity").fill("2")
    page.get_by_role("button", name="Put in cart").click()
    # The page looks again by itself while the vendors are asked.
    expect(page.get_by_text("Estimated total")).to_be_visible(timeout=30_000)
    page.get_by_role("button", name="Go to checkout").click()
    page.wait_for_url(f"{smoke.self_url}/c/**")
    expect(page.get_by_text("2 × Cotton T-shirt")).to_be_visible()
    assert opened.refused == []
    _pay_and_confirm(smoke, browser, page.url)


def _pay_and_confirm(smoke: Smoke, browser: Browser, checkout: str) -> None:
    """The order waits for its merchant, which confirms it and gets its label: a file
    that only a request with the platform's session gets."""
    buyer = open_page(browser, checkout)
    give_address(buyer.page)
    pay(buyer.page, "Card")
    type_card(buyer.page, "4242424242424242")
    buyer.page.wait_for_url(re.compile(r"/o/"), timeout=DECIDED_WITHIN_MS)
    expect(buyer.page.get_by_text("is checking that it has")).to_be_visible()
    opened = open_page(browser, f"{smoke.self_url}/{ADMIN}")
    app = opened.page.frame_locator("#app")
    app.get_by_role("link", name="Orders", exact=True).click()
    app.get_by_role("button", name="Confirm stock & get label").click()
    expect(app.get_by_role("status")).to_contain_text("Confirmed")
    # The buyer's page has its number once the label is there.
    reload_until(buyer.page, "Tracking number:")
    app.get_by_role("link", name="Orders", exact=True).click()
    label = app.get_by_role("link", name="Get the label")
    with opened.page.expect_download() as downloading:
        label.click()
    assert downloading.value.suggested_filename.startswith("label-")
    assert downloading.value.path().read_bytes().startswith(b"%PDF")
    assert opened.refused == [], opened.refused
    _label_signed_in(smoke, browser)


def _label_signed_in(smoke: Smoke, browser: Browser) -> None:
    """The same order, for a person who signed in to us with a browser that runs no
    script: a form we refuse keeps what was typed, and the label is a plain link."""
    email = "smoke@example.com"
    staff_email = "staff-for-smoke@example.com"
    secret = enroll_staff(staff_email)
    staff = sign_in_staff(browser, smoke.self_url, staff_email, secret).page
    grant_merchant_access(staff, "Sandbox Shop", email)
    staff.context.close()
    opened = sign_in_merchant(browser, smoke.self_url, email)
    page = opened.page
    page.get_by_role("link", name="sandbox-shop.example").first.click()
    page.get_by_role("link", name="Boxes").click()
    for label, value in (
        ("Length (mm)", "200"),
        ("Width (mm)", "150"),
        ("Height (mm)", "50"),
        ("Weight of the empty box (g)", "40"),
        ("Most weight of goods it takes (g)", "900"),
    ):
        page.get_by_label(label).fill(value)
    # The browser takes a blank for a name, and the server does not.
    page.get_by_role("textbox", name=re.compile("^Name")).fill("  ")
    page.get_by_role("button", name="Save the box").click()
    expect(page.get_by_role("alert")).to_contain_text("Not saved")
    expect(page.get_by_label("Length (mm)")).to_have_value("200")
    page.get_by_role("link", name="Orders", exact=True).click()
    with page.expect_download() as downloading:
        page.get_by_role("link", name=re.compile("^Get the label")).click()
    assert downloading.value.path().read_bytes().startswith(b"%PDF")
    assert opened.refused == [], opened.refused

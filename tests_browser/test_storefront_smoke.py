"""A storefront in a real browser (docs/design-storefront.md §6), at a host of its own
under `localhost`: our example, which the seed makes, and the Sandbox Shop's, from its
products to our checkout, without a script and under the pages' own policy. Its merchant
takes it live in our app first."""

from playwright.sync_api import Browser, expect

from tests_browser.conftest import PORT, Smoke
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

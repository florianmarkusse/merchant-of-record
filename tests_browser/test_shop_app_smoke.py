"""Our app in a shop's admin in a real browser (docs/design-storefront.md §9), at the
fake platform the seed installed it at: framed under the shell's own policy, each
request with a session the platform's script gets from the admin around it."""

import re

import httpx2
import pytest
from playwright.sync_api import Browser, Error, FrameLocator, Page, expect

from tests_browser.conftest import Smoke
from tests_browser.watched import Watched, open_page


# Together long enough for the worker to read the shop: the page does not load itself.
LOOKS = 30
LOOK_MS = 1000
SHOP = "sandbox-shop.example"


def _shop(smoke: Smoke, flavour: str) -> str:
    return f"{smoke.self_url}/_fake/shop/{flavour}/sandbox-{flavour}/{SHOP}"


def _put(smoke: Smoke, flavour: str, product: str) -> None:
    """The merchant makes a product there, which our app is told of once it opened."""
    answer = httpx2.post(
        f"{_shop(smoke, flavour)}/products",
        json={
            "product": product,
            "title": f"Linen scarf {product}",
            "description": "<p>Woven.</p>",
            "product_type": "Scarves",
            "active": True,
            "option_names": ["Colour"],
            "variants": [
                {
                    "variant": f"{product}-1",
                    "option_values": ["Blue"],
                    "sku": product,
                    "price_minor": 550_000,
                    "currency": "VND",
                    "weight_g": None,
                    "item": f"item-{product}",
                }
            ],
            "pools": [{"item": f"item-{product}", "stock": 4}],
        },
    )
    assert answer.status_code == 204, answer.text


def _opened(smoke: Smoke, browser: Browser, flavour: str) -> Watched:
    return open_page(browser, f"{_shop(smoke, flavour)}/admin")


def _app(page: Page) -> FrameLocator:
    return page.frame_locator("#app")


def _heading(page: Page, words: str) -> None:
    expect(_app(page).get_by_role("heading", level=1)).to_have_text(words)


@pytest.mark.parametrize("flavour", ["signed", "rotating"])
def test_a_merchant_opens_the_app_and_enters_what_its_product_lacks(
    smoke: Smoke, browser: Browser, flavour: str
) -> None:
    # The seed links each fake shop to one merchant, whose products are shown together.
    product = f"{flavour}-1"
    _put(smoke, flavour, product)
    watched = _opened(smoke, browser, flavour)
    page = watched.page
    app = _app(page)
    _heading(page, "Products")
    link = app.get_by_role("link", name=f"Linen scarf {product}")
    for _ in range(LOOKS):
        try:
            link.wait_for(timeout=LOOK_MS)
            break
        except Error:  # not there yet
            app.get_by_role("link", name="Products", exact=True).click()
    link.click()
    _heading(page, f"Linen scarf {product}")
    app.get_by_label("Weight of one, in grams").fill("120")
    app.get_by_role("button", name="Save", exact=True).click()
    expect(app.get_by_role("status")).to_have_text("Saved.")
    expect(app.get_by_label("Weight of one, in grams")).to_have_value("120")

    # The frame's address keeps the page: the browser's Back leads to the one before.
    page.evaluate("history.back()")
    _heading(page, "Products")
    page.evaluate("history.forward()")
    _heading(page, f"Linen scarf {product}")

    # Out of the frame, to the product in the shop.
    app.get_by_role("link", name="See it in your shop").click()
    page.wait_for_url(re.compile(rf"/admin/products/{product}$"))
    assert watched.refused == [], watched.refused


def test_a_refused_form_keeps_what_was_typed(smoke: Smoke, browser: Browser) -> None:
    watched = _opened(smoke, browser, "signed")
    page = watched.page
    app = _app(page)
    _heading(page, "Products")
    app.get_by_role("link", name="Boxes").click()
    _heading(page, "Boxes")
    values = {
        "Length (mm)": "200",
        "Width (mm)": "150",
        "Height (mm)": "50",
        "Weight of the empty box (g)": "40",
        "Most weight of goods it takes (g)": "900",
    }
    for label, value in values.items():
        app.get_by_label(label).fill(value)
    # The browser takes a blank for a name, and the server does not.
    app.get_by_role("textbox", name=re.compile("^Name")).fill("  ")
    app.get_by_role("button", name="Save the box").click()
    expect(app.get_by_role("alert")).to_contain_text("Not saved")
    expect(app.get_by_label("Length (mm)")).to_have_value("200")
    app.get_by_role("textbox", name=re.compile("^Name")).fill("Smoke box")
    app.get_by_role("button", name="Save the box").click()
    expect(app.get_by_role("status")).to_have_text("Saved.")
    expect(app.get_by_role("cell", name="Smoke box", exact=True)).to_be_visible()
    app.get_by_role("button", name="Remove Smoke box").click()
    expect(app.get_by_role("status")).to_have_text("Removed.")
    assert watched.refused == [], watched.refused


def test_a_shop_that_removed_the_app_meanwhile_is_told_so(
    smoke: Smoke, browser: Browser
) -> None:
    watched = _opened(smoke, browser, "strict")
    page = watched.page
    _heading(page, "Products")
    removed = httpx2.post(f"{_shop(smoke, 'strict')}/uninstall", json={})
    assert removed.status_code in (200, 204), removed.text
    # No session comes any more, so our server refuses the request.
    _app(page).get_by_role("link", name="Boxes").click()
    _heading(page, "Your session is over")


def test_another_site_cannot_frame_the_app(smoke: Smoke, browser: Browser) -> None:
    """The same server by another name is another origin."""
    admin = f"{_shop(smoke, 'signed')}/admin"
    watched = open_page(browser, admin.replace("127.0.0.1", "localhost"))
    expect(watched.page.get_by_role("heading", level=1)).to_be_visible()
    expect(_app(watched.page).get_by_role("heading", level=1)).to_have_count(0)
    assert any("frame-ancestors" in said for said in watched.refused), watched.refused

"""Buying from abroad in a merchant's own shop (docs/design-in-shop.md §2) in a real
browser, with every page's own policy: its merchant makes a key in our app, and a buyer
in the fake shop asks us from its cart without a script. The seeded shop has nothing
that may be sold abroad, so our answer is a refusal; the way on to our checkout is in
`tests/extension/test_protocol.py`."""

import re

import httpx2
from playwright.sync_api import Browser, expect

from tests_browser.conftest import Smoke
from tests_browser.watched import open_page


SHOP = "_fake/shop/signed/sandbox-signed/sandbox-shop.example"
SCARF: dict[str, object] = {
    "product": "scarf-1",
    "title": "Silk scarf",
    "description": "Woven by hand.",
    "product_type": "Scarves",
    "active": True,
    "pools": [{"item": "scarf-1", "stock": 3}],
    "variants": [
        {
            "variant": "scarf-1-red",
            "option_values": [],
            "sku": "SCARF-RED",
            "price_minor": 250_000,
            "currency": "VND",
            "weight_g": 80,
            "item": "scarf-1",
            "origin_country": "VN",
            "hs_code": None,
        }
    ],
}


def _tell_the_shop(smoke: Smoke, path: str, body: dict[str, object]) -> None:
    answer = httpx2.post(
        f"{smoke.self_url}/{SHOP}/{path}",
        json=body,
        headers={"origin": smoke.self_url},
    )
    assert answer.is_success, answer.text


def _put_a_key_in(smoke: Smoke, browser: Browser) -> None:
    opened = open_page(browser, f"{smoke.self_url}/{SHOP}/admin")
    app = opened.page.frame_locator("#app")
    app.get_by_role("link", name="Sell in your shop").click()
    app.get_by_role("button", name=re.compile("Make a (new )?key")).click()
    key = app.get_by_text(re.compile(r"^shop_[0-9a-f]{32}\.")).inner_text()
    assert opened.refused == [], opened.refused
    _tell_the_shop(smoke, "extension-key", {"key": key})


def test_a_buyer_in_the_shop_reads_why_its_cart_cannot_be_bought_from_abroad(
    smoke: Smoke, browser: Browser
) -> None:
    _put_a_key_in(smoke, browser)
    _tell_the_shop(smoke, "products", SCARF)
    shelves = f"{smoke.self_url}/{SHOP}/cart"
    opened = open_page(browser, shelves, javascript=False)
    page = opened.page
    page.get_by_label("Silk scarf, scarf-1-red").fill("2")
    page.get_by_role("button", name="To the cart").click()
    page.get_by_label("Your country").fill("SG")
    page.get_by_role("button", name="Buy from abroad").click()
    said = page.get_by_role("alert")
    expect(said).to_have_text("Some of your cart cannot be bought from abroad.")
    expect(page.get_by_text("This is not sold abroad.")).to_be_visible()
    # Its form leads on from here too.
    page.get_by_role("button", name="Buy from abroad").click()
    expect(page.get_by_role("heading", name="Your cart")).to_be_visible()
    assert opened.refused == [], opened.refused

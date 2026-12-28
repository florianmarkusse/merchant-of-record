"""A buyer at our checkout, from its address to the card. Every one is made up."""

import re
import time

import playwright.sync_api
from playwright.sync_api import Page


ADDRESS = {
    "Full name": "Tan Mei Ling",
    "Email": "mei@example.test",
    "Address": "1 Example Road",
    "City or district": "Singapore",
    "Postcode": "123456",
    "Phone number": "9123 4567",
}
# Long enough for the worker, the PSP's webhook and the page's next look.
DECIDED_WITHIN_MS = 30_000
RELOAD_AFTER_MS = 500


def give_address(page: Page) -> None:
    page.get_by_role("combobox", name=re.compile("^Country")).select_option(
        label="Singapore"
    )
    for label, value in ADDRESS.items():
        page.get_by_role("textbox", name=label, exact=True).fill(value)
    page.get_by_role("button", name="See the price").click()


def pay(page: Page, method: str) -> None:
    page.get_by_role("radio", name=re.compile(method)).check()
    page.get_by_role("button", name=re.compile(r"^Pay ")).click()


def type_card(page: Page, number: str) -> None:
    frame = page.frame_locator("#card-fields iframe")
    frame.get_by_label("Card number").fill(number)
    frame.get_by_label("Expiry (MM/YY)").fill("12/30")
    frame.get_by_label("CVC").fill("123")
    frame.get_by_role("button", name="Pay").click()


def reload_until(page: Page, text: str | re.Pattern[str]) -> None:
    """Neither the order page nor a staff page follows the worker by itself."""
    deadline = time.monotonic() + DECIDED_WITHIN_MS / 1000
    while time.monotonic() < deadline:
        try:
            page.get_by_text(text).first.wait_for(timeout=RELOAD_AFTER_MS)
        except playwright.sync_api.TimeoutError:
            page.reload()
        else:
            return
    raise AssertionError(f"never said {text!r}")

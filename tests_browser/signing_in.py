"""Signing in to us in a real browser that runs no script (docs/design-sign-in.md)."""

import re
from pathlib import Path

from playwright.sync_api import Browser, expect

from mor.emails import PREVIEW_FILE
from tests_browser.conftest import Smoke
from tests_browser.watched import Watched, open_page


def _newest_code(log: Path) -> str:
    """The server writes a mail to `@example.com` there once it answered."""
    codes = re.findall(r"sign in is (\d{6})", log.read_text())
    return str(codes[-1])


def sign_in(smoke: Smoke, browser: Browser, merchant: str, email: str) -> Watched:
    """Staff give the person the merchant's pages first."""
    staff = open_page(browser, f"{smoke.self_url}/staff/merchants").page
    staff.get_by_role("link", name=merchant, exact=True).click()
    staff.locator("form[action$='/people'] input[type=email]").fill(email)
    staff.locator("form[action$='/people'] button").click()
    expect(staff.get_by_text(email)).to_be_visible()
    opened = open_page(browser, f"{smoke.self_url}/sign-in", javascript=False)
    page = opened.page
    page.get_by_label("Email address").fill(email)
    page.get_by_role("button", name="Send me a code").click()
    page.get_by_label("Code of six digits").fill(_newest_code(PREVIEW_FILE))
    page.get_by_role("button", name="Sign in").click()
    expect(page.get_by_role("heading", level=1)).to_have_text("Your merchants")
    return opened

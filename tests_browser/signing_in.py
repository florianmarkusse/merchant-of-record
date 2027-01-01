"""Walk the real sign-in forms using the server's synthetic email previews."""

import re
from datetime import UTC, datetime

from playwright.sync_api import Browser, Page, expect

from mor.emails import PREVIEW_FILE
from mor.staff.totp import code_at, step_of
from tests_browser.watched import Watched, open_page


def wall_clock_for_outside_state() -> datetime:
    """The running server checks TOTP against its own real clock."""
    return datetime.now(UTC)


def enrollment_secret(enrolled: str) -> str:
    found = re.search(r"TOTP secret \(shown once\): (\S+)", enrolled)
    if found is None:
        raise ValueError("Staff enrollment did not issue an authenticator secret")
    return found.group(1)


def _request_code(page: Page, email: str, message: str) -> str:
    page.get_by_label("Email address").fill(email)
    with PREVIEW_FILE.open("a+b") as previews:
        start = previews.tell()
        page.get_by_role("button", name="Send me a code").click()
        previews.seek(start)
        delivered = previews.read().decode("utf-8")
    pattern = (
        rf"^To: {re.escape(email)}\nSubject: [^\n]+\n\n{re.escape(message)} (\d{{6}})\."
    )
    found = re.search(pattern, delivered, re.MULTILINE)
    if found is None:
        raise ValueError("No matching sign-in email in this checkout's preview log")
    return found.group(1)


def sign_in_staff(browser: Browser, url: str, email: str, secret: str) -> Watched:
    opened = open_page(browser, f"{url}/staff/sign-in", javascript=False)
    page = opened.page
    code = _request_code(page, email, "Your staff sign-in code is")
    page.get_by_label("Email code (six digits)").fill(code)
    totp = code_at(secret, step_of(wall_clock_for_outside_state()))
    page.get_by_label("Authenticator app code (six digits)").fill(totp)
    page.get_by_role("button", name="Sign in").click()
    expect(page.get_by_role("heading", level=1)).to_have_text("Merchants")
    return opened


def grant_merchant_access(staff: Page, merchant: str, email: str) -> None:
    staff.get_by_role("link", name=merchant, exact=True).click()
    staff.locator("form[action$='/people'] input[type=email]").fill(email)
    staff.locator("form[action$='/people'] button").click()
    expect(staff.get_by_text(email)).to_be_visible()


def sign_in_merchant(browser: Browser, url: str, email: str) -> Watched:
    opened = open_page(browser, f"{url}/sign-in", javascript=False)
    page = opened.page
    code = _request_code(page, email, "Your code to sign in is")
    page.get_by_label("Code of six digits").fill(code)
    page.get_by_role("button", name="Sign in").click()
    expect(page.get_by_role("heading", level=1)).to_have_text("Your merchants")
    return opened

"""Signing in to us in a real browser that runs no script (docs/design-sign-in.md)."""

import re
from datetime import UTC, datetime
from pathlib import Path

from playwright.sync_api import Browser, expect

from mor.emails import PREVIEW_FILE
from mor.staff.totp import code_at, step_of
from tests_browser.conftest import Smoke, run_command
from tests_browser.watched import Watched, open_page


def wall_clock_for_outside_state() -> datetime:
    """The running smoke server checks TOTP against its own real clock."""
    return datetime.now(UTC)


def _newest_code(log: Path) -> str:
    """The server writes a mail to `@example.com` there once it answered."""
    codes = re.findall(r"sign in is (\d{6})", log.read_text())
    return str(codes[-1])


def _newest_staff_code(log: Path) -> str:
    codes = re.findall(r"staff sign-in code is (\d{6})", log.read_text())
    return str(codes[-1])


def sign_in_staff(smoke: Smoke, browser: Browser, email: str) -> Watched:
    """Enroll a fresh staff person via CLI and sign in with email code + TOTP."""
    enrolled = run_command("python", "-m", "mor.staff", "enroll", email)
    totp_match = re.search(r"TOTP secret \(shown once\): (\S+)", enrolled)
    assert totp_match is not None, enrolled
    opened = open_page(browser, f"{smoke.self_url}/staff/sign-in", javascript=False)
    page = opened.page
    page.get_by_label("Email address").fill(email)
    page.get_by_role("button", name="Send me a code").click()
    page.get_by_label("Email code (six digits)").fill(_newest_staff_code(PREVIEW_FILE))
    totp = code_at(totp_match.group(1), step_of(wall_clock_for_outside_state()))
    page.get_by_label("Authenticator app code (six digits)").fill(totp)
    page.get_by_role("button", name="Sign in").click()
    expect(page.get_by_role("heading", level=1)).to_have_text("Merchants")
    return opened


def sign_in(smoke: Smoke, browser: Browser, merchant: str, email: str) -> Watched:
    """Staff give the person the merchant's pages first."""
    staff_email = f"staff-for-{email}"
    staff = sign_in_staff(smoke, browser, staff_email).page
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

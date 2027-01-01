"""Sign in to the laptop's synthetic test setup and save Playwright state."""

import argparse
import asyncio
import os
import random
from pathlib import Path

from playwright.sync_api import Error, sync_playwright

from mor.config import DEFAULT_SELF_URL
from mor.seed import SANDBOX_MERCHANT
from tests_browser.signing_in import (
    enrollment_secret,
    grant_merchant_access,
    sign_in_merchant,
    sign_in_staff,
)


LOCAL_ENV = Path.home() / "Desktop/merchant-of-record/.env.sandbox"
LOCAL_DATABASE = "postgresql:///mor_sandbox?host=/var/run/postgresql"


async def enroll_staff(email: str, env: dict[str, str]) -> str:
    process = await asyncio.create_subprocess_exec(
        "uv",
        "run",
        "--env-file",
        str(LOCAL_ENV),
        "python",
        "-m",
        "mor.staff",
        "enroll",
        email,
        env=env,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    output, _ = await process.communicate()
    if process.returncode != 0:
        raise SystemExit(
            "Local staff enrollment failed. Check mor_sandbox and .env.sandbox."
        )
    return enrollment_secret(output.decode())


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("role", choices=("staff", "merchant"))
    args = parser.parse_args()
    session = os.environ.get("CONVENTIONS_SESSION_DISK")
    if not session or not Path(session).is_dir():
        parser.error("Start the session with work to get a session folder.")
    if not LOCAL_ENV.is_file():
        parser.error(
            "Set up the laptop's test server first (docs/design-test-setup.md)."
        )

    env = {
        name: value for name, value in os.environ.items() if not name.startswith("PG")
    }
    env.pop("SECRET_KEYS", None)
    env.update(
        ENVIRONMENT="test", DATABASE_URL=LOCAL_DATABASE, SELF_URL=DEFAULT_SELF_URL
    )
    rng = random.SystemRandom()
    suffix = f"{rng.getrandbits(96):024x}"
    staff_email = f"playwright-staff-{suffix}@example.com"
    destination = Path(session) / f"local-{args.role}-{suffix}.json"
    try:
        secret = asyncio.run(enroll_staff(staff_email, env))
        with sync_playwright() as driver, driver.chromium.launch() as browser:
            opened = sign_in_staff(browser, DEFAULT_SELF_URL, staff_email, secret)
            if args.role == "merchant":
                email = f"playwright-merchant-{suffix}@example.com"
                grant_merchant_access(opened.page, SANDBOX_MERCHANT[1], email)
                opened.page.context.close()
                opened = sign_in_merchant(browser, DEFAULT_SELF_URL, email)
            destination.touch(mode=0o600, exist_ok=False)
            opened.page.context.storage_state(path=destination)
    except Error:
        raise SystemExit(
            "Playwright could not complete local sign-in. Check Chromium, the local "
            "test server and, for merchant sign-in, the seeded Sandbox Shop."
        ) from None
    except ValueError as mistake:
        raise SystemExit(str(mistake)) from None
    print(destination)


if __name__ == "__main__":
    main()

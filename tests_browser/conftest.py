"""The browser smoke suite's setup (docs/design-payments.md §4, card fields;
docs/design-architecture.md §10): a test setup of its own, the real server
and worker against `mor_smoke` on the checkout's test cluster, on its own
port, so it never touches `mor_sandbox` or `mor_test`. Not part of `uv run
pytest` (testpaths is tests/); run it with `uv run pytest tests_browser`,
and nightly beside the soak.

    the database dropped and made, migrated, the markets loaded
    the server and the worker started; each confirmed bound in its log
    the seed: fake accounts, the Sandbox Shop and its API key
"""

import os
import re
import subprocess
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import pytest
from playwright.sync_api import Browser, sync_playwright
from postgresql_kit.administration import replace_database

import tests.cluster
from mor.config import DEV_SECRET_KEYS
from tests_browser.signing_in import enrollment_secret


# Every test fails on a thread started outside `thread_audit_allowed`
# (fuzzing.md, Checks).
pytest_plugins = ["fuzz_check.thread_audit"]


def pytest_configure(config: pytest.Config) -> None:
    # Nothing is captured yet, so a copy of stderr reaches the terminal later on.
    config.stash[tests.cluster.TERMINAL] = os.dup(2)


@pytest.fixture(scope="session")
def thread_audit_allowed() -> frozenset[str]:
    return frozenset()


REPO = Path(__file__).resolve().parent.parent
SMOKE_DB = tests.cluster.SMOKE_DB
DATABASE_URL = tests.cluster.url(SMOKE_DB)
PORT = 8742
SELF_URL = f"http://127.0.0.1:{PORT}"
ENV = {
    **os.environ,
    "ENVIRONMENT": "test",
    "SECRET_KEYS": DEV_SECRET_KEYS,
    "DATABASE_URL": DATABASE_URL,
    "SELF_URL": SELF_URL,
    # Beside the storefronts, as in the sandbox (deploy/deploy.py).
    "FAKE_PSP_BROWSER_ORIGIN": f"http://fake-psp.localhost:{PORT}",
}
BOUND_WITHIN_SECONDS = 30


@dataclass(frozen=True)
class Smoke:
    self_url: str
    api_key: str


def run_command(*args: str) -> str:
    done = subprocess.run(
        ["uv", "run", *args],
        cwd=REPO,
        env=ENV,
        capture_output=True,
        text=True,
        check=False,
    )
    assert done.returncode == 0, f"{args}: {done.stdout}\n{done.stderr}"
    return done.stdout


def enroll_staff(email: str) -> str:
    return enrollment_secret(run_command("python", "-m", "mor.staff", "enroll", email))


def _wait_for(log: Path, ready: str, process: subprocess.Popen[bytes]) -> None:
    deadline = time.monotonic() + BOUND_WITHIN_SECONDS
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise AssertionError(f"exited early:\n{log.read_text()}")
        if ready in log.read_text():
            return
        time.sleep(0.2)
    raise AssertionError(f"not ready in {BOUND_WITHIN_SECONDS} s:\n{log.read_text()}")


@pytest.fixture(scope="session")
def smoke_cluster(request: pytest.FixtureRequest) -> Iterator[None]:
    """The checkout's cluster, running, and `mor_smoke` held by this run."""
    with tests.cluster.only_run(
        tests.cluster.SMOKE_LOCK,
        request.config.stash[tests.cluster.TERMINAL],
        databases=(SMOKE_DB,),
    ):
        yield


@pytest.fixture(scope="session")
def smoke(
    smoke_cluster: None, tmp_path_factory: pytest.TempPathFactory
) -> Iterator[Smoke]:
    logs = tmp_path_factory.mktemp("smoke")
    replace_database(DATABASE_URL)
    run_command("python", "-m", "mor.db.migrate")
    run_command("python", "-m", "mor.dev_vendors.migrate")
    run_command("python", "-m", "mor.markets.load", "--write")
    # The pages' scripts and the fake PSP's, from ts/.
    subprocess.run(["npx", "tsc"], cwd=REPO, check=True)
    started: list[subprocess.Popen[bytes]] = []
    try:
        for name, module, ready in (
            ("server", "mor.web.serve", "Application startup complete"),
            ("worker", "mor.messaging.worker", ""),
        ):
            log = logs / f"{name}.log"
            with log.open("wb") as out:
                process = subprocess.Popen(
                    ["uv", "run", "python", "-m", module],
                    cwd=REPO,
                    env=ENV,
                    stdout=out,
                    stderr=subprocess.STDOUT,
                )
            started.append(process)
            _wait_for(log, ready, process)
        seeded = run_command("python", "-m", "mor.seed")
        found = re.search(r"API key \(shown once\): (\S+)", seeded)
        assert found is not None, seeded
        yield Smoke(SELF_URL, found.group(1))
    finally:
        for process in started:
            process.terminate()
        for process in started:
            process.wait(timeout=10)


@pytest.fixture(scope="session")
def browser() -> Iterator[Browser]:
    with sync_playwright() as driver:
        launched = driver.chromium.launch()
        yield launched
        launched.close()

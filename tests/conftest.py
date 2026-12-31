import asyncio
import os
import random
from collections.abc import Iterator
from datetime import UTC, datetime

import pytest
from hypothesis import HealthCheck, Phase, Verbosity, settings
from postgresql_kit.administration import replace_database_async
from postgresql_kit.connection import transaction
from postgresql_kit.migration_runner import Migrated
from postgresql_test_kit.digest import make_digest_view_async

from mor.config import Environment
from mor.db.connect import connect
from mor.db.migrate import migrate
from mor.dev_vendors.migrate import migrate_fakes
from tests.budget import Profile
from tests.cluster import (
    SCRATCH_DB,
    SUITE_LOCK,
    SUITE_LOCK_BASE,
    TERMINAL,
    TEST_DB,
    WORKER,
    only_run,
)
from tests.helpers import SCRATCH_URL, TEST_URL, empty_tables
from tests.run_clock import make_moments_view


# Every test fails on a thread started outside `thread_audit_allowed`
# (fuzzing.md, Checks).
pytest_plugins = ["fuzz_check.thread_audit"]


def pytest_configure(config: pytest.Config) -> None:
    # Nothing is captured yet, so a copy of stderr reaches the terminal later
    # on too: from an xdist worker as well, whose stdout goes nowhere.
    config.stash[TERMINAL] = os.dup(2)


@pytest.fixture(scope="session")
def thread_audit_allowed() -> frozenset[str]:
    """typed-checks runs mypy, whose parser always starts a thread pool;
    Starlette's FileResponse (used by sync_kit.client.sync_js_response) uses
    anyio worker threads. No code of ours starts a thread."""
    return frozenset({"anyio", "mypy"})


# Hypothesis profiles (design-architecture.md §10). "dev" is the small budget
# inside every `uv run pytest`, on the fixed seed of pyproject.toml. "soak"
# is the long run: `HYPOTHESIS_PROFILE=soak uv run pytest`. A failure it finds
# is pinned as an @example in the test (a concurrent run's seed: `pinned`). All
# print a failure's @reproduce_failure blob, which replays just that example on
# that commit, whatever the seed. Nothing is timed (fuzzing.md): a busy machine
# is not a failure, and the soak's hang guard catches a real hang.
UNTIMED = [HealthCheck.too_slow]
settings.register_profile(
    "dev",
    max_examples=200,
    deadline=None,
    suppress_health_check=UNTIMED,
    print_blob=True,
)
# The nightly soak gives each target an example budget (SOAK_EXAMPLES), so
# pytest ends by itself and reports; a time limit cut it off unreliably
# (design-test-setup §5).
settings.register_profile(
    "soak",
    max_examples=int(os.environ.get("SOAK_EXAMPLES", "100000")),
    deadline=None,
    suppress_health_check=UNTIMED,
    print_blob=True,
)
# The replay check's two runs (fuzz_check.replay) must draw the same examples, so
# it never shrinks; at this verbosity Hypothesis prints every step.
settings.register_profile(
    "replay",
    max_examples=int(os.environ.get("SOAK_EXAMPLES", "50")),
    phases=[Phase.explicit, Phase.generate],
    database=None,
    verbosity=Verbosity.debug,
    deadline=None,
    suppress_health_check=UNTIMED,
    print_blob=True,
)


def _profile(name: str) -> Profile:
    match name:
        case "dev" | "soak" | "replay":
            return name
        case _:
            raise AssertionError(f"no HYPOTHESIS_PROFILE {name!r}")


PROFILE = _profile(os.environ.get("HYPOTHESIS_PROFILE", "dev"))
settings.load_profile(PROFILE)


@pytest.fixture(scope="session")
def hypothesis_profile() -> Profile:
    """For `tests.budget.examples`."""
    return PROFILE


@pytest.fixture
def rng() -> random.Random:
    """The test's one random source: ids made from two sources with one seed
    and one moment would be the same id."""
    return random.Random(0)


MIGRATED_AT = datetime(2026, 1, 1, tzinfo=UTC)


async def _migrate_test_database() -> None:
    ours = await migrate(TEST_URL, MIGRATED_AT)
    assert isinstance(ours, Migrated), ours
    fakes = await migrate_fakes(TEST_URL, Environment.TEST, MIGRATED_AT)
    assert isinstance(fakes, Migrated), fakes
    await make_moments_view(TEST_URL)
    async with await connect(TEST_URL) as conn, transaction(conn):
        await make_digest_view_async(conn, schemas=("public", "fake_vendor"))


@pytest.fixture(scope="session")
def test_cluster(request: pytest.FixtureRequest) -> Iterator[None]:
    """The checkout's cluster, running and held by this worker until it ends:
    two runs on the same database would empty each other's tables."""
    if WORKER:
        assert TEST_DB == f"mor_test_{WORKER}"
        assert SCRATCH_DB == f"mor_test_migrations_{WORKER}"
        assert SUITE_LOCK != SUITE_LOCK_BASE
    with only_run(
        SUITE_LOCK, request.config.stash[TERMINAL], databases=(TEST_DB, SCRATCH_DB)
    ):
        yield


@pytest.fixture(scope="session")
def migrated_test_database(test_cluster: None) -> str:
    """mor_test, created empty once per session and migrated with the real
    migrations/ and migrations_fake/ files: this is also the test that they
    apply cleanly."""
    asyncio.run(replace_database_async(TEST_URL))
    asyncio.run(_migrate_test_database())
    return TEST_URL


@pytest.fixture
def database_url(migrated_test_database: str) -> str:
    """The test database with every table empty. Tests commit for real, so
    commit-time checks (the ledger's balance trigger) run as in prod."""
    asyncio.run(empty_tables(TEST_URL))
    return migrated_test_database


@pytest.fixture
def scratch_database_url(test_cluster: None) -> str:
    """An empty database with no migrations."""
    asyncio.run(replace_database_async(SCRATCH_URL))
    return SCRATCH_URL

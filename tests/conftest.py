import asyncio
import os
import random
from collections.abc import Iterator
from datetime import UTC, datetime

import psycopg
import pytest
from fuzz_check.replay_postgresql import make_digest_view_async
from hypothesis import HealthCheck, Phase, Verbosity, settings

from mor.config import Environment
from mor.db.connect import connect, transaction
from mor.db.migrate import (
    MIGRATIONS_DIR,
    Migrated,
    MigrationRefused,
    migrate,
    read_migrations,
)
from mor.fakes.migrate import migrate_fakes
from tests.cluster import (
    ADMIN_URL,
    SCRATCH_DB,
    SUITE_LOCK,
    SUITE_LOCK_BASE,
    TEST_DB,
    ensure_cluster,
    only_run,
)
from tests.helpers import SCRATCH_URL, TEST_URL, empty_tables
from tests.run_clock import make_moments_view


# Hypothesis profiles (plan-architecture.md §10). "dev" is the small budget
# inside every `uv run pytest`, on the fixed seed of pyproject.toml. "soak"
# is the long run: `HYPOTHESIS_PROFILE=soak uv run pytest`. A failure it finds
# is pinned as an @example in the test. All print a failure's
# @reproduce_failure blob, which replays just that example on that commit,
# whatever the seed. Nothing is timed (fuzzing.md): a busy machine is not a
# failure, and the soak's hang guard catches a real hang.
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
# (plan-test-setup §5).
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
settings.load_profile(os.environ.get("HYPOTHESIS_PROFILE", "dev"))


@pytest.fixture
def rng() -> random.Random:
    """The test's one random source: ids made from two sources with one seed
    and one moment would be the same id."""
    return random.Random(0)


MIGRATED_AT = datetime(2026, 1, 1, tzinfo=UTC)


async def _recreate_test_database() -> None:
    async with await psycopg.AsyncConnection.connect(
        ADMIN_URL, autocommit=True
    ) as admin:
        await admin.execute(f"DROP DATABASE IF EXISTS {TEST_DB} WITH (FORCE)")
        await admin.execute(f"CREATE DATABASE {TEST_DB}")


async def _recreate_scratch_database() -> None:
    async with await psycopg.AsyncConnection.connect(
        ADMIN_URL, autocommit=True
    ) as admin:
        await admin.execute(f"DROP DATABASE IF EXISTS {SCRATCH_DB} WITH (FORCE)")
        await admin.execute(f"CREATE DATABASE {SCRATCH_DB}")


async def _recreate_scratch_database_sorting_by_libc() -> None:
    async with await psycopg.AsyncConnection.connect(
        ADMIN_URL, autocommit=True
    ) as admin:
        await admin.execute(f"DROP DATABASE IF EXISTS {SCRATCH_DB} WITH (FORCE)")
        await admin.execute(
            f"CREATE DATABASE {SCRATCH_DB}"
            " LOCALE_PROVIDER libc LOCALE 'C.UTF-8' TEMPLATE template0"
        )


async def _migrate_test_database() -> None:
    files = await read_migrations(MIGRATIONS_DIR)
    assert not isinstance(files, MigrationRefused), files
    async with await connect(TEST_URL) as conn:
        result = await migrate(conn, files, MIGRATED_AT)
    assert not isinstance(result, MigrationRefused), result
    fakes = await migrate_fakes(TEST_URL, Environment.TEST, MIGRATED_AT)
    assert isinstance(fakes, Migrated), fakes
    await make_moments_view(TEST_URL)
    async with await connect(TEST_URL) as conn, transaction(conn):
        await make_digest_view_async(conn, schemas=("public", "fake_vendor"))


@pytest.fixture(scope="session")
def test_cluster(request: pytest.FixtureRequest) -> Iterator[None]:
    """The checkout's cluster, started, and held by this worker until it ends:
    two runs on the same database would empty each other's tables."""
    worker = os.environ.get("PYTEST_XDIST_WORKER", "")
    if worker:
        assert TEST_DB == f"mor_test_{worker}"
        assert SCRATCH_DB == f"mor_test_migrations_{worker}"
        assert SUITE_LOCK != SUITE_LOCK_BASE
    ensure_cluster()
    with only_run(SUITE_LOCK, request.config, databases=(TEST_DB, SCRATCH_DB)):
        yield


@pytest.fixture(scope="session")
def migrated_test_database(test_cluster: None) -> str:
    """mor_test, created empty once per session and migrated with the real
    migrations/ and migrations_fake/ files: this is also the test that they
    apply cleanly."""
    asyncio.run(_recreate_test_database())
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
    """An empty database with no migrations, for the runner's own tests."""
    asyncio.run(_recreate_scratch_database())
    return SCRATCH_URL


@pytest.fixture
def libc_database_url(test_cluster: None) -> str:
    """An empty database that sorts text by the OS's locale, which the
    runner refuses."""
    asyncio.run(_recreate_scratch_database_sorting_by_libc())
    return SCRATCH_URL

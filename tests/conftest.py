import asyncio
import os
from datetime import UTC, datetime

import psycopg
import pytest
from hypothesis import HealthCheck, settings

from mor.config import Environment
from mor.db.migrate import (
    MIGRATIONS_DIR,
    Migrated,
    MigrationRefused,
    migrate,
    read_migrations,
)
from mor.fakes.migrate import migrate_fakes
from tests.helpers import (
    ADMIN_URL,
    SCRATCH_URL,
    TEST_DATABASE,
    TEST_URL,
    empty_tables,
)


# Hypothesis profiles (plan-architecture.md §10). "dev" is the small budget
# inside every `uv run pytest`, on the fixed seed of pyproject.toml. "soak"
# is the long run: `HYPOTHESIS_PROFILE=soak uv run pytest`. A failure it finds
# is pinned as an @example in the test. Both print a failure's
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
settings.load_profile(os.environ.get("HYPOTHESIS_PROFILE", "dev"))


async def _recreate_test_database() -> None:
    async with await psycopg.AsyncConnection.connect(
        ADMIN_URL, autocommit=True
    ) as admin:
        match TEST_DATABASE:
            case "mor_test":
                await admin.execute("DROP DATABASE IF EXISTS mor_test WITH (FORCE)")
                await admin.execute("CREATE DATABASE mor_test")
            case "mor_soak":
                await admin.execute("DROP DATABASE IF EXISTS mor_soak WITH (FORCE)")
                await admin.execute("CREATE DATABASE mor_soak")


async def _recreate_scratch_database() -> None:
    async with await psycopg.AsyncConnection.connect(
        ADMIN_URL, autocommit=True
    ) as admin:
        match TEST_DATABASE:
            case "mor_test":
                await admin.execute(
                    "DROP DATABASE IF EXISTS mor_test_migrations WITH (FORCE)"
                )
                await admin.execute("CREATE DATABASE mor_test_migrations")
            case "mor_soak":
                await admin.execute(
                    "DROP DATABASE IF EXISTS mor_soak_migrations WITH (FORCE)"
                )
                await admin.execute("CREATE DATABASE mor_soak_migrations")


async def _migrate_test_database() -> None:
    files = await read_migrations(MIGRATIONS_DIR)
    assert not isinstance(files, MigrationRefused), files
    async with await psycopg.AsyncConnection.connect(TEST_URL) as conn:
        result = await migrate(conn, files, datetime.now(UTC))
    assert not isinstance(result, MigrationRefused), result
    fakes = await migrate_fakes(TEST_URL, Environment.TEST, datetime.now(UTC))
    assert isinstance(fakes, Migrated), fakes


@pytest.fixture(scope="session")
def migrated_test_database() -> str:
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
def scratch_database_url() -> str:
    """An empty database with no migrations, for the runner's own tests."""
    asyncio.run(_recreate_scratch_database())
    return SCRATCH_URL

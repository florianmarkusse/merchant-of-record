"""Applies `migrations/` with the shared runner (`postgresql_kit`).

uv run python -m mor.db.migrate            # DATABASE_URL, default mor_dev
"""

import asyncio
import os
import sys
from datetime import UTC, datetime
from pathlib import Path

from postgresql_kit.connection import connect
from postgresql_kit.migration_runner import (
    Migrated,
    MigrationRefused,
    run_pending_migrations,
)

from mor.config import load_settings


MIGRATIONS_DIR = Path(__file__).resolve().parents[3] / "migrations"

# One for our files and the fakes': they are migrated one after the other.
MIGRATION_LOCK_KEY = 7_201_100_001


async def migrate(database_url: str, now: datetime) -> Migrated | MigrationRefused:
    async with await connect(database_url) as conn:
        return await run_pending_migrations(
            conn, MIGRATIONS_DIR, lock_key=MIGRATION_LOCK_KEY, now=now
        )


async def _main() -> int:
    settings = load_settings(os.environ)
    result = await migrate(settings.database_url, datetime.now(UTC))
    match result:
        case Migrated(applied=applied):
            for name in applied:
                print(f"applied {name}")
            if not applied:
                print("up to date")
            return 0
        case MigrationRefused(reason=reason, detail=detail):
            print(f"refused: {reason}: {detail}", file=sys.stderr)
            return 1


if __name__ == "__main__":
    sys.exit(asyncio.run(_main()))

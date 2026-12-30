"""Load `docs/markets/` into the database as a new versioned set
(docs/design-quote.md §2).

    uv run python -m mor.markets.load            # show what would change
    uv run python -m mor.markets.load --write    # and write it

DATABASE_URL as everywhere (default mor_dev). Loading files equal to the
latest load writes nothing. The git commit is stored with the load, with
`+uncommitted` when docs/markets/ has changes not yet committed.
"""

import argparse
import asyncio
import os
import random
import sys
from datetime import UTC, datetime
from pathlib import Path

from postgresql_kit.connection import transaction

from mor.audit import Actor, ActorKind
from mor.config import load_settings
from mor.db.connect import connect
from mor.ids import ActorId
from mor.markets.changes import describe_changes
from mor.markets.source import error_text, parse, read_texts
from mor.markets.store import Loaded, Unchanged, load_market, market_in_force


MARKETS_DIR = Path(__file__).resolve().parents[3] / "docs" / "markets"
LOADER = Actor(ActorKind.SYSTEM, ActorId("markets.load"))


async def _git(directory: Path, *arguments: str) -> str | None:
    """What git prints for the checkout around `directory`, or None if it
    fails or is not installed."""
    try:
        child = await asyncio.create_subprocess_exec(
            "git",
            "-C",
            str(directory),
            *arguments,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
    except OSError:
        return None
    output, _ = await child.communicate()
    if child.returncode != 0:
        return None
    return output.decode().strip()


async def git_version(directory: Path) -> str:
    """The commit the files come from, or `unknown` outside a git checkout."""
    commit = await _git(directory, "rev-parse", "--short", "HEAD")
    if commit is None:
        return "unknown"
    changes = await _git(directory, "status", "--porcelain", "--", ".")
    if changes is None:
        return "unknown"
    return f"{commit}+uncommitted" if changes else commit


async def _main(directory: Path, write: bool) -> int:
    texts = read_texts(directory)
    if isinstance(texts, list):
        for error in texts:
            print(error_text(error))
        return 1
    market = parse(texts)
    if isinstance(market, list):
        for error in market:
            print(error_text(error))
        print(f"{len(market)} errors: nothing loaded")
        return 1
    settings = load_settings(os.environ)
    async with await connect(settings.database_url) as conn:
        if not write:
            _print_changes(describe_changes(await market_in_force(conn), market))
            print("dry run: run again with --write to load")
            return 0
        version = await git_version(directory)
        async with transaction(conn):
            lines = describe_changes(await market_in_force(conn), market)
            result = await load_market(
                conn, market, version, LOADER, datetime.now(UTC), random.SystemRandom()
            )
    match result:
        case Unchanged(load_id=load_id):
            print(f"unchanged: load {load_id} already holds these files")
        case Loaded(load_id=load_id):
            _print_changes(lines)
            print(f"wrote load {load_id}")
    return 0


def _print_changes(lines: list[str]) -> None:
    if not lines:
        print("no changes against the load in force")
    for line in lines:
        print(line)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Load docs/markets/ as a new set")
    parser.add_argument("--write", action="store_true", help="write the load")
    parser.add_argument("--dir", type=Path, default=MARKETS_DIR)
    arguments = parser.parse_args()
    sys.exit(asyncio.run(_main(arguments.dir, arguments.write)))

"""How far a fuzzer's runs go (docs/design-architecture.md §10).

Delegates to `fuzz_check.reach` with this repo's `.hypothesis/reach/`
directory (git-ignored; the soak runner appends the tables to its log).
"""

from collections import Counter
from dataclasses import dataclass
from pathlib import Path

from fuzz_check import reach
from postgresql_kit.rows import fetch_all

from mor.db.connect import Connection


REACH_DIR = Path(__file__).resolve().parents[2] / ".hypothesis" / "reach"


@dataclass(frozen=True)
class _SentFact:
    message_type: str


async def facts_sent(conn: Connection) -> set[str]:
    """The fact types in the run's outbox: most milestones are one of them."""
    facts = await fetch_all(
        conn,
        "SELECT DISTINCT message_type::text AS message_type FROM outbox"
        " ORDER BY message_type",
        {},
        _SentFact,
    )
    return {fact.message_type for fact in facts}


def record(tally: Counter[str], reached: set[str]) -> None:
    """Call once per run, from the machine's teardown."""
    reach.record(tally, reached)


def finish(name: str, milestones: tuple[str, ...], tally: Counter[str]) -> None:
    """Write the reach table and assert every milestone meets the floor."""
    reach.finish(name, milestones, tally, reach_dir=REACH_DIR)

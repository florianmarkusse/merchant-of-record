"""How far a fuzzer's runs go (docs/plan-architecture.md §10).

Delegates to `fuzz_check.reach` with this repo's `.hypothesis/reach/`
directory (git-ignored; the soak runner appends the tables to its log).
"""

from collections import Counter
from pathlib import Path

from fuzz_check import reach


REACH_DIR = Path(__file__).resolve().parents[2] / ".hypothesis" / "reach"


def record(tally: Counter[str], reached: set[str]) -> None:
    """Call once per run, from the machine's teardown."""
    reach.record(tally, reached)


def finish(name: str, milestones: tuple[str, ...], tally: Counter[str]) -> None:
    """Write the reach table and assert every milestone meets the floor."""
    reach.finish(name, milestones, tally, reach_dir=REACH_DIR)

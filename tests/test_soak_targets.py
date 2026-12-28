"""The nightly soak (deploy/soak.toml) runs every property test and fuzzer:
a test file that uses Hypothesis but is in no soak target only ever gets
the small budget of `uv run pytest`. Six files were missed this way between
17-Nov-2026 and 19-Nov-2026."""

from pathlib import Path

from fuzz_check.soak import assert_soak_targets
from fuzz_check.soak_runner import load_config


REPO = Path(__file__).resolve().parent.parent


def test_soak_targets() -> None:
    assert_soak_targets(
        REPO,
    )


def test_the_runner_takes_our_config() -> None:
    """It refuses the whole file for one bad budget, so no target runs: the nights of
    27-Dec-2026 and 28-Dec-2026 were lost to a `most_examples` below `examples`."""
    assert load_config(REPO / "deploy" / "soak.toml").targets

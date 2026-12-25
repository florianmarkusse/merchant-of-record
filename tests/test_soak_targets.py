"""The nightly soak (deploy/soak.toml) runs every property test and fuzzer:
a test file that uses Hypothesis but is in no soak target only ever gets
the small budget of `uv run pytest`. Six files were missed this way between
17-Nov-2026 and 19-Nov-2026."""

from pathlib import Path

from fuzz_check.soak import assert_soak_targets


REPO = Path(__file__).resolve().parent.parent


def test_soak_targets() -> None:
    assert_soak_targets(
        REPO,
    )

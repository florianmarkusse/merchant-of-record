"""The commit a load of the market files names as its source."""

import asyncio
import subprocess
from pathlib import Path

from mor.markets.load import git_version


def _run(checkout: Path, command: list[str]) -> str:
    return subprocess.run(
        command, cwd=checkout, capture_output=True, text=True, check=True
    ).stdout.strip()


def test_the_version_is_the_commit_and_says_when_files_are_not_in_it(
    tmp_path: Path,
) -> None:
    markets = tmp_path / "markets"
    markets.mkdir()
    (markets / "countries.csv").write_text("iso2\n")
    _run(tmp_path, ["git", "init", "--quiet"])
    # An identity of its own: the machine's git settings stay out.
    _run(tmp_path, ["git", "config", "user.name", "Test"])
    _run(tmp_path, ["git", "config", "user.email", "test@example.com"])
    _run(tmp_path, ["git", "config", "commit.gpgSign", "false"])
    _run(tmp_path, ["git", "config", "core.hooksPath", "/dev/null"])
    _run(tmp_path, ["git", "add", "markets/countries.csv"])
    _run(tmp_path, ["git", "commit", "--quiet", "--message", "The market files"])
    commit = _run(tmp_path, ["git", "rev-parse", "--short", "HEAD"])

    assert asyncio.run(git_version(markets)) == commit
    (tmp_path / "elsewhere.txt").write_text("not a market file")
    assert asyncio.run(git_version(markets)) == commit
    (markets / "countries.csv").write_text("iso2\nSG\n")
    assert asyncio.run(git_version(markets)) == f"{commit}+uncommitted"


def test_files_outside_a_checkout_have_no_known_version(tmp_path: Path) -> None:
    assert asyncio.run(git_version(tmp_path)) == "unknown"

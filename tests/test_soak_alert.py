"""What the nightly soak's alert says went wrong (`deploy/soak.sh what-failed`),
read from a target's log."""

import subprocess
from pathlib import Path


REPO = Path(__file__).resolve().parent.parent


def _what_failed(tmp_path: Path, log: str) -> list[str]:
    path = tmp_path / "target.log"
    path.write_text(log)
    done = subprocess.run(
        [REPO / "deploy" / "soak.sh", "what-failed", path],
        capture_output=True,
        text=True,
        check=True,
    )
    return done.stdout.splitlines()


def test_every_failure_of_a_machine_is_named_with_its_blob(tmp_path: Path) -> None:
    """Several failures are a group, which pytest prints without its `E`:
    the alert's line was blank."""
    log = """
  + Exception Group Traceback (most recent call last):
  |     state_machine_test()
  | ExceptionGroup: Hypothesis found 2 distinct failures. (2 sub-exceptions)
  +-+---------------- 1 ----------------
    | Traceback (most recent call last):
    |     assert count <= 1
    | AssertionError: assert 2 <= 1
    | Draw 1: UUID('01a22e5e-f639-7172-85fc-3482cb16446b')
    | Explanation:
    | You can reproduce this test case by temporarily adding \
@reproduce_failure('6.170.17', b'AAA=') as a decorator on your test function
    +---------------- 2 ----------------
    | AssertionError
    | You can reproduce this test case by temporarily adding \
@reproduce_failure('6.170.17', b'BBB=') as a decorator on your test function
"""
    assert _what_failed(tmp_path, log) == [
        "ExceptionGroup: Hypothesis found 2 distinct failures. (2 sub-exceptions)",
        "AssertionError: assert 2 <= 1",
        "@reproduce_failure('6.170.17', b'AAA=')",
        "AssertionError",
        "@reproduce_failure('6.170.17', b'BBB=')",
    ]


def test_a_single_failure_without_a_blob_says_so(tmp_path: Path) -> None:
    log = """
>       assert parts == expected
E       AssertionError: assert [1] == [2]
E
E         At index 0 diff: 1 != 2
"""
    assert _what_failed(tmp_path, log) == [
        "AssertionError: assert [1] == [2]",
        "no @reproduce_failure line in the log",
    ]


def test_an_error_of_no_known_form_gives_its_first_line(tmp_path: Path) -> None:
    assert _what_failed(tmp_path, "E       \nE       assert 1 == 2\n") == [
        "assert 1 == 2",
        "no @reproduce_failure line in the log",
    ]


def test_a_blob_too_long_for_a_message_is_left_to_the_log(tmp_path: Path) -> None:
    log = (
        "E       ValueError: bad\n"
        f"E       adding @reproduce_failure('6.170.17', b'{'A' * 4000}') as\n"
    )
    assert _what_failed(tmp_path, log) == [
        "ValueError: bad",
        "more than fits here: see the log",
    ]

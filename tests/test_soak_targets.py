"""The nightly soak (deploy/soak.toml) runs every property test and fuzzer:
a test file that uses Hypothesis but is in no soak target only ever gets
the small budget of `uv run pytest`. Six files were missed this way between
17-Nov-2026 and 19-Nov-2026."""

from pathlib import Path

from fuzz_check.soak import assert_soak_targets, state_machine_files


REPO = Path(__file__).resolve().parent.parent
# Goes with the echo flow (docs/plan-conventions.md, 6c): its ids are not drawn.
NOT_REPLAYED = frozenset({"tests/flow/test_echo_flow_fuzz.py"})


def test_soak_targets() -> None:
    assert_soak_targets(
        REPO,
        check_replay=True,
        not_replayed=NOT_REPLAYED,
    )


def test_every_state_machine_traces_its_state() -> None:
    """After each step and after the drain (`fuzz_check.replay`)."""
    machines = set(state_machine_files(REPO))
    tracing: set[str] = set()
    for relative in machines:
        text = (REPO / relative).read_text(encoding="utf-8")
        if (
            "replay.run_machine(" in text
            and "self.run(replay_postgresql.trace_state_async(self.worker))" in text
            and "await replay_postgresql.trace_state_async(self.worker)" in text
        ):
            tracing.add(relative)
    assert len(machines) > 5
    assert machines - NOT_REPLAYED == tracing

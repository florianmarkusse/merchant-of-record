"""The nightly soak (deploy/soak.sh) runs every property test and fuzzer:
a test file that uses Hypothesis but is in no soak target only ever gets
the small budget of `uv run pytest`. Six files were missed this way between
17-Nov-2026 and 19-Nov-2026."""

from pathlib import Path


REPO = Path(__file__).resolve().parent.parent
IMPORTS = ("from hypothesis", "import hypothesis")  # at the start of a line


def _soak_paths(block: str) -> list[str]:
    """The paths named in one of soak.sh's target lists, one word each."""
    paths: list[str] = []
    inside = False
    for line in (REPO / "deploy" / "soak.sh").read_text().splitlines():
        stripped = line.strip()
        if stripped == f"{block}=(":
            inside = True
            continue
        if inside and stripped == ")":
            break
        if inside and stripped.startswith('"'):
            fields = stripped.strip('"').split("|")
            assert len(fields) == 4, f"a target needs four fields: {stripped}"
            for word in fields[3].split():
                paths.append(word)
    return paths


def _covered(path: str, soak_paths: list[str]) -> bool:
    for soak_path in soak_paths:
        if path == soak_path or path.startswith(soak_path.rstrip("/") + "/"):
            return True
    return False


def test_every_test_file_using_hypothesis_is_in_a_soak_target() -> None:
    soak_paths = _soak_paths("TARGETS")
    assert soak_paths, "no TARGETS found in deploy/soak.sh"
    for soak_path in soak_paths:
        assert (REPO / soak_path).exists(), f"soak target {soak_path} does not exist"
    missing: list[str] = []
    for file in sorted((REPO / "tests").rglob("test_*.py")):
        uses = False
        for line in file.read_text().splitlines():
            if line.startswith(IMPORTS):
                uses = True
        relative = file.relative_to(REPO).as_posix()
        if uses and not _covered(relative, soak_paths):
            missing.append(relative)
    assert missing == [], f"add these to a target in deploy/soak.sh: {missing}"


# Goes with the echo flow (docs/plan-conventions.md, 6c): its ids are not drawn.
NOT_REPLAYED = {"tests/flow/test_echo_flow_fuzz.py"}


def test_every_state_machine_is_replayed_and_traces_its_state() -> None:
    """After each step and after the drain (tests/replay.py)."""
    machines: set[str] = set()
    tracing: set[str] = set()
    for file in sorted((REPO / "tests").rglob("test_*.py")):
        if file == Path(__file__).resolve():
            continue
        text = file.read_text()
        relative = file.relative_to(REPO).as_posix()
        if "RuleBasedStateMachine):" in text:
            machines.add(relative)
        if (
            "replay.run_machine(" in text
            and "self.run(replay.trace_state(self.worker))" in text
            and "await replay.trace_state(self.worker)" in text
        ):
            tracing.add(relative)
    assert len(machines) > 5
    assert machines - NOT_REPLAYED == set(_soak_paths("REPLAY_TARGETS"))
    assert machines - NOT_REPLAYED == tracing

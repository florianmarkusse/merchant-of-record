"""The project's ast-grep rule examples (`sgconfig.yml`, `ast-grep/rule-tests/`):
each rule's examples hold, so a rule that stopped matching what it is for fails
here. Scanning the codebase against `sgconfig.yml` (with
`[tool.conventions.function-ignores]`) runs in `agent_hook.py scan`."""

import subprocess
from pathlib import Path


REPO = Path(__file__).resolve().parent.parent


def test_every_ast_grep_rule_catches_its_examples() -> None:
    tested = subprocess.run(
        ["ast-grep", "test", "--skip-snapshot-tests"],
        cwd=REPO,
        capture_output=True,
        text=True,
        check=False,
    )
    assert tested.returncode == 0, tested.stdout + tested.stderr

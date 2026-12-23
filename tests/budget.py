"""How many examples a fuzzer runs. `tests/conftest.py` reads which Hypothesis
profile a run has from the environment and hands it to the tests as
`hypothesis_profile`."""

from typing import Literal

from hypothesis import settings


type Profile = Literal["dev", "soak", "replay"]


def examples(profile: Profile, in_dev: int) -> int:
    """`in_dev` inside every `uv run pytest`, else the profile's own budget."""
    match profile:
        case "dev":
            return in_dev
        case "soak" | "replay":
            return settings().max_examples

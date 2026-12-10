"""No id or code flows into a slot declared as its base (the conventions'
`typed-checks` package says what a flow is): a slot that holds an id is
declared with the id's type, and a widening that is meant (a vendor payload,
HTML text) is spelled with the base's constructor, `str(country)`."""

import pathlib

from typed_checks.scan import findings


REPO = pathlib.Path(__file__).resolve().parent.parent

# The folder pytest's `cache.mkdir("typed-checks")` names, made here since
# the checks run pytest without its cache plugin.
CACHE = REPO / ".pytest_cache" / "d" / "typed-checks"


def test_no_id_flows_into_its_base() -> None:
    CACHE.mkdir(parents=True, exist_ok=True)
    assert findings(project=REPO, roots=("src",), cache=CACHE) == []

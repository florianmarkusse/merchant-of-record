"""No module under `src/` or `scripts/` keeps state or defines a class that
is no record, and no record in the tests takes four or more fields by
position (the conventions' `module_state/values.py` and `classes.py` say what
may stay at module level, and why)."""

import pathlib

from module_state.scan import ModuleRoot, findings, keyword_only_findings, unlisted


REPO = pathlib.Path(__file__).resolve().parent.parent

# Subclasses that the API of psycopg and of html.parser requires: on the list for good.
LIBRARY_CLASSES = frozenset(
    {
        "mor.db.enums.EnumDumper",
        "mor.db.enums.EnumLoader",
        "mor.db.numeric.WholeNumericLoader",
        "mor.catalog.descriptions._Reader",
    }
)


def test_no_module_keeps_state_but_the_library_classes() -> None:
    found = findings(
        project=REPO,
        roots=(
            ModuleRoot(path_entry="src", scanned="src"),
            ModuleRoot(path_entry="scripts", scanned="scripts"),
        ),
        not_importable=(),
        environment={"ENVIRONMENT": "dev"},
    )
    assert unlisted(found, LIBRARY_CLASSES) == []


def test_no_record_in_the_tests_takes_four_or_more_fields_by_position() -> None:
    assert keyword_only_findings(project=REPO, scanned=("tests",)) == []

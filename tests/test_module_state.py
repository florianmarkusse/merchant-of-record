"""No module under `src/` or `scripts/` keeps state or defines a class that
is no record, and no record in the tests takes four or more fields by
position (the conventions' `module_state/values.py` and `classes.py` say what
may stay at module level, and why)."""

import pathlib

from module_state.scan import ModuleRoot, findings, keyword_only_findings, unlisted


REPO = pathlib.Path(__file__).resolve().parent.parent

# A subclass psycopg's API requires: on the list for good.
LIBRARY_CLASSES = frozenset({"mor.db.numeric.WholeNumericLoader"})

# Written before the check, converted project by project; the list only
# shrinks.
KEPT = frozenset(
    {
        "markets.EXPONENT",
        "markets.FUEL_TEXT",
        "markets.PAYER_SHORT",
        "markets.PAYER_TEXT",
        "markets.PRIORITY_LABEL",
        "markets.SCHEMA",
        "markets.STATUS_FILL",
        "markets.STATUS_LABEL",
        "markets.STATUS_RANK",
        "markets.VAT_TEXT",
        "mor.carriers.dev_client.EVENT_KINDS",
        "mor.echo.fake_client.REPORT_HEADER",
        "mor.dev_vendors.carrier.OPERATION_FAULTS",
        "mor.dev_vendors.carrier.SCRIPTS",
        "mor.dev_vendors.carrier._NO_FETCHING",
        "mor.invoices.lines.CHARGE_WORDS",
        "mor.invoices.numbering.DEFAULT_SERIES",
        "mor.invoices.numbering.SERIES",
        "mor.invoices.numbering.SERIES_BY_COUNTRY",
        "mor.markets.changes.BASE_WORDS",
        "mor.psp.dev_client.CSV_HEADER",
        "mor.quote.build._CHARGE_KINDS",
        "mor.tax.explain.CHARGE_IN_TEXT",
        "mor.tax.explain.CHARGE_WORDS",
        "mor.web.buyer.NOT_FOUND",
        "mor.web.buyer_html.ENDED_WORDS",
        "mor.web.buyer_html.ERROR_WORDS",
        "mor.web.buyer_html.METHOD_WORDS",
        "mor.web.buyer_html.REFUSAL_WORDS",
        "mor.web.invoice_html.SECTION_HEADINGS",
        "mor.web.order_pages.PRIVATE",
        "mor.web.staff_data_html.COMPARISON_WORDS",
        "mor.web.staff_data_html.PRICE_STATE_WORDS",
        "mor.web.staff_quote_html.COLLECTOR_WORDS",
        "mor.web.staff_quote_html.NOT_OFFERED_WORDS",
        "mor.web.staff_quote_html.PART_WORDS",
        "mor.web.staff_quote_html.ROUNDING_WORDS",
    }
)


def test_no_module_keeps_state_beyond_the_kept_list() -> None:
    found = findings(
        project=REPO,
        roots=(
            ModuleRoot(path_entry="src", scanned="src"),
            ModuleRoot(path_entry="scripts", scanned="scripts"),
        ),
        # A PEP 723 script: its own dependencies (openpyxl) are not the
        # project's, so it is read from the source.
        not_importable=("scripts/markets.py",),
        environment={"ENVIRONMENT": "dev"},
    )
    assert unlisted(found, KEPT | LIBRARY_CLASSES) == []


def test_no_record_in_the_tests_takes_four_or_more_fields_by_position() -> None:
    assert keyword_only_findings(project=REPO, scanned=("tests",)) == []

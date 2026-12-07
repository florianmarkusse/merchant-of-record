"""A shape change is a new version (`messaging.md`): an existing fact
version keeps the shape its stored messages were written in
(`fact_schemas.py` says why and how to record a new one)."""

from schema_check.messages import assert_fact_schemas, fact_specs_from_union

from mor.messaging.facts import Fact
from tests.messaging.fact_schemas import SNAPSHOT


def test_fact_schemas_match_snapshot() -> None:
    assert_fact_schemas(fact_specs_from_union(Fact), SNAPSHOT)

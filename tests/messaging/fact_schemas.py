"""The stored shape of every fact version (`fact_schemas.json`), and the
command that records a new version's:

    uv run python -m tests.messaging.fact_schemas

A fact waits in the outbox as JSON until it is delivered, and is decoded
with the record the code has then, refusing unknown fields. A field added
to or removed from an existing version leaves its stored messages
undecodable, so a shape change is a new version (`messaging.md`). The
command adds the shape of a version that is new and drops one that is
gone, but never rewrites the shape of a version that exists:
`tests/messaging/test_fact_schemas.py` fails on that until it is a new
version instead."""

import sys
from pathlib import Path

from schema_check.messages import fact_specs_from_union, update_fact_schemas

from mor.messaging.facts import Fact


SNAPSHOT = Path(__file__).resolve().parent / "fact_schemas.json"


def main() -> int:
    return update_fact_schemas(fact_specs_from_union(Fact), SNAPSHOT)


if __name__ == "__main__":
    sys.exit(main())

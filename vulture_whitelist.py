"""Names vulture reports that are used in ways it cannot see. Add a name
only after checking it is really used, with the reason. Run
`python3 ~/Desktop/conventions/hooks/agent_hook.py vulture` (paths and
settings are in pyproject.toml; proven-read TypedDict keys and SQL-bound
dataclass fields are filtered automatically).

Attribute access on `_` is vulture's convention: it marks the name used.
vulture only parses this file, so `_` is a plain stand-in that type-checks.
"""

from typing import Any


_: Any = None

# StrEnum members that mirror a database enum: rows read through
# `mor.db.enums` arrive as these members, and every label must exist for
# `tests/db/test_enums.py`, even one no code names yet.
_.CONDITIONAL  # markets.records enums
_.CLOSED
_.UNDECIDED
_.ESTIMATE
_.UNVERIFIED
_.TO_FETCH
_.AWAITING_ANSWER
_.NOT_APPLICABLE
_.LEGAL
_.ORIGIN_STATEMENT
_.CERTIFICATE_OF_ORIGIN
_.EXPORTER_REGISTRATION
_.DIRECT_SHIPMENT
_.NOT_UNDER_IOSS
_.EXPRESS
_.DAY_DEFINITE
_.ECONOMY
_.POSTAL
_.RESTRICTED
_.PROHIBITED
_.AGREED
_.SUSPENDED  # merchants.records KybState
_.REDIRECT  # psp.port ActionKind: the PSP sends it, the buyer page shows a link
_.REVOKED  # merchants.records KeyState
_.SALE  # psp.port CaptureMode
_.AUTHORISE_CAPTURE

# Named by string: uvicorn's factory "mor.web.serve:create_app".
_.create_app

# Used only by tests: setup and readers for the test database, and money
# primitives the rules require and the tests pin down.
_.set_price_rule  # carriers.prices
_.subtract  # money.amount
_.divide  # money.rounding
_.retired  # db.enums: labels tests/db/test_schema.py holds the types to

# Called by tests only until the API and the staff pages make refunds
# (docs/plan-refunds-disputes.md, step 4): these lines go with that step.
_.request_refund  # refunds.requests
_.try_again

# psp.port RefundRefusal: the PSP sends them, and a refusal is kept by its text.
_.AMOUNT_TOO_LARGE
_.PARTIAL_NOT_SUPPORTED

# Fields of Candidate (mor.messaging.delivery) satisfying
# messaging_kit.postgresql_sql.DeliveryCandidate: populated by psycopg's
# class_row and read by messaging_kit.postgresql_sql.lock_name.
_.aggregate_type
_.aggregate_id

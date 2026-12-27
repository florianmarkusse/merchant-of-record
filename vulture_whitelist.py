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

# psp.port RefundRefusal: the PSP sends them, and a refusal is kept by its text.
_.AMOUNT_TOO_LARGE
_.PARTIAL_NOT_SUPPORTED
_.DISPUTED

# psp.port DisputeRefusal: the PSP sends them, and the client decodes a word straight
# into its member.
_.NOT_OPEN
_.ALREADY_SUBMITTED
_.PAST_DEADLINE

# Fields of Candidate (mor.messaging.delivery) satisfying
# messaging_kit.postgresql_sql.DeliveryCandidate: populated by psycopg's
# class_row and read by messaging_kit.postgresql_sql.lock_name.
_.aggregate_type
_.aggregate_id

# Called by the standard library's HTMLParser (mor.catalog.descriptions).
_.handle_starttag
_.handle_startendtag
_.handle_endtag
_.handle_data
_.attrs

# The storefront without its pages: the fuzzers and tests call these, and step 6b's
# pages will (`docs/plan-storefront.md`). Its names go from here with that step.
_.open_cart  # storefront.carts
_.cart_of
_.lock_cart
_.set_quantity
_.preview_token  # storefront.records
_.marketplace_listed
_.start_checkout  # storefront.selling
_.go_live  # storefront.settings
_.pause
_.list_on_marketplace

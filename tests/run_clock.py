"""Every time a fuzzed run stores comes from the clock it was given (the
conventions' fuzzing.md, One Clock). The run's clock starts in another
decade than the wall clock, so a moment read from the wall clock lies
outside the run and fails `check_moments`, in a column nothing reads yet
as in one a decision does.

The moments are read through a view the database builds from its own
catalog, so a new column is checked without naming it here. A column is
named here only when its moment rightly lies outside the run."""

from datetime import datetime
from types import MappingProxyType

from fuzz_check.run_clock import RUN_START, assert_moments_in_run
from postgresql_kit.connection import transaction
from postgresql_test_kit.moments import (
    Moments,
    make_moments_view_async,
    stored_moments_async,
)

from mor.db.connect import Connection, connect
from mor.messaging.facts import MessageType


__all__ = [
    "AHEAD",
    "AHEAD_FACTS",
    "CARRIER_DATES",
    "CARRIER_DATE_FACTS",
    "GIVEN",
    "RUN_START",
    "WHOLE_DAYS",
    "check_moments",
    "make_moments_view",
    "stored_moments",
]

# Where a carrier's date goes, which lies after the run only when the run had
# the carrier date events ahead (`dated_ahead`, docs/design-shipments.md §3).
CARRIER_DATES = frozenset(
    {
        "fake_vendor.carrier_track_event.occurred_at",
        "public.shipment_event.occurred_at",
        "public.shipment_event_reading.occurred_at",
    }
)
CARRIER_DATE_FACTS = frozenset({MessageType.CARRIER_EVENT_RECEIVED})

# Set from the run's clock to a moment after it: deadlines and promises.
AHEAD = frozenset(
    {
        "fake_vendor.carrier_bill.due_on",
        "fake_vendor.psp_fake_dispute.respond_by",
        "fake_vendor.psp_fake_event.respond_by",
        "fake_vendor.psp_fake_payment.qr_expires_at",
        "fake_vendor.psp_fake_settlement_batch.reconciled_at",
        "fake_vendor.shop_fake_access.ends_at",
        "public.carrier_invoice.due_on",
        "public.checkout_session.expires_at",
        "public.order_confirmation.expires_at",
        "public.reserve_hold.ends_at",
        "public.dispute.respond_by",
        "public.dispute_event.respond_by",
        "public.outbox_delivery.not_before",
        "public.payment_attempt.action_expires_at",
        "public.quote.valid_until",
        "public.return_request.answer_due_at",
        "public.return_request.closes_at",
        "public.shipment.return_window_ends_at",
        "public.shop_connection.access_ends_at",
        "public.sign_in_code.expires_at",
        "public.sign_in_session.expires_at",
    }
)

# A fact whose payload names such a moment too.
AHEAD_FACTS = frozenset({MessageType.DISPUTE_EVENT_RECEIVED})

# Moments that stand for a day: a bank's booking is effective at its start.
WHOLE_DAYS = frozenset({"public.journal_entry.effective_at"})

# Dates that a market file or a vendor names, whatever the clock says.
GIVEN = frozenset(
    {
        "fake_vendor.carrier_rate.valid_until",
        "public.fee_rule.effective_from",
        "public.hs_rate.effective_from",
        "public.landed_rate.effective_from",
        "public.market_fx_rate.as_of",
        "public.market_registration.effective_from",
        "public.rate_card.effective_from",
        "public.rate_card.effective_to",
        "public.return_window.effective_from",
        "public.shipping_price_lookup.carrier_valid_until",
        "public.shipping_surcharge.valid_until",
    }
)

JSONB_FACT_COLUMNS = MappingProxyType({"public.outbox.payload": "message_type"})


async def make_moments_view(database_url: str) -> None:
    """`test_support.moment`: the earliest and latest moment in every column
    that holds one, a date as its midnight UTC, and the facts' timestamps,
    per message type: the outbox's payload is the one JSON column. Once,
    after the migrations."""
    async with await connect(database_url) as conn, transaction(conn):
        await make_moments_view_async(
            conn,
            schemas=("public", "fake_vendor"),
            exclude_tables=("schema_migrations",),
            jsonb_fact_columns=JSONB_FACT_COLUMNS,
        )


async def stored_moments(conn: Connection) -> list[Moments]:
    return await stored_moments_async(conn)


async def check_moments(
    conn: Connection, first: datetime, last: datetime, *, dated_ahead: bool = False
) -> None:
    """Every moment stored lies within the run, from `first` to `last`. A
    date is some place's local one, so it may be a day off in UTC.
    `dated_ahead`: the carrier dated events ahead in this run."""
    assert_moments_in_run(
        await stored_moments_async(conn),
        first,
        last,
        ahead=AHEAD | CARRIER_DATES if dated_ahead else AHEAD,
        ahead_facts=(AHEAD_FACTS | CARRIER_DATE_FACTS if dated_ahead else AHEAD_FACTS),
        whole_days=WHOLE_DAYS,
        given=GIVEN,
    )

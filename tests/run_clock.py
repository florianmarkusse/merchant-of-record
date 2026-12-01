"""Every time a fuzzed run stores comes from the clock it was given (the
conventions' fuzzing.md, One Clock). The run's clock starts in another
decade than the wall clock, so a moment read from the wall clock lies
outside the run and fails `check_moments`, in a column nothing reads yet
as in one a decision does.

The moments are read through a view the database builds from its own
catalog, so a new column is checked without naming it here. A column is
named here only when its moment rightly lies outside the run."""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from psycopg.rows import class_row

from mor.db.connect import Connection, connect, transaction
from mor.messaging.facts import MessageType


# A Wednesday, as 18-Nov-2026 is.
RUN_START = datetime(2043, 11, 18, 9, 30, tzinfo=UTC)

# Set from the run's clock to a moment after it: deadlines and promises, and
# the carrier fake's events, two hours apart from the label on, whenever a
# test releases them, with the one fact that carries them (docs/plan-shipments.md
# §7 says what becomes of that).
AHEAD_FACTS = frozenset({MessageType.CARRIER_EVENT_RECEIVED})
AHEAD = frozenset(
    {
        "fake_vendor.carrier_track_event.occurred_at",
        "fake_vendor.psp_fake_payment.qr_expires_at",
        "fake_vendor.psp_fake_settlement_batch.reconciled_at",
        "public.checkout_session.expires_at",
        "public.outbox_delivery.not_before",
        "public.payment_attempt.action_expires_at",
        "public.quote.valid_until",
    }
)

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
        "public.shipping_price_lookup.carrier_valid_until",
        "public.shipping_surcharge.valid_until",
    }
)


@dataclass(frozen=True, kw_only=True)
class Moments:
    source: str  # schema.table.column
    fact: str | None  # the message type, for a moment inside a fact
    is_day: bool
    earliest: datetime | None
    latest: datetime | None


async def make_moments_view(database_url: str) -> None:
    """`test_support.moment`: the earliest and latest moment in every column
    that holds one, a date as its midnight UTC, and the facts' timestamps,
    per message type: the outbox's payload is the one JSON column. Once,
    after the migrations."""
    async with await connect(database_url) as conn, transaction(conn):
        await conn.execute("CREATE SCHEMA test_support")
        await conn.execute(
            """
            DO $$
            DECLARE
              branches text;
            BEGIN
              SELECT string_agg(
                  format(
                    CASE data_type
                      WHEN 'date' THEN
                        'SELECT %L AS source, NULL AS fact, true AS is_day,'
                        ' min(%I)::timestamp AT TIME ZONE ''UTC'' AS earliest,'
                        ' max(%2$I)::timestamp AT TIME ZONE ''UTC'' AS latest'
                        ' FROM %I.%I'
                      WHEN 'jsonb' THEN
                        'SELECT %L AS source, message_type::text AS fact,'
                        ' false AS is_day,'
                        ' min(found.part[1]::timestamptz) AS earliest,'
                        ' max(found.part[1]::timestamptz) AS latest'
                        ' FROM %3$I.%4$I, regexp_matches(%2$I::text,'
                        ' ''"(\\d{4}-\\d\\d-\\d\\dT[^"]+)"'', ''g'')'
                        ' AS found (part) GROUP BY message_type'
                      ELSE
                        'SELECT %L AS source, NULL AS fact, false AS is_day,'
                        ' min(%I) AS earliest, max(%2$I) AS latest FROM %I.%I'
                    END,
                    table_schema || '.' || table_name || '.' || column_name,
                    column_name, table_schema, table_name
                  ),
                  ' UNION ALL '
                  ORDER BY table_schema, table_name, column_name, data_type
                )
                INTO branches
              FROM information_schema.columns
              WHERE table_schema IN ('public', 'fake_vendor')
                AND EXISTS (
                  SELECT 1 FROM pg_tables t
                  WHERE t.schemaname = table_schema AND t.tablename = table_name
                )
                AND table_name <> 'schema_migration'
                AND data_type IN ('timestamp with time zone', 'date', 'jsonb');
              EXECUTE 'CREATE VIEW test_support.moment AS ' || branches;
            END $$
            """
        )


async def stored_moments(conn: Connection) -> list[Moments]:
    """Prepared, and the sort kept out of the view's plan by `MATERIALIZED`: a
    fuzzer asks after every action, and that takes 0.2 ms so, against 1.5 ms
    planned each time and 6 ms sorting the view itself (measured
    01-Dec-2026)."""
    cur = await conn.cursor(row_factory=class_row(Moments)).execute(
        "WITH found AS MATERIALIZED ("
        "  SELECT source, fact, is_day, earliest, latest"
        "  FROM test_support.moment WHERE earliest IS NOT NULL)"
        " SELECT source, fact, is_day, earliest, latest FROM found"
        " ORDER BY source, fact, is_day, earliest, latest",
        prepare=True,
    )
    return await cur.fetchall()


async def check_moments(conn: Connection, first: datetime, last: datetime) -> None:
    """Every moment stored lies within the run, from `first` to `last`. A
    date is some place's local one, so it may be a day off in UTC."""
    outside: list[str] = []
    for moments in await stored_moments(conn):
        if moments.earliest is None or moments.latest is None:
            continue
        if moments.source in GIVEN:
            continue
        earliest = first
        latest = last
        if moments.is_day or moments.source in WHOLE_DAYS:
            earliest -= timedelta(days=2)
            latest += timedelta(days=1)
        source = moments.source
        if moments.fact is not None:
            source = f"{source} ({moments.fact})"
        may_lie_ahead = moments.source in AHEAD or moments.fact in AHEAD_FACTS
        if moments.earliest < earliest:
            outside.append(f"{source} holds {moments.earliest}")
        if moments.latest > latest and not may_lie_ahead:
            outside.append(f"{source} holds {moments.latest}")
    assert outside == [], f"outside the run, {first} to {last}: {sorted(outside)}"

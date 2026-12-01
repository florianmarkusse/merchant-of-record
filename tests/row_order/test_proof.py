"""What the proof of row order accepts and refuses, on a schema of its own."""

import pytest

from tests.row_order.functions import (
    BUILT_AT_RUNTIME,
    function_refusals,
    script_refusals,
)
from tests.row_order.proof import refusals
from tests.row_order.schema import Key, Schema, Table


def _key(*columns: str) -> Key:
    return Key(columns=frozenset(columns), nullable=frozenset(), predicate=None)


SCHEMA = Schema(
    tables={
        # seq is unique in the code, not in the schema.
        "public.delivery": Table(
            frozenset({"message_id", "consumer", "seq", "state", "done_at"}),
            frozenset({"message_id", "consumer", "seq", "state"}),
            (_key("message_id", "consumer"),),
        ),
        "public.message": Table(
            frozenset({"id", "topic", "ref", "slot", "state", "handled"}),
            frozenset({"id", "topic", "state", "handled"}),
            (
                _key("id"),
                # NULLs in ref tie.
                Key(
                    columns=frozenset({"ref"}),
                    nullable=frozenset({"ref"}),
                    predicate=None,
                ),
                # NULLs in slot do not: NULLS NOT DISTINCT.
                _key("topic", "slot"),
                Key(
                    columns=frozenset({"topic"}),
                    nullable=frozenset(),
                    predicate="((state = ANY (ARRAY['open'::s, 'held'::s]))"
                    " AND (NOT handled))",
                ),
            ),
        ),
        "public.settled": Table(
            frozenset({"id", "attempt", "state", "gone_at"}),
            frozenset({"id", "state"}),
            (
                _key("id"),
                Key(
                    columns=frozenset({"attempt"}),
                    nullable=frozenset({"attempt"}),
                    predicate="((state = 'booked'::s) AND (gone_at IS NULL))",
                ),
            ),
        ),
    },
    aggregates=frozenset({"count", "sum", "min", "max", "array_agg", "string_agg"}),
    volatile=frozenset({"random", "nextval"}),
    set_returning=frozenset({"unnest", "generate_series"}),
    tying_collations=frozenset({"no_case"}),
)

PROVEN = [
    # At most one row.
    "SELECT topic FROM message WHERE id = $1",
    "SELECT topic FROM message m WHERE m.id = $1::uuid AND m.state = 'open'",
    "SELECT seq FROM delivery WHERE (message_id, consumer) = ($1, $2)",
    "SELECT count(*), max(seq) FROM delivery",
    "SELECT count(*) FROM delivery HAVING count(*) > 1",
    "SELECT $1::text, (SELECT topic FROM message WHERE id = $2)",
    "SELECT EXISTS (SELECT 1 FROM delivery WHERE seq = $1)",
    "SELECT d.seq FROM message m JOIN delivery d ON d.message_id = m.id"
    " WHERE m.id = $1 AND d.consumer = $2",
    "SELECT seq FROM delivery WHERE message_id = (SELECT max(d.message_id)"
    " FROM delivery d) AND consumer = $1",
    "SELECT topic FROM message WHERE id = (SELECT min(id) FROM message"
    " WHERE topic = $1)",
    # Sorted without ties.
    "SELECT seq FROM delivery ORDER BY message_id, consumer",
    "SELECT seq FROM delivery ORDER BY seq DESC, consumer, message_id LIMIT 5",
    "SELECT seq FROM delivery WHERE consumer = $1 ORDER BY message_id",
    "SELECT id AS place, topic FROM message ORDER BY place",
    "SELECT id, topic FROM message ORDER BY 1",
    'SELECT topic FROM message ORDER BY topic COLLATE "und-x-icu", id',
    "SELECT m.topic FROM message m JOIN delivery d ON d.message_id = m.id"
    " ORDER BY m.id, d.consumer",
    "SELECT d.seq, m.topic FROM delivery d LEFT JOIN message m"
    " ON m.id = d.message_id ORDER BY d.message_id, d.consumer",
    "SELECT d.seq FROM delivery d JOIN message m USING (state)"
    " WHERE m.id = $1 ORDER BY d.message_id, d.consumer",
    # Keys with a condition, stated.
    "SELECT id FROM message WHERE ref = $1",
    "SELECT topic FROM message WHERE ref IS NOT NULL ORDER BY ref",
    "SELECT id FROM message WHERE topic = $1 AND slot IS NOT DISTINCT FROM $2",
    "SELECT id FROM message WHERE topic = $1 AND slot IS NULL",
    "SELECT id FROM message WHERE topic = $1 AND state = 'open' AND NOT handled",
    "SELECT id FROM message WHERE topic = $1 AND state IN ('held', 'open')"
    " AND NOT handled",
    "SELECT id FROM settled WHERE attempt = $1 AND state = 'booked'"
    " AND gone_at IS NULL",
    "SELECT d.seq FROM delivery d LEFT JOIN settled s ON s.attempt = d.message_id"
    " AND s.state = 'booked' AND s.gone_at IS NULL"
    " ORDER BY d.message_id, d.consumer",
    # Ties that return the same.
    "SELECT 1 FROM delivery WHERE seq = $1",
    "SELECT topic FROM message ORDER BY topic",
    "SELECT true FROM delivery WHERE seq = $1 LIMIT 1",
    # Groups and DISTINCT.
    "SELECT consumer, count(*) FROM delivery GROUP BY consumer ORDER BY consumer",
    "SELECT m.id, m.topic, count(*) FROM message m GROUP BY m.id, m.topic"
    " ORDER BY m.id",
    "SELECT seq / 2, count(*) FROM delivery GROUP BY seq / 2 ORDER BY seq / 2",
    "SELECT seq / 2 AS half FROM delivery GROUP BY half ORDER BY half",
    "SELECT DISTINCT consumer, state FROM delivery ORDER BY state, consumer",
    "SELECT DISTINCT state::text FROM delivery ORDER BY state",
    "SELECT DISTINCT ON (seq) seq, state FROM delivery"
    " ORDER BY seq, message_id, consumer",
    "SELECT array_agg(seq ORDER BY message_id, consumer) FROM delivery",
    "SELECT array_agg(seq ORDER BY seq) FROM delivery",
    "SELECT state, string_agg(consumer, ',' ORDER BY message_id, consumer)"
    " FROM delivery GROUP BY state ORDER BY state",
    "SELECT ARRAY(SELECT seq FROM delivery ORDER BY seq)",
    # Derived tables.
    "SELECT t.seq FROM (SELECT message_id, consumer, seq FROM delivery) t"
    " ORDER BY t.message_id, t.consumer",
    "SELECT t.n FROM (SELECT consumer AS c, count(*) AS n FROM delivery"
    " GROUP BY consumer) t ORDER BY t.c",
    "SELECT t.state, t.seq FROM (SELECT DISTINCT state, seq FROM delivery) t"
    " ORDER BY t.seq, t.state",
    "SELECT a FROM (SELECT seq AS a FROM delivery UNION SELECT seq FROM delivery) t"
    " ORDER BY a",
    "WITH n AS (SELECT count(*) AS n FROM delivery) SELECT n.n FROM n",
    "WITH gone AS (DELETE FROM delivery WHERE seq < $1"
    " RETURNING message_id, consumer AS who, seq)"
    " SELECT gone.seq FROM gone ORDER BY gone.message_id, gone.who",
    "SELECT state FROM message UNION SELECT state FROM delivery ORDER BY state",
    "SELECT s FROM unnest($1::text[]) AS t (s) ORDER BY s",
    # Writes.
    "INSERT INTO message (id) VALUES ($1) RETURNING id",
    "INSERT INTO message (id) SELECT id FROM settled WHERE id = $1 RETURNING id",
    "UPDATE message SET state = $1 WHERE id = $2 RETURNING topic",
    "UPDATE message SET state = $1 WHERE topic = $2",
    "UPDATE message m SET state = s.state FROM settled s WHERE s.id = m.ref",
    "DELETE FROM delivery WHERE message_id = $1 AND consumer = $2 RETURNING seq",
    "TRUNCATE message",
]

REFUSED = [
    # No order, or one that ties.
    "SELECT seq FROM delivery",
    "SELECT seq FROM delivery WHERE message_id = $1",
    "SELECT message_id FROM delivery ORDER BY seq",
    "SELECT consumer FROM delivery WHERE message_id = $1 ORDER BY seq LIMIT 1",
    "SELECT state FROM delivery ORDER BY message_id",
    "SELECT seq FROM delivery WHERE consumer <> $1 ORDER BY message_id",
    "SELECT seq FROM delivery WHERE consumer = ANY ($1) ORDER BY message_id",
    "SELECT seq FROM delivery WHERE consumer = $1 OR seq = 1 ORDER BY message_id",
    "SELECT seq FROM delivery WHERE consumer = state ORDER BY message_id",
    "SELECT seq FROM delivery WHERE consumer::text = $1 ORDER BY message_id",
    "SELECT id FROM message ORDER BY random()",
    "SELECT topic FROM message WHERE id = random()::text::uuid",
    "SELECT topic FROM message ORDER BY lower(id::text)",
    # A name in ORDER BY is an output's before a column's.
    "SELECT lower(topic) AS id, state FROM message ORDER BY id",
    "SELECT state, left(id::text, 1) AS id FROM message ORDER BY id",
    "SELECT topic, lower(ref) AS id, state FROM message ORDER BY 2",
    # A collation under which different texts tie.
    "SELECT state FROM message ORDER BY id COLLATE no_case",
    'SELECT topic FROM message ORDER BY topic COLLATE "no_case"',
    # A join that leaves a key open.
    "SELECT d.seq FROM message m JOIN delivery d ON d.message_id = m.id ORDER BY m.id",
    "SELECT m.topic, d.seq FROM message m LEFT JOIN delivery d"
    " ON d.message_id = m.id ORDER BY m.id",
    "SELECT d.seq FROM message m, delivery d ORDER BY m.id",
    "SELECT m.topic FROM message m LEFT JOIN delivery d ON d.message_id = m.id"
    " ORDER BY d.message_id, d.consumer",
    "SELECT d.seq, m.topic FROM delivery d LEFT JOIN message m ON m.id = $1"
    " AND m.state = d.state ORDER BY m.id",
    "SELECT m.id, d.seq FROM message m FULL JOIN delivery d ON d.message_id = m.id"
    " ORDER BY m.id, d.consumer",
    # A left join's condition does not hold where it has no match.
    "SELECT d.message_id, d.seq FROM delivery d LEFT JOIN message m"
    " ON d.consumer = $1 ORDER BY m.id, d.message_id",
    # Keys with a condition, not stated.
    "SELECT topic FROM message ORDER BY ref",
    "SELECT id FROM message WHERE topic = $1 AND slot IS DISTINCT FROM $2",
    "SELECT id FROM message WHERE ref IS NULL",
    "SELECT id FROM message WHERE topic = $1",
    "SELECT id FROM message WHERE topic = $1 AND state = 'open'",
    "SELECT id FROM message WHERE topic = $1 AND state = 'done' AND NOT handled",
    "SELECT id FROM message WHERE topic = $1 AND state IN ('open', 'done')"
    " AND NOT handled",
    "SELECT id FROM message WHERE topic = $1 AND state = $2 AND NOT handled",
    "SELECT id FROM settled WHERE attempt = $1 AND state = 'booked'",
    "SELECT id FROM settled WHERE state = 'booked' AND gone_at IS NULL"
    " ORDER BY attempt",
    "SELECT s.id FROM delivery d LEFT JOIN settled s ON s.attempt = d.message_id"
    " ORDER BY d.message_id, d.consumer",
    # A lock takes one of the rows that tie.
    "SELECT true FROM delivery WHERE seq = $1 LIMIT 1 FOR UPDATE",
    # Groups and DISTINCT.
    "SELECT consumer, count(*) FROM delivery GROUP BY consumer",
    "SELECT count(*) FROM delivery GROUP BY consumer, state ORDER BY consumer",
    "SELECT consumer, count(*) FROM delivery GROUP BY consumer ORDER BY count(*)",
    "SELECT state, consumer, count(*) FROM delivery"
    " GROUP BY ROLLUP (state, consumer) ORDER BY state",
    "SELECT DISTINCT consumer FROM delivery",
    "SELECT DISTINCT consumer, state FROM delivery ORDER BY state",
    "SELECT DISTINCT ON (seq) seq, state FROM delivery ORDER BY seq",
    # Inside a query.
    "SELECT array_agg(seq) FROM delivery",
    "SELECT array_agg(seq ORDER BY state) FROM delivery",
    "SELECT state, string_agg(consumer, ',') FROM delivery"
    " GROUP BY state ORDER BY state",
    "SELECT ARRAY(SELECT seq FROM delivery)",
    "SELECT topic FROM message WHERE id = $1"
    " AND id IN (SELECT message_id FROM delivery LIMIT 3)",
    "SELECT (SELECT seq FROM delivery ORDER BY state LIMIT 1)",
    "SELECT count(*) FROM (SELECT DISTINCT ON (seq) seq, state FROM delivery) t",
    "WITH t AS (SELECT seq FROM delivery LIMIT 5) SELECT count(*) FROM t",
    "SELECT count(*) FROM delivery d JOIN LATERAL (SELECT id FROM message"
    " ORDER BY topic LIMIT 1) m ON true",
    "SELECT row_number() OVER (ORDER BY seq) FROM delivery"
    " ORDER BY message_id, consumer",
    "SELECT id, (SELECT array_agg(seq) FROM delivery) FROM message ORDER BY id",
    "SELECT max((SELECT d.seq FROM delivery d LIMIT 1)) FROM message",
    # Several rows for one.
    "SELECT unnest($1::int[])",
    "SELECT topic, generate_series(1, 2) FROM message WHERE id = $1",
    "SELECT s FROM unnest($1::text[], $2::int[]) AS t (s, n) ORDER BY n",
    "VALUES (1), (2)",
    # Derived tables.
    "SELECT t.seq FROM (SELECT message_id, consumer, seq FROM delivery) t"
    " ORDER BY t.message_id",
    "SELECT t.n FROM (SELECT consumer AS c, count(*) AS n FROM delivery"
    " GROUP BY consumer, state) t ORDER BY t.c",
    "SELECT t.state FROM (SELECT DISTINCT state, seq FROM delivery) t ORDER BY t.seq",
    "SELECT b FROM (SELECT seq AS a, state AS b FROM delivery"
    " UNION ALL SELECT seq, state FROM delivery) t ORDER BY a",
    "SELECT t.x FROM (SELECT DISTINCT ON (1) state AS s, seq AS x FROM delivery"
    " ORDER BY state, message_id, consumer) t",
    "SELECT state, seq FROM delivery UNION SELECT state, 1 FROM message ORDER BY state",
    "SELECT seq FROM delivery UNION ALL SELECT seq FROM delivery",
    "WITH m AS (SELECT id, topic FROM message LIMIT 1) SELECT m.topic FROM m",
    "WITH RECURSIVE t (n) AS (SELECT 1 UNION ALL SELECT n + 1 FROM t WHERE n < 5)"
    " SELECT n, 1 FROM t",
    # A write's rows: what its WHERE says is of the rows before.
    "DELETE FROM delivery WHERE message_id = $1 RETURNING seq",
    "UPDATE message SET state = $1 RETURNING id",
    "INSERT INTO message (id) SELECT message_id FROM delivery RETURNING id",
    "INSERT INTO message (id) VALUES ($1), ($2) RETURNING id",
    "WITH moved AS (UPDATE delivery SET consumer = $1 WHERE consumer = $2"
    " RETURNING message_id, consumer, seq)"
    " SELECT seq FROM moved ORDER BY message_id",
    "UPDATE message m SET state = d.state FROM delivery d WHERE d.message_id = m.id",
    "INSERT INTO message (id) SELECT id FROM settled ORDER BY state LIMIT 1",
    "MERGE INTO message m USING settled s ON s.id = m.id"
    " WHEN MATCHED THEN UPDATE SET state = s.state",
    # What the check does not know.
    "SELECT name FROM some_view ORDER BY id",
    "EXPLAIN SELECT seq FROM delivery",
]


@pytest.mark.parametrize("sql", PROVEN)
def test_a_query_with_one_row_order_is_proven(sql: str) -> None:
    assert refusals(sql, SCHEMA) == []


@pytest.mark.parametrize("sql", REFUSED)
def test_a_query_whose_rows_may_come_in_another_order_is_refused(sql: str) -> None:
    assert refusals(sql, SCHEMA) != []


def _function(body: str) -> str:
    """A trigger's, or one that returns rows."""
    rows = "RETURN QUERY" in body
    return (
        f"CREATE FUNCTION f() RETURNS {'SETOF uuid' if rows else 'trigger'}"
        " LANGUAGE plpgsql AS $$"
        " DECLARE wanted uuid; found_id uuid; r record; BEGIN"
        f" {body} {'RETURN;' if rows else 'RETURN NULL;'} END $$"
    )


def test_the_queries_of_a_function_are_proven() -> None:
    for body in (
        "SELECT id INTO found_id FROM message WHERE id = wanted;",
        "SELECT id INTO found_id FROM message WHERE id = NEW.id;",
        "found_id := (SELECT id FROM message WHERE id = wanted);",
        "IF EXISTS (SELECT 1 FROM delivery WHERE seq = 1) THEN RETURN NEW; END IF;",
        "FOR r IN SELECT id FROM message ORDER BY id LOOP"
        " PERFORM pg_notify('x', ''); END LOOP;",
    ):
        assert function_refusals(_function(body), SCHEMA) == [], body


def test_a_query_of_a_function_without_one_row_order_is_refused() -> None:
    for body in (
        "SELECT id INTO found_id FROM message;",
        "found_id := (SELECT id FROM message LIMIT 1);",
        "IF (SELECT array_agg(seq) FROM delivery) IS NULL THEN RETURN NEW; END IF;",
        "FOR r IN SELECT id FROM message LOOP"
        " UPDATE message SET state = 'x' WHERE id = r.id; END LOOP;",
        "RETURN QUERY SELECT id FROM message;",
    ):
        assert function_refusals(_function(body), SCHEMA) != [], body


def test_sql_a_function_builds_at_runtime_is_refused() -> None:
    for body in (
        "EXECUTE 'DELETE FROM ' || TG_TABLE_NAME;",
        "FOR r IN EXECUTE 'SELECT 1' LOOP NULL; END LOOP;",
        "RETURN QUERY EXECUTE 'SELECT 1';",
    ):
        assert BUILT_AT_RUNTIME in function_refusals(_function(body), SCHEMA), body


def test_every_statement_of_a_script_is_read() -> None:
    proven = "SELECT count(*) FROM delivery"
    refused = "SELECT seq FROM delivery"
    block = "DO $$ BEGIN PERFORM id FROM message LIMIT 1; END $$"
    assert script_refusals(f"{proven}; {proven}", SCHEMA) == []
    for script in (
        f"{proven}; {refused}",
        f"{refused}; {proven}",
        f"{proven}; {block}",
    ):
        assert script_refusals(script, SCHEMA) != [], script


def test_a_function_in_another_language_is_refused() -> None:
    create = (
        "CREATE FUNCTION f() RETURNS int LANGUAGE sql AS 'SELECT seq FROM delivery'"
    )
    assert function_refusals(create, SCHEMA) != []

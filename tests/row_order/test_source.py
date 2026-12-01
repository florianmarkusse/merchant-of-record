"""What the row-order check reads of a Python file, and what it cannot."""

from pathlib import Path

from tests.row_order.source import (
    Statement,
    Unread,
    as_postgres_reads,
    read_statements,
    sql_functions,
)


def _read(source: str) -> list[str]:
    """Each statement's SQL; "?" for one that cannot be read."""
    found: list[str] = []
    for statement in read_statements(source, {"one_value": 1}):
        match statement:
            case Statement(sql=sql):
                found.append(sql)
            case Unread():
                found.append("?")
    return found


def test_literals_are_read_as_they_are_executed() -> None:
    assert _read('conn.execute("SELECT" " 1")') == ["SELECT 1"]
    assert _read('cur.executemany("INSERT", rows)') == ["INSERT"]
    assert _read('cursor(x).execute("SELECT 1")') == ["SELECT 1"]
    assert _read('one_value(conn, "SELECT 1", None, int)') == ["SELECT 1"]
    joined = '_SELECT = "SELECT 1"\ndef f():\n    conn.execute(_SELECT + " LIMIT 1")'
    assert _read(joined) == ["SELECT 1 LIMIT 1"]


def test_a_name_is_every_literal_it_is_given() -> None:
    source = (
        "def f():\n"
        "    if a:\n"
        '        query: LiteralString = "SELECT 1"\n'
        "    else:\n"
        '        query = "SELECT 2"\n'
        "    conn.execute(query)\n"
    )
    assert _read(source) == ["SELECT 1", "SELECT 2"]


def test_sql_made_in_another_way_cannot_be_read() -> None:
    for source in (
        'conn.execute(f"SELECT {x}")',
        'conn.execute("SELECT " + name())',
        'conn.execute("SELECT {}".format(x))',
        "conn.execute(query)",
        "def f(query: str):\n    conn.execute(query)",
        'def f():\n    for query in ["SELECT 1"]:\n        conn.execute(query)',
        'def f():\n    query = "SELECT 1"\n    query += x\n    conn.execute(query)',
        "from other import QUERY\nconn.execute(QUERY)",
        'conn.execute(query="SELECT 1")',
        "conn.execute(*args)",
    ):
        assert _read(source) == ["?"], source


def test_a_function_given_its_sql_is_read_where_it_is_called(tmp_path: Path) -> None:
    source = (
        "async def rows(conn: Connection, query: LiteralString) -> None:\n"
        "    await conn.execute(query)\n"
        'rows(conn, "SELECT 1")\n'
        "rows(conn, made())\n"
    )
    file = tmp_path / "file.py"
    file.write_text(source)
    functions = sql_functions([file])
    assert functions == {"rows": 1}
    assert read_statements(source, functions) == [
        Statement(3, "SELECT 1"),
        Unread(4, "made()"),
    ]


def test_placeholders_become_postgres_parameters() -> None:
    sql = "SELECT %s, %(a)s, %s, %(b)s, %(a)s, 5 %% 2"
    assert as_postgres_reads(sql) == "SELECT $1, $2, $3, $4, $2, 5 % 2"

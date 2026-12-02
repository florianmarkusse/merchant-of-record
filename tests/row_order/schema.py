"""What the migrated schema says that a proof of row order needs: each
table's columns, unique keys and columns a sequence fills, and which functions
aggregate, vary or return several rows."""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal

from psycopg.rows import class_row

from mor.db.connect import Connection


@dataclass(frozen=True, kw_only=True)
class Key:
    """A unique key. Two rows tie on it when a `nullable` column is NULL
    (empty for `NULLS NOT DISTINCT`), and rows outside a partial key's
    `predicate` tie freely."""

    columns: frozenset[str]
    nullable: frozenset[str]
    predicate: str | None


@dataclass(frozen=True, kw_only=True)
class Table:
    columns: frozenset[str]
    required: frozenset[str]  # NOT NULL
    keys: tuple[Key, ...]
    # Filled from a sequence where an insert leaves them out: an identity, or
    # a default that calls nextval.
    drawn: frozenset[str]


@dataclass(frozen=True, kw_only=True)
class Schema:
    tables: Mapping[str, Table]  # "schema.table"
    aggregates: frozenset[str]
    volatile: frozenset[str]
    set_returning: frozenset[str]
    tying_collations: frozenset[str]  # nondeterministic: unequal texts tie


@dataclass(frozen=True, kw_only=True)
class _Column:
    table_name: str
    column_name: str
    required: bool
    ties: bool
    drawn: bool


@dataclass(frozen=True, kw_only=True)
class _Key:
    table_name: str
    columns: list[str]
    nulls_not_distinct: bool
    predicate: str | None


@dataclass(frozen=True)
class _Function:
    name: str
    trait: Literal["aggregate", "volatile", "set_returning"]


@dataclass(frozen=True)
class _Collation:
    name: str


async def load_schema(conn: Connection) -> Schema:
    cur = await conn.cursor(row_factory=class_row(_Column)).execute(
        """
        SELECT n.nspname || '.' || c.relname AS table_name,
               a.attname::text AS column_name, a.attnotnull AS required,
               coalesce(NOT l.collisdeterministic, false) AS ties,
               a.attidentity <> ''
                 OR coalesce(pg_get_expr(d.adbin, d.adrelid) LIKE '%nextval(%', false)
                 AS drawn
        FROM pg_class c
        JOIN pg_namespace n ON n.oid = c.relnamespace
        JOIN pg_attribute a ON a.attrelid = c.oid
        LEFT JOIN pg_collation l ON l.oid = a.attcollation
        LEFT JOIN pg_attrdef d ON d.adrelid = c.oid AND d.adnum = a.attnum
        WHERE c.relkind IN ('r', 'p') AND a.attnum > 0 AND NOT a.attisdropped
        ORDER BY n.nspname, c.relname, a.attnum
        """
    )
    columns = await cur.fetchall()
    # Left out: a key on expressions, a deferrable one (it may be broken inside
    # a transaction), WITHOUT OVERLAPS, and one that inherited tables escape.
    keys = await conn.cursor(row_factory=class_row(_Key)).execute(
        """
        SELECT n.nspname || '.' || c.relname AS table_name,
               ARRAY(
                 SELECT a.attname::text FROM pg_attribute a
                 WHERE a.attrelid = c.oid
                   AND a.attnum = ANY ((i.indkey::int2[])[0:i.indnkeyatts - 1])
                 ORDER BY a.attnum
               ) AS columns,
               i.indnullsnotdistinct AS nulls_not_distinct,
               pg_get_expr(i.indpred, i.indrelid) AS predicate
        FROM pg_index i
        JOIN pg_class c ON c.oid = i.indrelid
        JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE c.relkind IN ('r', 'p') AND i.indisunique AND i.indisvalid
          AND i.indimmediate AND NOT i.indisexclusion AND i.indexprs IS NULL
          AND NOT EXISTS (
            SELECT 1 FROM pg_inherits h WHERE c.relkind = 'r' AND h.inhparent = c.oid
          )
        ORDER BY i.indexrelid
        """
    )
    table_keys = await keys.fetchall()
    traits = await conn.cursor(row_factory=class_row(_Function)).execute(
        """
        SELECT proname::text AS name, 'volatile' AS trait
        FROM pg_proc WHERE provolatile = 'v'
        UNION
        SELECT proname::text, 'set_returning' FROM pg_proc WHERE proretset
        UNION
        SELECT proname::text, 'aggregate' FROM pg_proc
        GROUP BY proname HAVING bool_and(prokind = 'a')
        ORDER BY name, trait
        """
    )
    functions = await traits.fetchall()
    cur = await conn.cursor(row_factory=class_row(_Collation)).execute(
        """
        SELECT DISTINCT collname::text AS name FROM pg_collation
        WHERE NOT collisdeterministic ORDER BY name
        """
    )
    collations = await cur.fetchall()
    return _schema(columns, table_keys, functions, collations)


def _schema(
    columns: list[_Column],
    keys: list[_Key],
    functions: list[_Function],
    collations: list[_Collation],
) -> Schema:
    names: dict[str, set[str]] = {}
    required: dict[str, set[str]] = {}
    drawn: dict[str, set[str]] = {}
    unique: dict[str, list[Key]] = {}
    for column in columns:
        names.setdefault(column.table_name, set())
        required.setdefault(column.table_name, set())
        drawn.setdefault(column.table_name, set())
        unique.setdefault(column.table_name, [])
        # None exists, and a proof would have to keep it out of keys and sorts.
        assert not column.ties, f"{column.table_name}.{column.column_name}"
        names[column.table_name].add(column.column_name)
        if column.required:
            required[column.table_name].add(column.column_name)
        if column.drawn:
            drawn[column.table_name].add(column.column_name)
    for key in keys:
        key_columns = frozenset(key.columns)
        nullable: frozenset[str] = frozenset()
        if not key.nulls_not_distinct:
            nullable = key_columns - required[key.table_name]
        unique[key.table_name].append(
            Key(columns=key_columns, nullable=nullable, predicate=key.predicate)
        )
    tables: dict[str, Table] = {}
    for name in names:
        tables[name] = Table(
            columns=frozenset(names[name]),
            required=frozenset(required[name]),
            keys=tuple(unique[name]),
            drawn=frozenset(drawn[name]),
        )
    by_trait: dict[str, set[str]] = {
        "aggregate": set(),
        "volatile": set(),
        "set_returning": set(),
    }
    for function in functions:
        by_trait[function.trait].add(function.name)
    tying: list[str] = []
    for collation in collations:
        tying.append(collation.name)
    return Schema(
        tables=tables,
        aggregates=frozenset(by_trait["aggregate"]),
        volatile=frozenset(by_trait["volatile"]),
        set_returning=frozenset(by_trait["set_returning"]),
        tying_collations=frozenset(tying),
    )

"""The SQL inside PL/pgSQL: a function's, or a `DO` block's; and what a
trigger that fires for each row does, which happens in the order of the
rows."""

from collections.abc import Iterator, Mapping
from typing import Any, cast

from pglast import ast, parse_plpgsql, parse_sql

from tests.row_order.proof import refusals
from tests.row_order.schema import Schema


# What the parser calls SQL built at runtime.
BUILT = frozenset(
    {"PLpgSQL_stmt_dynexecute", "PLpgSQL_stmt_dynfors", "PLpgSQL_stmt_open"}
)
BUILT_AT_RUNTIME = "runs SQL built at runtime"


def function_refusals(
    create: str, schema: Schema, *, search_path: tuple[str, ...] = ("public",)
) -> list[str]:
    """Of a `CREATE FUNCTION`, or a `DO`."""
    found: list[str] = []
    for function in parse_plpgsql(create):
        if "action" not in function["PLpgSQL_function"]:
            found.append("cannot read a function that is not PL/pgSQL")
        for query, mode in _expressions(function, found):
            found += refusals(
                _as_statement(query, mode),
                schema,
                search_path=search_path,
                variables=True,
            )
    return found


def script_refusals(
    sql: str, schema: Schema, *, search_path: tuple[str, ...] = ("public",)
) -> list[str]:
    """Why the statements' results may depend on row order, those inside a
    function or a `DO` block included; empty when proven."""
    found: list[str] = []
    for raw in parse_sql(sql):
        text = _statement_text(sql, raw)
        if isinstance(raw.stmt, ast.DoStmt | ast.CreateFunctionStmt):
            found += function_refusals(text, schema, search_path=search_path)
        else:
            found += refusals(text, schema, search_path=search_path)
    return found


def row_trigger_refusals(
    create: str, routines: Mapping[str, str], schema: Schema
) -> list[str]:
    """Why a trigger that fires for each row, with this function, may have an
    effect that depends on the order of the rows: it writes, locks, or calls
    a volatile function (`nextval`, `pg_notify`), itself or through a function
    of ours it calls (`routines`, the `CREATE FUNCTION` of each by name).
    Raising is no effect: the statement ends."""
    found: list[str] = []
    _trigger_effects(create, routines, schema, set(), found)
    return found


def _trigger_effects(
    create: str,
    routines: Mapping[str, str],
    schema: Schema,
    seen: set[str],
    found: list[str],
) -> None:
    for function in parse_plpgsql(create):
        if "action" not in function["PLpgSQL_function"]:
            found.append("cannot read a function that is not PL/pgSQL")
        for query, mode in _expressions(function, found):
            for raw in parse_sql(_as_statement(query, mode)):
                if not isinstance(raw.stmt, ast.SelectStmt):
                    found.append(f"runs a {type(raw.stmt).__name__}")
                for node in _walk(raw.stmt):
                    _node_effects(node, routines, schema, seen, found)


def _node_effects(
    node: object,
    routines: Mapping[str, str],
    schema: Schema,
    seen: set[str],
    found: list[str],
) -> None:
    match node:
        case ast.InsertStmt() | ast.UpdateStmt() | ast.DeleteStmt() | ast.MergeStmt():
            found.append(f"runs a {type(node).__name__}")
        case ast.SelectStmt() if node.lockingClause:
            found.append("locks rows")
        case ast.FuncCall():
            name = _strings(node.funcname)[-1]
            if name in routines:
                if name not in seen:
                    seen.add(name)
                    _trigger_effects(routines[name], routines, schema, seen, found)
            elif name in schema.volatile:
                found.append(f"calls {name}, which is volatile")
        case _:
            pass


def _expressions(value: object, found: list[str]) -> list[tuple[str, int]]:
    """The SQL of a PL/pgSQL tree: each expression's query and parse mode."""
    queries: list[tuple[str, int]] = []
    if isinstance(value, list):
        for item in cast(list[object], value):
            queries += _expressions(item, found)
        return queries
    if not isinstance(value, dict):
        return queries
    for name, inner in cast(dict[str, Any], value).items():
        if name in BUILT or name == "dynquery":
            found.append(BUILT_AT_RUNTIME)
        if name == "PLpgSQL_expr":
            queries.append((inner["query"], inner["parseMode"]))
        else:
            queries += _expressions(inner, found)
    return queries


def _walk(value: object) -> Iterator[ast.Node]:
    """Every node under it, it included."""
    if isinstance(value, tuple):
        for item in cast(tuple[object, ...], value):
            yield from _walk(item)
    elif isinstance(value, ast.Node):
        yield value
        for slot in value:
            yield from _walk(getattr(value, slot))


def _strings(value: object) -> list[str]:
    names: list[str] = []
    for node in cast(tuple[object, ...], value or ()):
        if isinstance(node, ast.String) and node.sval is not None:
            names.append(node.sval)
    return names


def _statement_text(sql: str, raw: ast.RawStmt) -> str:
    start = raw.stmt_location or 0
    if not raw.stmt_len:
        return sql[start:]
    return sql[start : start + raw.stmt_len]


def _as_statement(query: str, mode: int) -> str:
    """By the parser's `parseMode`."""
    match mode:
        case 0:
            return query
        case 2:  # an expression
            return f"SELECT {query}"
        case 3 | 4 | 5:  # an assignment to a name of one, two or three parts
            _, _, expression = query.partition("=")
            return f"SELECT {expression}"
        case _:
            raise AssertionError(f"parse mode {mode} of {query}")

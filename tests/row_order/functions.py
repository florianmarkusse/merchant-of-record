"""The SQL inside PL/pgSQL: a function's, or a `DO` block's."""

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
        _read(function, schema, search_path, found)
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


def _statement_text(sql: str, raw: ast.RawStmt) -> str:
    start = raw.stmt_location or 0
    if not raw.stmt_len:
        return sql[start:]
    return sql[start : start + raw.stmt_len]


def _read(
    value: object, schema: Schema, search_path: tuple[str, ...], found: list[str]
) -> None:
    if isinstance(value, list):
        for item in cast(list[object], value):
            _read(item, schema, search_path, found)
        return
    if not isinstance(value, dict):
        return
    for name, inner in cast(dict[str, Any], value).items():
        if name in BUILT or name == "dynquery":
            found.append(BUILT_AT_RUNTIME)
        if name == "PLpgSQL_expr":
            query = _as_statement(inner["query"], inner["parseMode"])
            found += refusals(query, schema, search_path=search_path, variables=True)
        else:
            _read(inner, schema, search_path, found)


def _as_statement(query: str, mode: int) -> str:
    """By the parser's `parseMode`."""
    match mode:
        case 0:
            return query
        case 2:  # an expression
            return f"SELECT {query}"
        case 3:  # an assignment to a variable
            _, _, expression = query.partition("=")
            return f"SELECT {expression}"
        case _:
            raise AssertionError(f"parse mode {mode} of {query}")

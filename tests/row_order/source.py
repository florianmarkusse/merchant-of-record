"""The SQL that Python files run, as it is executed."""

import ast
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path


EXECUTES = frozenset({"execute", "executemany", "stream", "copy"})

# psycopg's placeholders, which PostgreSQL gets as $1, $2, …
PLACEHOLDER = re.compile(r"%\((\w+)\)[sbt]|%[sbt]|%%")


@dataclass(frozen=True)
class Statement:
    line: int
    sql: str


@dataclass(frozen=True)
class Unread:
    """A call whose SQL the reader cannot tell."""

    line: int
    code: str


type Function = ast.FunctionDef | ast.AsyncFunctionDef


def python_files(folder: Path) -> list[Path]:
    return sorted(folder.rglob("*.py"))


def sql_functions(files: Sequence[Path]) -> dict[str, int]:
    """The functions that run the SQL they are given, and which argument it
    is: a parameter typed `LiteralString`. Their callers are read instead."""
    found: dict[str, int] = {}
    for file in files:
        for node in ast.walk(ast.parse(file.read_text())):
            if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                continue
            for place, argument in enumerate(node.args.args):
                if not _is_literal_string(argument.annotation):
                    continue
                assert found.get(node.name, place) == place, node.name
                found[node.name] = place
            for argument in node.args.kwonlyargs:
                assert not _is_literal_string(argument.annotation), node.name
    return found


def _is_literal_string(annotation: ast.expr | None) -> bool:
    return isinstance(annotation, ast.Name) and annotation.id == "LiteralString"


def read_statements(
    source: str, functions: Mapping[str, int]
) -> list[Statement | Unread]:
    module = ast.parse(source)
    found: list[Statement | Unread] = []
    _read(module, [module], functions, found)
    return found


def _read(
    node: ast.AST,
    around: list[ast.Module | Function],
    functions: Mapping[str, int],
    found: list[Statement | Unread],
) -> None:
    if isinstance(node, ast.Call):
        _read_call(node, around, functions, found)
    if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
        around = [*around, node]
    for child in ast.iter_child_nodes(node):
        _read(child, around, functions, found)


def _read_call(
    call: ast.Call,
    around: list[ast.Module | Function],
    functions: Mapping[str, int],
    found: list[Statement | Unread],
) -> None:
    name = ""
    if isinstance(call.func, ast.Attribute):
        name = call.func.attr
    elif isinstance(call.func, ast.Name):
        name = call.func.id
    if name in functions:
        place = functions[name]
    elif name in EXECUTES and isinstance(call.func, ast.Attribute):
        if isinstance(call.func.value, ast.Name) and call.func.value.id == "copy":
            return  # the standard library's
        place = 0
    else:
        return
    if len(call.args) <= place:
        found.append(Unread(call.lineno, ast.unparse(call)))
        return
    expression = call.args[place]
    if _is_given(expression, around):
        return
    texts = _texts(expression, around)
    if texts is None:
        found.append(Unread(call.lineno, ast.unparse(expression)))
        return
    for text in texts:
        found.append(Statement(call.lineno, text))


def _is_given(expression: ast.expr, around: list[ast.Module | Function]) -> bool:
    """A `LiteralString` parameter: whoever calls the function is read."""
    function = around[-1]
    if not isinstance(expression, ast.Name) or isinstance(function, ast.Module):
        return False
    for argument in function.args.args:
        if argument.arg == expression.id:
            return _is_literal_string(argument.annotation)
    return False


def _texts(
    expression: ast.expr, around: list[ast.Module | Function]
) -> list[str] | None:
    """Every text it may be: a literal, literals joined by `+`, or a name
    only ever given such. None when it may be anything else."""
    match expression:
        case ast.Constant(value=str() as text):
            return [text]
        case ast.BinOp(op=ast.Add()):
            left = _texts(expression.left, around)
            right = _texts(expression.right, around)
            if left is None or right is None:
                return None
            joined: list[str] = []
            for start in left:
                for end in right:
                    joined.append(start + end)
            return joined
        case ast.Name():
            return _given_texts(expression.id, around)
        case _:
            return None


def _given_texts(name: str, around: list[ast.Module | Function]) -> list[str] | None:
    """What the innermost function that gives the name a value gives it."""
    for place in range(len(around) - 1, -1, -1):
        texts: list[str] = []
        given = False
        for value in _values_given(around[place], name):
            given = True
            read = None
            if value is not None:
                read = _texts(value, around[: place + 1])
            if read is None:
                return None
            texts += read
        if given:
            return texts
    return None


def _values_given(scope: ast.Module | Function, name: str) -> list[ast.expr | None]:
    """The values a scope gives a name; None for one given in another way (a
    parameter, a loop, an import)."""
    values: list[ast.expr | None] = []
    if not isinstance(scope, ast.Module):
        arguments = scope.args
        for argument in [
            *arguments.posonlyargs,
            *arguments.args,
            *arguments.kwonlyargs,
        ]:
            if argument.arg == name:
                values.append(None)
    for node in _own_nodes(scope):
        match node:
            case ast.Assign(targets=[ast.Name(id=target)]):
                if target == name:
                    values.append(node.value)
            case ast.AnnAssign(target=ast.Name(id=target)):
                if target == name and node.value is not None:
                    values.append(node.value)
            case ast.Name(id=target, ctx=ast.Store()):
                if target == name:
                    values.append(None)
            case ast.alias():
                if (node.asname or node.name) == name:
                    values.append(None)
            case ast.ExceptHandler(name=target) | ast.MatchAs(name=target):
                if target == name:
                    values.append(None)
            case _:
                pass
    return values


def _own_nodes(scope: ast.AST) -> list[ast.AST]:
    """A scope's nodes but those of the functions in it, and but the targets
    of plain assignments."""
    found: list[ast.AST] = []
    for child in ast.iter_child_nodes(scope):
        if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda):
            continue
        found.append(child)
        match child:
            case ast.Assign(targets=[ast.Name()]):
                found += _own_nodes(child.value)
            case ast.AnnAssign(target=ast.Name()):
                if child.value is not None:
                    found += _own_nodes(child.value)
            case _:
                found += _own_nodes(child)
    return found


def as_postgres_reads(sql: str) -> str:
    """With `$1`, `$2` for psycopg's placeholders; one name, one number."""
    numbers: dict[str, int] = {}

    def numbered(match: re.Match[str]) -> str:
        if match.group() == "%%":
            return "%"
        name = match.group(1) or f" {len(numbers)}"
        number = numbers.setdefault(name, len(numbers) + 1)
        return f"${number}"

    return PLACEHOLDER.sub(numbered, sql)

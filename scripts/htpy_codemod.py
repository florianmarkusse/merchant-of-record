"""Rewrites `htpy` elements to `html_builder` ones, in place:
`htpy.td(class_="x")[a, b]` becomes `td({"class": "x"}, a, b)`.

    python3 scripts/htpy_codemod.py src/mor/web/order_html.py …

Transitional (docs/plan-conventions.md, steps 6d and 6e): it goes with the
last import of `htpy`.

Before a run, rename each local it names: one spelled like an element would
hide the function. After it, by hand: a page's `str(page)` becomes
`document(page)`, and its return type `Html`. Then `agent_hook.py ruff --fix`
sorts the imports and `ruff format` lays the file out. Pyright finds each
function that returns more than `Html`: `Html | None`, a list, or `Child` for
a mix with text. `tests/test_typed_checks.py` finds each code or id given as
an attribute: htpy took any value, the dict's slot is a `str`, so it is
spelled `str(code)`.
"""

import ast
import sys
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType


# Named apart from the builtin and the keyword in `html_builder`.
RENAMED = MappingProxyType({"input": "input_", "del": "del_", "del_": "del_"})
TYPES = ("Node", "Element", "VoidElement")


@dataclass(frozen=True, kw_only=True)
class Edit:
    start: int  # byte offsets into the file
    end: int
    text: str


def line_starts(source: bytes) -> list[int]:
    starts = [0]
    for line in source.splitlines(keepends=True):
        starts.append(starts[-1] + len(line))
    return starts


def element_name(node: ast.AST) -> str | None:
    """`td` of `htpy.td`, or None for anything else."""
    if not isinstance(node, ast.Attribute) or not isinstance(node.value, ast.Name):
        return None
    if node.value.id != "htpy" or node.attr in TYPES:
        return None
    return RENAMED.get(node.attr, node.attr)


def attribute_name(keyword: str) -> str:
    """`http-equiv` of `http_equiv`, `class` of `class_`, as htpy reads them."""
    return keyword.removesuffix("_").replace("_", "-")


def start_of(node: ast.expr | ast.keyword, starts: list[int]) -> int:
    return starts[node.lineno - 1] + node.col_offset


def end_of(node: ast.expr, starts: list[int]) -> int:
    assert node.end_lineno is not None and node.end_col_offset is not None
    return starts[node.end_lineno - 1] + node.end_col_offset


def call_edits(
    call: ast.Call, source: bytes, starts: list[int], closing: str
) -> list[Edit]:
    """The attributes as one dict. `closing` replaces the call's `)`."""
    if call.args:
        raise ValueError(f"line {call.lineno}: positional attributes")
    opening = source.index(b"(", end_of(call.func, starts))
    edits = [Edit(start=opening, end=opening + 1, text="({")]
    for keyword in call.keywords:
        if keyword.arg is None:
            raise ValueError(f"line {call.lineno}: unpacked attributes")
        start = start_of(keyword, starts)
        equals = source.index(b"=", start)
        name = attribute_name(keyword.arg)
        edits.append(Edit(start=start, end=equals + 1, text=f'"{name}": '))
    end = end_of(call, starts)
    edits.append(Edit(start=end - 1, end=end, text=closing))
    return edits


def file_edits(tree: ast.Module, source: bytes, starts: list[int]) -> list[Edit]:
    edits: list[Edit] = []
    returns: set[ast.AST] = set()
    handled: set[ast.AST] = set()
    # ast.walk goes from the outside in, so an element's children and
    # attributes are seen before the element's own name.
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.returns is not None:
            returns.add(node.returns)
        if isinstance(node, ast.Subscript):
            target = node.value
            called = isinstance(target, ast.Call)
            name = element_name(target.func if isinstance(target, ast.Call) else target)
            if name is None:
                continue
            opening = source.index(b"[", end_of(target, starts))
            end = end_of(node, starts)
            opened = ", " if called else "({}, "
            edits.append(Edit(start=opening, end=opening + 1, text=opened))
            edits.append(Edit(start=end - 1, end=end, text=")"))
            if isinstance(target, ast.Call):
                edits.extend(call_edits(target, source, starts, "}"))
                handled.add(target.func)
            handled.add(target)
        if isinstance(node, ast.Call) and node not in handled:
            if element_name(node.func) is not None:
                edits.extend(call_edits(node, source, starts, "})"))
                handled.add(node.func)
        if not isinstance(node, ast.Attribute):
            continue
        name = element_name(node)
        start, end = start_of(node, starts), end_of(node, starts)
        if name is not None:
            bare = "" if node in handled else "({})"
            edits.append(Edit(start=start, end=end, text=f"{name}{bare}"))
        elif source[start:end] == b"htpy.Node" and node not in returns:
            edits.append(Edit(start=start, end=end, text="Child"))
        elif source[start:end].startswith(b"htpy."):
            edits.append(Edit(start=start, end=end, text="Html"))
    return edits


def import_line(edits: list[Edit]) -> str:
    names: set[str] = set()
    for edit in edits:
        name = edit.text.removesuffix("({})")
        if name.isidentifier():
            names.add(name)
    return f"from html_builder import {', '.join(sorted(names))}"


def converted(source: bytes) -> bytes:
    tree = ast.parse(source)
    starts = line_starts(source)
    edits = file_edits(tree, source, starts)
    text = source
    for edit in sorted(edits, key=lambda edit: edit.start, reverse=True):
        text = text[: edit.start] + edit.text.encode() + text[edit.end :]
    return text.replace(b"import htpy\n", import_line(edits).encode() + b"\n", 1)


def main() -> None:
    for name in sys.argv[1:]:
        path = Path(name)
        path.write_bytes(converted(path.read_bytes()))


if __name__ == "__main__":
    main()

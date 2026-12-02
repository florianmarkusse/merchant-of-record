"""Proves that a statement's result does not depend on the order in which
PostgreSQL happens to read rows (the conventions' fuzzing.md, Checks).

A query passes when it returns at most one row, or when its `ORDER BY` leaves
no ties between rows that differ in what they return. Inside a query the same
holds where the order of rows decides a value: a `LIMIT`, `DISTINCT ON`,
`ARRAY(…)`, and an aggregate such as `array_agg`.

The proof is over functional dependencies: facts of the form "rows that agree
on these attributes agree on those". Each relation of a `FROM` has an identity
(which of its rows this is); a unique key determines it, and it determines
every column. An equality in a `WHERE` or an inner join adds a dependency. A
query is proven when the sorted columns determine the identities of all its
relations, or everything it returns.

What the prover does not know (a window function, a full join, a function in
`FROM`) gives no dependencies, so it is refused, never assumed.

A statement that touches several rows does so in the order it reads them, which
decides lock order and what a sequence gives each. So a lock that may take
several rows sorts them without ties, wherever it is; an `UPDATE`, `DELETE` or
`INSERT … SELECT` of several draws nothing from a sequence; and an `UPDATE` or
`DELETE` of several locks them first, in the same statement (`_locked_first`).
A lock taken by an earlier statement of the transaction is not seen: the check
reads one statement at a time. (Triggers: `functions.py`.)"""

from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field, replace
from itertools import count
from typing import cast

from pglast import ast, enums, parse_sql
from pglast.stream import RawStream

from tests.row_order.schema import Key, Schema, Table


# (relation number, column); the column "" is the relation's identity.
type Attribute = tuple[int, str]
IDENTITY = ""

# Their result is the same whatever the order of their input.
ORDER_FREE_AGGREGATES = frozenset(
    {
        "count",
        "sum",
        "min",
        "max",
        "avg",
        "bool_and",
        "bool_or",
        "every",
        "bit_and",
        "bit_or",
    }
)
# They take a value from a sequence.
SEQUENCE_FUNCTIONS = frozenset({"nextval", "setval"})
# True only where both operands are set.
COMPARISONS = frozenset({"=", "<>", "<", ">", "<=", ">="})
# They return no rows and read none.
PLAIN_STATEMENTS = (
    ast.AlterDatabaseSetStmt,
    ast.CreateSchemaStmt,
    ast.CreateStmt,
    ast.CreateTrigStmt,
    ast.CreatedbStmt,
    ast.DropStmt,
    ast.DropdbStmt,
    ast.ListenStmt,
    ast.NotifyStmt,
    ast.TruncateStmt,
    ast.VacuumStmt,
    ast.VariableSetStmt,
)


@dataclass(frozen=True)
class Dependency:
    """Rows that agree on `left` agree on `right`."""

    left: frozenset[Attribute]
    right: frozenset[Attribute]


@dataclass(frozen=True)
class OneOf:
    """The attribute has one of these values in every row."""

    attribute: Attribute
    values: frozenset[str]


@dataclass(frozen=True)
class IsNull:
    attribute: Attribute


@dataclass(frozen=True)
class IsSet:
    attribute: Attribute


type Condition = OneOf | IsNull | IsSet


@dataclass(frozen=True)
class KeyUnder:
    """A dependency that holds where the query states `conditions`."""

    dependency: Dependency
    conditions: tuple[Condition, ...]


@dataclass(kw_only=True)
class Facts:
    """What holds for every row of a joined or derived relation."""

    identities: set[Attribute] = field(default_factory=set[Attribute])
    dependencies: list[Dependency] = field(default_factory=list[Dependency])
    keys: list[KeyUnder] = field(default_factory=list[KeyUnder])
    conditions: list[Condition] = field(default_factory=list[Condition])

    def add(self, other: Facts) -> None:
        self.identities |= other.identities
        self.dependencies += other.dependencies
        self.keys += other.keys
        self.conditions += other.conditions


@dataclass(frozen=True)
class Relation:
    """`columns` is None when they are not known."""

    number: int
    columns: Mapping[str, Attribute] | None


@dataclass(frozen=True, kw_only=True)
class CommonTable:
    """A `WITH` query; `query` is None where it names itself."""

    query: ast.Node | None
    names: tuple[str, ...]
    scope: Scope


@dataclass(frozen=True, kw_only=True)
class Scope:
    """What names mean inside one query. A column of `parent` is the same for
    all its rows."""

    parent: Scope | None
    tables: Mapping[str, CommonTable]
    relations: dict[str, Relation] = field(default_factory=dict[str, Relation])
    # JOIN … USING: the one column an unqualified name means.
    merged: dict[str, Attribute] = field(default_factory=dict[str, Attribute])


@dataclass(frozen=True)
class Output:
    name: str | None
    expression: ast.Node


@dataclass(frozen=True, kw_only=True)
class Query:
    """A `SELECT` with its names resolved. `grouped` is None without `GROUP
    BY`."""

    select: ast.SelectStmt
    scope: Scope
    facts: Facts
    outputs: tuple[Output, ...]
    grouped: tuple[ast.Node, ...] | None
    aggregated: bool


@dataclass(frozen=True, kw_only=True)
class Run:
    schema: Schema
    search_path: tuple[str, ...]
    # PL/pgSQL: a name no relation has is a variable.
    variables: bool
    numbers: Iterator[int] = field(default_factory=count)
    refusals: list[str] = field(default_factory=list[str])


def refusals(
    sql: str,
    schema: Schema,
    *,
    search_path: tuple[str, ...] = ("public",),
    variables: bool = False,
) -> list[str]:
    """Why the statements' results may depend on row order; empty when
    proven."""
    run = Run(schema=schema, search_path=search_path, variables=variables)
    scope = Scope(parent=None, tables={})
    for raw in parse_sql(sql):
        _check_statement(run, raw.stmt, scope)
    unique: list[str] = []
    for refusal in run.refusals:
        if refusal not in unique:
            unique.append(refusal)
    return unique


def _check_statement(run: Run, statement: ast.Node | None, scope: Scope) -> None:
    match statement:
        case ast.SelectStmt():
            _check_select(run, statement, scope, ordered=True)
        case ast.InsertStmt() | ast.UpdateStmt() | ast.DeleteStmt():
            single = _check_write(run, statement, scope)
            if statement.returningClause is not None and not single:
                run.refusals.append(
                    "RETURNING may give several rows: sort them through a CTE"
                )
        case _:
            if not isinstance(statement, PLAIN_STATEMENTS):
                run.refusals.append(f"cannot read a {type(statement).__name__}")


# The tree


def _children(node: object) -> Iterator[ast.Node]:
    if isinstance(node, ast.Node):
        for slot in node:
            yield from _nodes(getattr(node, slot))


def _nodes(value: object) -> Iterator[ast.Node]:
    if isinstance(value, ast.Node):
        yield value
    elif isinstance(value, tuple):
        for item in cast(tuple[object, ...], value):
            yield from _nodes(item)


def _walk(value: object) -> Iterator[ast.Node]:
    for node in _nodes(value):
        yield node
        for child in _children(node):
            yield from _walk(child)


def _walk_here(value: object) -> Iterator[ast.Node]:
    """Every node of an expression but those inside a subquery."""
    for node in _nodes(value):
        yield node
        if isinstance(node, ast.SubLink):
            yield from _walk_here(node.testexpr)
            continue
        for child in _children(node):
            yield from _walk_here(child)


def _node_list(value: object) -> list[ast.Node]:
    return list(_nodes(value))


def _strings(value: object) -> list[str]:
    """The names of a dotted name, or of a column list."""
    names: list[str] = []
    for node in _nodes(value):
        if isinstance(node, ast.String) and node.sval is not None:
            names.append(node.sval)
    return names


def _text(node: ast.Node) -> str:
    return RawStream()(node)


def _function_name(call: ast.FuncCall) -> str:
    return _strings(call.funcname)[-1]


def _output_name(expression: ast.Node | None) -> str | None:
    """The name PostgreSQL gives an unnamed output (`FigureColname`); an
    `ORDER BY` name means it before any column."""
    match expression:
        case ast.ColumnRef():
            names = _strings(expression.fields)
            return names[-1] if names else None
        case ast.A_Indirection():
            names = _strings(expression.indirection)
            return names[-1] if names else _output_name(expression.arg)
        case ast.FuncCall():
            return _function_name(expression)
        case ast.TypeCast():
            inner = _output_name(expression.arg)
            if inner is not None:
                return inner
            kind = expression.typeName
            return None if kind is None else _strings(kind.names)[-1]
        case ast.CollateClause():
            return _output_name(expression.arg)
        case ast.CaseExpr():
            return _output_name(expression.defresult) or "case"
        case ast.CoalesceExpr():
            return "coalesce"
        case ast.MinMaxExpr():
            greatest = expression.op == enums.MinMaxOp.IS_GREATEST
            return "greatest" if greatest else "least"
        case ast.A_ArrayExpr():
            return "array"
        case ast.RowExpr():
            return "row"
        case ast.SubLink():
            return _sublink_name(expression)
        case _:
            return None


def _sublink_name(sublink: ast.SubLink) -> str | None:
    if sublink.subLinkType == enums.SubLinkType.EXISTS_SUBLINK:
        return "exists"
    if sublink.subLinkType == enums.SubLinkType.ARRAY_SUBLINK:
        return "array"
    if not isinstance(sublink.subselect, ast.SelectStmt):
        return None
    targets = _outputs(sublink.subselect)
    return targets[0].name if targets else None


def _outputs(select: ast.SelectStmt) -> tuple[Output, ...]:
    return _targets(select.targetList)


def _targets(targets: object) -> tuple[Output, ...]:
    found: list[Output] = []
    for target in _nodes(targets):
        if not isinstance(target, ast.ResTarget) or target.val is None:
            continue
        found.append(Output(target.name or _output_name(target.val), target.val))
    return tuple(found)


# Names


def _own_column(scope: Scope, names: list[str]) -> Attribute | None:
    """The attribute of this query's own relations the name means."""
    if len(names) == 1:
        name = names[0]
        if name in scope.merged:
            return scope.merged[name]
        found: list[Attribute] = []
        unknown: list[Attribute] = []
        for relation in scope.relations.values():
            if relation.columns is None:
                unknown.append((relation.number, name))
            elif name in relation.columns:
                found.append(relation.columns[name])
        # PostgreSQL refuses a name two relations have, so one that a known
        # relation has is no unknown one's.
        if len(found) == 1:
            return found[0]
        if not found and not unknown and name in scope.relations:
            return (scope.relations[name].number, IDENTITY)  # the whole row
        if not found and len(unknown) == 1:
            return unknown[0]
        return None
    alias, column = names[-2], names[-1]
    if alias not in scope.relations:
        return None
    relation = scope.relations[alias]
    if relation.columns is None:
        return (relation.number, column)
    return relation.columns.get(column)


def _may_be_own(scope: Scope, names: list[str]) -> bool:
    """Whether a name that resolved to none of this query's attributes could
    still be one of its columns."""
    if len(names) > 1:
        return names[-2] in scope.relations
    for relation in scope.relations.values():
        if relation.columns is None or names[0] in relation.columns:
            return True
    return False


def _in_parents(scope: Scope, names: list[str]) -> bool:
    above = scope.parent
    while above is not None:
        if _own_column(above, names) is not None or _may_be_own(above, names):
            return True
        above = above.parent
    return False


def _reference(
    run: Run, scope: Scope, reference: ast.ColumnRef
) -> frozenset[Attribute] | None:
    """The attributes that determine a column reference: itself, or nothing
    for a column of an outer query or a variable. None when not known."""
    fields = _node_list(reference.fields)
    if any(isinstance(part, ast.A_Star) for part in fields):
        return None
    names = _strings(reference.fields)
    attribute = _own_column(scope, names)
    if attribute is not None:
        return frozenset({attribute})
    if _may_be_own(scope, names):
        return None
    if _in_parents(scope, names):
        return frozenset()
    if run.variables and (len(names) == 1 or names[0] in ("new", "old")):
        return frozenset()
    return None


def _inputs(
    run: Run, scope: Scope, expression: ast.Node
) -> frozenset[Attribute] | None:
    """Attributes that determine the expression's value; None when not known,
    or when it varies of itself."""
    found: set[Attribute] = set()
    for node in _walk(expression):
        if isinstance(node, ast.FuncCall):
            if _function_name(node) in run.schema.volatile | run.schema.set_returning:
                return None
            if node.over is not None:
                return None
    for node in _walk_here(expression):
        attributes: frozenset[Attribute] | None = frozenset()
        if isinstance(node, ast.ColumnRef):
            attributes = _reference(run, scope, node)
        elif isinstance(node, ast.SubLink) and node.subselect is not None:
            attributes = _subquery_inputs(run, scope, node.subselect)
        if attributes is None:
            return None
        found |= attributes
    return frozenset(found)


def _subquery_inputs(
    run: Run, scope: Scope, subquery: ast.Node
) -> frozenset[Attribute] | None:
    """What a subquery reads of this query. With queries inside it, every name
    that could be either's counts: more inputs only ask for more."""
    inner: Scope | None = None
    if isinstance(subquery, ast.SelectStmt) and _is_simple(subquery):
        inner = _read_select(run, subquery, scope).scope
    found: set[Attribute] = set()
    for node in _walk(subquery):
        if not isinstance(node, ast.ColumnRef):
            continue
        names = _strings(node.fields)
        if not names:
            continue  # its own *
        if inner is not None and (
            _own_column(inner, names) is not None or _may_be_own(inner, names)
        ):
            continue
        attribute = _own_column(scope, names)
        if attribute is not None:
            found.add(attribute)
        elif _may_be_own(scope, names):
            return None
    return frozenset(found)


def _is_simple(select: ast.SelectStmt) -> bool:
    """One query over tables, with none inside it."""
    for child in _children(select):
        for node in _walk(child):
            if isinstance(node, ast.SelectStmt | ast.RangeFunction | ast.WithClause):
                return False
    return not select.valuesLists


def _column(run: Run, scope: Scope, expression: ast.Node | None) -> Attribute | None:
    """The attribute a plain column is. A collation counts only if texts that
    differ never tie under it."""
    if isinstance(expression, ast.CollateClause):
        if _strings(expression.collname)[-1] in run.schema.tying_collations:
            return None
        return _column(run, scope, expression.arg)
    if not isinstance(expression, ast.ColumnRef):
        return None
    for part in _node_list(expression.fields):
        if isinstance(part, ast.A_Star):
            return None
    return _own_column(scope, _strings(expression.fields))


# Conditions


def _conjuncts(condition: ast.Node | None) -> Iterator[ast.Node]:
    if condition is None:
        return
    if (
        isinstance(condition, ast.BoolExpr)
        and condition.boolop == enums.BoolExprType.AND_EXPR
    ):
        for part in _nodes(condition.args):
            yield from _conjuncts(part)
        return
    yield condition


def _constant(expression: ast.Node | None) -> str | None:
    while isinstance(expression, ast.TypeCast):
        expression = expression.arg
    if not isinstance(expression, ast.A_Const) or expression.isnull:
        return None
    return _text(expression)


def _constants(value: object) -> frozenset[str] | None:
    """The values of `(…)` or of `ARRAY[…]`, all constants."""
    items = _node_list(value)
    if len(items) == 1 and isinstance(items[0], ast.A_ArrayExpr):
        items = _node_list(items[0].elements)
    found: set[str] = set()
    for item in items:
        constant = _constant(item)
        if constant is None:
            return None
        found.add(constant)
    return frozenset(found)


def _conditions(run: Run, scope: Scope, conjunct: ast.Node) -> list[Condition]:
    found: list[Condition] = []
    match conjunct:
        case ast.ColumnRef():
            column = _column(run, scope, conjunct)
            if column is not None:
                found.append(OneOf(column, frozenset({"TRUE"})))
                found.append(IsSet(column))
        case ast.BoolExpr(boolop=enums.BoolExprType.NOT_EXPR):
            for part in _nodes(conjunct.args):
                column = _column(run, scope, part)
                if column is not None:
                    found.append(OneOf(column, frozenset({"FALSE"})))
                    found.append(IsSet(column))
        case ast.NullTest():
            column = _column(run, scope, conjunct.arg)
            if column is None:
                return found
            if conjunct.nulltesttype == enums.NullTestType.IS_NULL:
                found.append(IsNull(column))
            else:
                found.append(IsSet(column))
        case ast.A_Expr():
            found += _comparison_conditions(run, scope, conjunct)
        case _:
            pass
    return found


def _comparison_conditions(
    run: Run, scope: Scope, comparison: ast.A_Expr
) -> list[Condition]:
    found: list[Condition] = []
    operator = _strings(comparison.name)[-1]
    left = _column(run, scope, comparison.lexpr)
    match comparison.kind:
        case enums.A_Expr_Kind.AEXPR_OP if operator in COMPARISONS:
            assert not isinstance(comparison.rexpr, tuple)
            right = _column(run, scope, comparison.rexpr)
            for column in (left, right):
                if column is not None:
                    found.append(IsSet(column))
            for column, other in (
                (left, comparison.rexpr),
                (right, comparison.lexpr),
            ):
                value = _constant(other)
                if operator == "=" and column is not None and value is not None:
                    found.append(OneOf(column, frozenset({value})))
        case enums.A_Expr_Kind.AEXPR_IN | enums.A_Expr_Kind.AEXPR_OP_ANY:
            if left is None or operator not in COMPARISONS:
                return found
            found.append(IsSet(left))
            values = _constants(comparison.rexpr)
            if operator == "=" and values is not None:
                found.append(OneOf(left, values))
        case enums.A_Expr_Kind.AEXPR_BETWEEN:
            if left is not None:
                found.append(IsSet(left))
        case _:
            pass
    return found


def _equalities(run: Run, scope: Scope, conjunct: ast.Node) -> list[Dependency]:
    match conjunct:
        case ast.ColumnRef() | ast.BoolExpr(boolop=enums.BoolExprType.NOT_EXPR):
            return _fixed(_conditions(run, scope, conjunct))
        case ast.NullTest(nulltesttype=enums.NullTestType.IS_NULL):
            return _fixed(_conditions(run, scope, conjunct))
        case ast.A_Expr(
            kind=enums.A_Expr_Kind.AEXPR_OP | enums.A_Expr_Kind.AEXPR_NOT_DISTINCT
        ):
            if _strings(conjunct.name)[-1] != "=":
                return []
            assert not isinstance(conjunct.rexpr, tuple)
            return _equal(run, scope, conjunct.lexpr, conjunct.rexpr)
        case _:
            return []


def _fixed(conditions: list[Condition]) -> list[Dependency]:
    found: list[Dependency] = []
    for condition in conditions:
        if not isinstance(condition, IsSet):
            found.append(Dependency(frozenset(), frozenset({condition.attribute})))
    return found


def _equal(
    run: Run, scope: Scope, left: ast.Node | None, right: ast.Node | None
) -> list[Dependency]:
    found: list[Dependency] = []
    if isinstance(left, ast.RowExpr) and isinstance(right, ast.RowExpr):
        for one, other in zip(
            _node_list(left.args), _node_list(right.args), strict=True
        ):
            found += _equal(run, scope, one, other)
        return found
    for column_side, value_side in ((left, right), (right, left)):
        column = _column(run, scope, column_side)
        if column is None or value_side is None:
            continue
        inputs = _inputs(run, scope, value_side)
        if inputs is not None:
            found.append(Dependency(inputs, frozenset({column})))
    return found


def _add_condition(
    run: Run, scope: Scope, facts: Facts, condition: ast.Node | None
) -> None:
    for conjunct in _conjuncts(condition):
        facts.conditions += _conditions(run, scope, conjunct)
        facts.dependencies += _equalities(run, scope, conjunct)


# Proof


def _set_attributes(facts: Facts) -> set[Attribute]:
    found: set[Attribute] = set()
    for condition in facts.conditions:
        if isinstance(condition, IsSet):
            found.add(condition.attribute)
    return found


def _states(facts: Facts, wanted: Condition) -> bool:
    for condition in facts.conditions:
        if condition == wanted:
            return True
        if (
            isinstance(wanted, OneOf)
            and isinstance(condition, OneOf)
            and condition.attribute == wanted.attribute
            and condition.values <= wanted.values
        ):
            return True
    return False


def _closure(facts: Facts, start: frozenset[Attribute]) -> set[Attribute]:
    """Every attribute that rows agreeing on `start` agree on."""
    dependencies = list(facts.dependencies)
    for key in facts.keys:
        if all(_states(facts, wanted) for wanted in key.conditions):
            dependencies.append(key.dependency)
    known = set(start)
    grew = True
    while grew:
        grew = False
        for dependency in dependencies:
            if dependency.left <= known and not dependency.right <= known:
                known |= dependency.right
                grew = True
    return known


def _determined(
    run: Run,
    scope: Scope,
    expression: ast.Node,
    known: set[Attribute],
    texts: set[str],
) -> bool:
    if texts and _text(expression) in texts:
        return True
    inputs = _inputs(run, scope, expression)
    return inputs is not None and inputs <= known


def _sort_expressions(query: Query) -> list[ast.Node]:
    """What each `ORDER BY` item sorts by: a bare name means an output first,
    a number is an output's place."""
    found: list[ast.Node] = []
    for item in _nodes(query.select.sortClause):
        if not isinstance(item, ast.SortBy) or item.node is None:
            continue
        if item.sortby_dir == enums.SortByDir.SORTBY_USING:
            continue
        expression = item.node
        if isinstance(expression, ast.ColumnRef) and len(expression.fields or ()) == 1:
            names = _strings(expression.fields)
            for output in query.outputs:
                if [output.name] == names:
                    expression = output.expression
                    break
        found.append(_by_place(query.outputs, expression))
    return found


def _by_place(outputs: tuple[Output, ...], expression: ast.Node) -> ast.Node:
    if isinstance(expression, ast.A_Const) and isinstance(expression.val, ast.Integer):
        place = expression.val.ival
        if place is not None and 1 <= place <= len(outputs):
            return outputs[place - 1].expression
    return expression


def _sorted_by(
    run: Run, query: Query, expressions: list[ast.Node]
) -> tuple[set[Attribute], set[str]]:
    """What rows that tie on these expressions agree on: attributes, and
    expressions as text."""
    start: set[Attribute] = set()
    texts: set[str] = set()
    for expression in expressions:
        column = _column(run, query.scope, expression)
        if column is not None:
            start.add(column)
        elif not _may_tie(run, expression):
            inputs = _inputs(run, query.scope, expression)
            if inputs is not None:
                texts.add(_text(expression))
    return _closure(query.facts, frozenset(start)), texts


def _may_tie(run: Run, expression: ast.Node) -> bool:
    """Whether different values of it may tie."""
    for node in _walk(expression):
        if (
            isinstance(node, ast.CollateClause)
            and _strings(node.collname)[-1] in run.schema.tying_collations
        ):
            return True
    return False


def _several_per_row(run: Run, query: Query) -> bool:
    """A set-returning function among the outputs: several rows per row."""
    for node in _walk_here(query.select.targetList):
        if (
            isinstance(node, ast.FuncCall)
            and _function_name(node) in run.schema.set_returning
        ):
            return True
    return False


def _unproven_sort(run: Run, query: Query) -> str | None:
    """Why rows that differ may tie; None when they cannot."""
    select = query.select
    if _several_per_row(run, query):
        return "a function among the outputs returns several rows"
    if query.aggregated:
        return None
    known, texts = _sorted_by(run, query, _sort_expressions(query))
    what = "sorts with ties" if select.sortClause else "has no ORDER BY"
    if select.lockingClause:
        what = f"a lock of several rows {what}"
    if query.grouped is not None:
        for item in query.grouped:
            if not _determined(run, query.scope, item, known, texts):
                return f"{what}: the group {_text(item)} is left open"
        return None
    if query.facts.identities <= known:
        return None
    # Rows that tie and return the same need no order, unless they are
    # locked: the order decides which a LIMIT takes, and which lock waits.
    if not select.lockingClause:
        open_outputs: list[str] = []
        for output in query.outputs:
            if not _determined(run, query.scope, output.expression, known, texts):
                open_outputs.append(_text(output.expression))
        if not open_outputs:
            return None
    return f"{what}: no unique key of {_open_relations(query, known)}"


def _open_relations(query: Query, known: set[Attribute]) -> str:
    names: list[str] = []
    for alias, relation in query.scope.relations.items():
        if (relation.number, IDENTITY) not in known:
            names.append(alias)
    return ", ".join(names)


def _at_most_one(run: Run, query: Query) -> bool:
    if _several_per_row(run, query):
        return False
    if query.aggregated:
        return True
    select = query.select
    ties = select.limitOption == enums.LimitOption.LIMIT_OPTION_WITH_TIES
    if _constant(select.limitCount) == "1" and not ties:
        return True
    known = _closure(query.facts, frozenset())
    if query.grouped is not None:
        for item in query.grouped:
            if not _determined(run, query.scope, item, known, set()):
                return False
        return True
    return query.facts.identities <= known


# FROM


def _opaque(run: Run, scope: Scope, alias: str | None) -> Facts:
    """A relation nothing is known of."""
    number = next(run.numbers)
    if alias is not None:
        scope.relations[alias] = Relation(number, None)
    else:
        scope.relations[f" {number}"] = Relation(number, None)
    return Facts(identities={(number, IDENTITY)})


def _table(run: Run, name: ast.RangeVar) -> Table | None:
    qualified = _table_name(run, name)
    return None if qualified is None else run.schema.tables[qualified]


def _table_name(run: Run, name: ast.RangeVar) -> str | None:
    """ "schema.table", where the search path finds it."""
    if name.schemaname is not None:
        qualified = f"{name.schemaname}.{name.relname}"
        return qualified if qualified in run.schema.tables else None
    for place in (*run.search_path, "pg_catalog"):
        qualified = f"{place}.{name.relname}"
        if qualified in run.schema.tables:
            return qualified
    return None


def _table_facts(run: Run, scope: Scope, name: ast.RangeVar) -> Facts:
    alias = name.relname if name.alias is None else name.alias.aliasname
    table = _table(run, name)
    renamed = name.alias is not None and name.alias.colnames
    if table is None or alias is None or renamed:
        return _opaque(run, scope, alias)
    number = next(run.numbers)
    columns: dict[str, Attribute] = {}
    for column in table.columns:
        columns[column] = (number, column)
    scope.relations[alias] = Relation(number, columns)
    identity: Attribute = (number, IDENTITY)
    facts = Facts(identities={identity})
    facts.conditions.append(IsSet(identity))
    for column in sorted(table.required):
        facts.conditions.append(IsSet((number, column)))
    facts.dependencies.append(
        Dependency(frozenset({identity}), frozenset(columns.values()))
    )
    for key in table.keys:
        under = _key_conditions(run, key, alias, scope.relations[alias])
        if under is None:
            continue
        left: set[Attribute] = set()
        for column in key.columns:
            left.add((number, column))
        facts.keys.append(
            KeyUnder(Dependency(frozenset(left), frozenset({identity})), under)
        )
    return facts


def _key_conditions(
    run: Run, key: Key, alias: str, relation: Relation
) -> tuple[Condition, ...] | None:
    """What a query must state for the key to hold; None when that cannot be
    read."""
    wanted: list[Condition] = []
    for column in sorted(key.nullable):
        wanted.append(IsSet((relation.number, column)))
    if key.predicate is None:
        return tuple(wanted)
    parsed = parse_sql(f"SELECT 1 WHERE {key.predicate}")[0].stmt
    assert isinstance(parsed, ast.SelectStmt)
    scope = Scope(parent=None, tables={}, relations={alias: relation})
    for conjunct in _conjuncts(parsed.whereClause):
        conditions = _conditions(run, scope, conjunct)
        values: list[Condition] = []
        for condition in conditions:
            if not isinstance(condition, IsSet):
                values.append(condition)
        if isinstance(conjunct, ast.NullTest):
            values = conditions
        if not values:
            return None
        wanted += values
    return tuple(wanted)


def _item_facts(run: Run, scope: Scope, item: ast.Node) -> Facts:
    match item:
        case ast.RangeVar():
            if item.schemaname is None and item.relname in scope.tables:
                return _common_table_facts(run, scope, item)
            return _table_facts(run, scope, item)
        case ast.RangeSubselect():
            alias = None if item.alias is None else item.alias.aliasname
            if item.lateral or item.subquery is None:
                if item.subquery is not None:
                    _check_nested(run, item.subquery, scope, ordered=False)
                return _opaque(run, scope, alias)
            outer = Scope(parent=scope.parent, tables=scope.tables)
            colnames: list[str] = []
            if item.alias is not None:
                colnames = _strings(item.alias.colnames)
            return _derived(run, scope, alias, item.subquery, outer, colnames)
        case ast.JoinExpr():
            return _join_facts(run, scope, item)
        case ast.RangeFunction():
            _check_expressions(run, scope, item.functions)
            alias = None if item.alias is None else item.alias.aliasname
            return _opaque(run, scope, alias)
        case _:
            return _opaque(run, scope, None)


def _join_facts(run: Run, scope: Scope, join: ast.JoinExpr) -> Facts:
    if join.larg is None or join.rarg is None:
        return _opaque(run, scope, None)
    left = _item_facts(run, scope, join.larg)
    right = _item_facts(run, scope, join.rarg)
    _check_expressions(run, scope, join.quals)
    if join.alias is not None and join.alias.aliasname is not None:
        scope.relations[join.alias.aliasname] = Relation(next(run.numbers), None)
    joined = Facts()
    joined.add(left)
    joined.add(right)
    known_join = not join.isNatural and join.alias is None
    if known_join and join.jointype == enums.JoinType.JOIN_INNER:
        _add_condition(run, scope, joined, join.quals)
        _add_using(run, scope, joined, join)
        return joined
    # The one column of each name is neither side's own.
    for name in _strings(join.usingClause):
        scope.merged[name] = (next(run.numbers), name)
    if known_join and join.jointype == enums.JoinType.JOIN_LEFT:
        # For one row on the left, one row at most on the right: its match,
        # or the row of NULLs.
        _add_condition(run, scope, joined, join.quals)
        matched = _closure(joined, frozenset(left.identities))
        found = Facts()
        found.add(left)
        found.add(_null_extended(right))
        if not join.usingClause and right.identities <= matched:
            found.dependencies.append(
                Dependency(frozenset(left.identities), frozenset(right.identities))
            )
        return found
    found = _null_extended(left)
    found.add(_null_extended(right))
    return found


def _add_using(run: Run, scope: Scope, facts: Facts, join: ast.JoinExpr) -> None:
    """`USING (name)` where each side has the column in one relation."""
    for name in _strings(join.usingClause):
        sides: list[Attribute] = []
        for relation in scope.relations.values():
            if (relation.number, IDENTITY) not in facts.identities:
                continue
            if relation.columns is not None and name in relation.columns:
                sides.append(relation.columns[name])
        if len(sides) != 2:
            scope.merged[name] = (next(run.numbers), name)
            continue
        one, other = sides
        facts.dependencies.append(Dependency(frozenset({one}), frozenset({other})))
        facts.dependencies.append(Dependency(frozenset({other}), frozenset({one})))
        facts.conditions += [IsSet(one), IsSet(other)]
        scope.merged[name] = one


def _null_extended(facts: Facts) -> Facts:
    """What still holds when some rows are all NULL: a dependency whose left
    side is never all NULL in a real row."""
    always_set = _set_attributes(facts)
    found = Facts(identities=set(facts.identities))
    for dependency in facts.dependencies:
        if dependency.left & always_set:
            found.dependencies.append(dependency)
    for key in facts.keys:
        # An outer condition that the column is set leaves real rows only.
        wants_set = any(isinstance(wanted, IsSet) for wanted in key.conditions)
        if key.dependency.left & always_set or wants_set:
            found.keys.append(key)
    return found


def _common_table_facts(run: Run, scope: Scope, name: ast.RangeVar) -> Facts:
    assert name.relname is not None
    table = scope.tables[name.relname]
    alias = name.relname if name.alias is None else name.alias.aliasname
    if table.query is None:
        return _opaque(run, scope, alias)
    colnames = list(table.names)
    if name.alias is not None and name.alias.colnames:
        colnames = _strings(name.alias.colnames)
    return _derived(run, scope, alias, table.query, table.scope, colnames)


def _derived(
    run: Run,
    scope: Scope,
    alias: str | None,
    query: ast.Node,
    outer: Scope,
    colnames: list[str],
) -> Facts:
    """A subquery in `FROM`, or a `WITH` query."""
    number = next(run.numbers)
    identity: Attribute = (number, IDENTITY)
    match query:
        case ast.SelectStmt():
            facts, outputs = _derived_select(run, query, outer, identity)
        case ast.InsertStmt() | ast.UpdateStmt() | ast.DeleteStmt():
            facts, outputs = _derived_write(run, query, outer, identity)
        case _:
            return _opaque(run, scope, alias)
    if outputs is None:
        scope.relations[alias or f" {number}"] = Relation(number, None)
        facts.identities = {identity}
        return facts
    names: list[str | None] = []
    for output in outputs:
        names.append(output.name)
    names[: len(colnames)] = colnames
    columns: dict[str, Attribute] = {}
    for place, name in enumerate(names):
        attribute: Attribute = (number, str(place))
        if name is not None and name not in columns:
            columns[name] = attribute
        facts.dependencies.append(
            Dependency(frozenset({identity}), frozenset({attribute}))
        )
    scope.relations[alias or f" {number}"] = Relation(number, columns)
    facts.identities = {identity}
    facts.conditions.append(IsSet(identity))
    return facts


def _derived_select(
    run: Run, select: ast.SelectStmt, outer: Scope, identity: Attribute
) -> tuple[Facts, tuple[Output, ...] | None]:
    if select.op != enums.SetOperation.SETOP_NONE and select.op is not None:
        _check_select(run, select, outer, ordered=False)
        return _derived_set_operation(select, identity)
    query = _check_select(run, select, outer, ordered=False)
    if query is None or _has_star(query.outputs):
        return Facts(), None
    number = identity[0]
    whole = frozenset({identity})
    if query.aggregated:
        facts = Facts()
        if _at_most_one(run, query):
            facts.dependencies.append(Dependency(frozenset(), whole))
        return facts, query.outputs
    facts = Facts()
    facts.add(query.facts)
    if _at_most_one(run, query):
        facts.dependencies.append(Dependency(frozenset(), whole))
    several = _several_per_row(run, query)
    if query.grouped is None and not several:
        inner = frozenset(query.facts.identities)
        facts.dependencies.append(Dependency(inner, whole))
        if not select.distinctClause:
            facts.dependencies.append(Dependency(whole, inner))
    if query.grouped is not None and not several:
        _add_rows_by(run, query, facts, list(query.grouped), whole)
    places: set[Attribute] = set()
    always_set = _set_attributes(facts)
    for place, output in enumerate(query.outputs):
        attribute: Attribute = (number, str(place))
        places.add(attribute)
        column = _column(run, query.scope, output.expression)
        if column is not None:
            facts.dependencies.append(
                Dependency(frozenset({column}), frozenset({attribute}))
            )
            facts.dependencies.append(
                Dependency(frozenset({attribute}), frozenset({column}))
            )
            if column in always_set:
                facts.conditions.append(IsSet(attribute))
        elif query.grouped is None:
            inputs = _inputs(run, query.scope, output.expression)
            if inputs is not None:
                facts.dependencies.append(Dependency(inputs, frozenset({attribute})))
    if select.distinctClause and not _distinct_on(select):
        facts.dependencies.append(Dependency(frozenset(places), whole))
    if _distinct_on(select):
        items: list[ast.Node] = []
        for item in _distinct_on(select):
            items.append(_group_expression(run, query.scope, query.outputs, item))
        _add_rows_by(run, query, facts, items, whole)
    return facts, query.outputs


def _add_rows_by(
    run: Run,
    query: Query,
    facts: Facts,
    items: list[ast.Node],
    whole: frozenset[Attribute],
) -> None:
    """One row for each value of `items`."""
    left: set[Attribute] = set()
    for item in items:
        inputs = _inputs(run, query.scope, item)
        if inputs is None:
            return
        left |= inputs
    facts.dependencies.append(Dependency(frozenset(left), whole))


def _derived_set_operation(
    select: ast.SelectStmt, identity: Attribute
) -> tuple[Facts, tuple[Output, ...] | None]:
    first = select
    while first.larg is not None:
        first = first.larg
    outputs = _outputs(first)
    if first.valuesLists or _has_star(outputs):
        return Facts(), None
    facts = Facts()
    if not select.all:
        places: set[Attribute] = set()
        for place in range(len(outputs)):
            places.add((identity[0], str(place)))
        facts.dependencies.append(Dependency(frozenset(places), frozenset({identity})))
    return facts, outputs


def _has_star(outputs: tuple[Output, ...]) -> bool:
    for output in outputs:
        expression = output.expression
        if isinstance(expression, ast.ColumnRef):
            for part in _node_list(expression.fields):
                if isinstance(part, ast.A_Star):
                    return True
    return False


def _derived_write(
    run: Run,
    statement: ast.InsertStmt | ast.UpdateStmt | ast.DeleteStmt,
    outer: Scope,
    identity: Attribute,
) -> tuple[Facts, tuple[Output, ...] | None]:
    """The rows a write returns: each row of its table once, so the table's
    own keys hold. What its `WHERE` says is of the rows before."""
    single = _check_write(run, statement, outer)
    clause = statement.returningClause
    outputs = _targets(None if clause is None else clause.exprs)
    facts = Facts()
    whole = frozenset({identity})
    if single:
        facts.dependencies.append(Dependency(frozenset(), whole))
    if statement.relation is None or _has_star(outputs):
        return facts, None
    scope = Scope(parent=outer, tables=outer.tables)
    facts.add(_table_facts(run, scope, statement.relation))
    inner = frozenset(facts.identities)
    facts.dependencies.append(Dependency(inner, whole))
    facts.dependencies.append(Dependency(whole, inner))
    always_set = _set_attributes(facts)
    for place, output in enumerate(outputs):
        attribute: Attribute = (identity[0], str(place))
        expression = output.expression
        if not isinstance(expression, ast.ColumnRef):
            continue
        # One relation, whatever USING or FROM adds: a bare name must be its.
        names = _strings(expression.fields)
        relation = scope.relations[_target_alias(statement.relation)]
        if relation.columns is None or names[-1] not in relation.columns:
            continue
        if len(names) > 1 and names[-2] != _target_alias(statement.relation):
            continue
        column = relation.columns[names[-1]]
        one, other = frozenset({column}), frozenset({attribute})
        facts.dependencies += [Dependency(one, other), Dependency(other, one)]
        if column in always_set:
            facts.conditions.append(IsSet(attribute))
    return facts, outputs


def _target_alias(target: ast.RangeVar) -> str:
    alias = target.relname if target.alias is None else target.alias.aliasname
    assert alias is not None
    return alias


# Checks


def _with_tables(run: Run, clause: ast.WithClause | None, outer: Scope) -> Scope:
    """The scope a query's own `WITH` queries make, each checked."""
    if clause is None:
        return outer
    tables = dict(outer.tables)
    for node in _nodes(clause.ctes):
        assert isinstance(node, ast.CommonTableExpr)
        assert node.ctename is not None and node.ctequery is not None
        names = tuple(_strings(node.aliascolnames))
        if clause.recursive:
            # It may name itself, and one further down: read as unknown.
            tables[node.ctename] = CommonTable(query=None, names=names, scope=outer)
    for node in _nodes(clause.ctes):
        assert isinstance(node, ast.CommonTableExpr)
        assert node.ctename is not None and node.ctequery is not None
        scope = replace(outer, tables=dict(tables))
        _check_nested(run, node.ctequery, scope, ordered=False)
        if not clause.recursive:
            tables[node.ctename] = CommonTable(
                query=node.ctequery,
                names=tuple(_strings(node.aliascolnames)),
                scope=scope,
            )
    return replace(outer, tables=tables)


def _check_nested(run: Run, query: ast.Node, outer: Scope, *, ordered: bool) -> None:
    match query:
        case ast.SelectStmt():
            _check_select(run, query, outer, ordered=ordered)
        case ast.InsertStmt() | ast.UpdateStmt() | ast.DeleteStmt():
            _check_write(run, query, outer)
        case _:
            run.refusals.append(f"cannot read a {type(query).__name__}")


def _check_select(
    run: Run, select: ast.SelectStmt, outer: Scope, *, ordered: bool
) -> Query | None:
    """Checks a query and those inside it. `ordered`: whoever reads its rows
    reads them in order. None for a set operation or `VALUES`."""
    outer = _with_tables(run, select.withClause, outer)
    ordered = ordered or select.limitCount is not None or select.limitOffset is not None
    if select.op is not None and select.op != enums.SetOperation.SETOP_NONE:
        _check_set_operation(run, select, outer, ordered=ordered)
        return None
    if select.valuesLists:
        _check_expressions(run, outer, select.valuesLists)
        if ordered and len(select.valuesLists) > 1:
            run.refusals.append("VALUES of several rows has no order")
        return None
    query = _read_select(run, select, outer)
    # Rows are locked in the order they are read, whoever reads them.
    if ordered or _distinct_on(select) or select.lockingClause:
        why = _unproven_sort(run, query)
        if why is not None:
            run.refusals.append(why)
    _check_expressions(
        run,
        query.scope,
        (
            select.targetList,
            select.whereClause,
            select.groupClause,
            select.havingClause,
            select.sortClause,
            select.limitCount,
            select.limitOffset,
            select.windowClause,
        ),
    )
    _check_aggregates(run, query)
    return query


def _distinct_on(select: ast.SelectStmt) -> list[ast.Node]:
    return _node_list(select.distinctClause)


def _read_select(run: Run, select: ast.SelectStmt, outer: Scope) -> Query:
    scope = _inside(outer)
    facts = Facts()
    for item in _nodes(select.fromClause):
        facts.add(_item_facts(run, scope, item))
    _add_condition(run, scope, facts, select.whereClause)
    outputs = _outputs(select)
    grouped: list[ast.Node] = []
    for item in _nodes(select.groupClause):
        grouped.append(_group_expression(run, scope, outputs, item))
    return Query(
        select=select,
        scope=scope,
        facts=facts,
        outputs=outputs,
        grouped=tuple(grouped) if grouped else None,
        aggregated=not grouped and _aggregates(run, select),
    )


def _inside(outer: Scope) -> Scope:
    return Scope(parent=outer if outer.relations else outer.parent, tables=outer.tables)


def _group_expression(
    run: Run, scope: Scope, outputs: tuple[Output, ...], item: ast.Node
) -> ast.Node:
    """A bare name means a column first, then an output."""
    if isinstance(item, ast.ColumnRef) and _column(run, scope, item) is None:
        names = _strings(item.fields)
        for output in outputs:
            if [output.name] == names:
                return output.expression
    return _by_place(outputs, item)


def _aggregates(run: Run, select: ast.SelectStmt) -> bool:
    if select.havingClause is not None:
        return True
    for node in _walk_here((select.targetList, select.sortClause)):
        if (
            isinstance(node, ast.FuncCall)
            and node.over is None
            and _function_name(node) in run.schema.aggregates
        ):
            return True
    return False


def _check_set_operation(
    run: Run, select: ast.SelectStmt, outer: Scope, *, ordered: bool
) -> None:
    for side in (select.larg, select.rarg):
        assert side is not None
        _check_select(run, side, outer, ordered=False)
    _check_expressions(run, outer, (select.limitCount, select.limitOffset))
    if not ordered:
        return
    first = select
    while first.larg is not None:
        first = first.larg
    outputs = _outputs(first)
    sorted_names: set[str] = set()
    places: set[int] = set()
    for item in _nodes(select.sortClause):
        if not isinstance(item, ast.SortBy) or item.node is None:
            continue
        node = item.node
        if isinstance(node, ast.ColumnRef):
            sorted_names |= set(_strings(node.fields))
        if isinstance(node, ast.A_Const) and isinstance(node.val, ast.Integer):
            places.add(node.val.ival or 0)
    for place, output in enumerate(outputs, start=1):
        if output.name not in sorted_names and place not in places:
            run.refusals.append("a set operation sorts by less than all it returns")
            return
    if not outputs:
        run.refusals.append("a set operation of VALUES has no order")


def _check_expressions(run: Run, scope: Scope, value: object) -> None:
    """The subqueries of expressions."""
    for node in _walk_here(value):
        if isinstance(node, ast.SubLink) and node.subselect is not None:
            ordered = node.subLinkType == enums.SubLinkType.ARRAY_SUBLINK
            _check_nested(run, node.subselect, scope, ordered=ordered)
        if isinstance(node, ast.FuncCall) and node.over is not None:
            run.refusals.append("a window function: not read by the proof")


def _check_aggregates(run: Run, query: Query) -> None:
    select = query.select
    for node in _walk_here((select.targetList, select.havingClause, select.sortClause)):
        if not isinstance(node, ast.FuncCall) or node.over is not None:
            continue
        name = _function_name(node)
        if name not in run.schema.aggregates or name in ORDER_FREE_AGGREGATES:
            continue
        if node.agg_within_group:
            run.refusals.append(f"{name}(…) WITHIN GROUP: not read by the proof")
            continue
        order: list[ast.Node] = list(query.grouped or ())
        for item in _nodes(node.agg_order):
            if isinstance(item, ast.SortBy) and item.node is not None:
                order.append(item.node)
        known, texts = _sorted_by(run, query, order)
        if query.facts.identities <= known:
            continue
        for argument in _nodes(node.args):
            if not _determined(run, query.scope, argument, known, texts):
                run.refusals.append(f"{name}(…) sorts its input with ties, or not")
                break


def _check_write(
    run: Run,
    statement: ast.InsertStmt | ast.UpdateStmt | ast.DeleteStmt,
    outer: Scope,
) -> bool:
    """Checks a write and the queries inside it; whether it touches one row at
    most."""
    outer = _with_tables(run, statement.withClause, outer)
    if isinstance(statement, ast.InsertStmt):
        return _check_insert(run, statement, outer)
    scope = _inside(outer)
    assert statement.relation is not None
    facts = _table_facts(run, scope, statement.relation)
    target = frozenset(facts.identities)
    others = (
        statement.fromClause
        if isinstance(statement, ast.UpdateStmt)
        else statement.usingClause
    )
    for item in _nodes(others):
        facts.add(_item_facts(run, scope, item))
    _add_condition(run, scope, facts, statement.whereClause)
    values: list[ast.Node] = []
    if isinstance(statement, ast.UpdateStmt):
        for output in _targets(statement.targetList):
            values.append(output.expression)
    if statement.returningClause is not None:
        for output in _targets(statement.returningClause.exprs):
            values.append(output.expression)
    _check_expressions(run, scope, (statement.whereClause, tuple(values)))
    if others:
        known = _closure(facts, target)
        for value in values:
            if not facts.identities <= known and not _determined(
                run, scope, value, known, set()
            ):
                run.refusals.append(
                    f"a row may join several, and {_text(value)} is from any of them"
                )
    single = target <= _closure(facts, frozenset())
    if not single:
        verb = "an UPDATE" if isinstance(statement, ast.UpdateStmt) else "a DELETE"
        if _draws(run, statement):
            run.refusals.append(f"{verb} of several rows draws from a sequence")
        if not _locked_first(run, statement, scope):
            run.refusals.append(
                f"{verb} of several rows does not lock them first: join them by a"
                " unique key to a WITH query that locks them FOR UPDATE, sorted"
            )
    return single


def _draws(
    run: Run, statement: ast.InsertStmt | ast.UpdateStmt | ast.DeleteStmt
) -> bool:
    """Whether it takes a value from a sequence for each row it writes, in
    their order: by nextval, by an UPDATE's SET … = DEFAULT, or by an INSERT
    leaving a column out. Its WITH queries are checked by themselves."""
    for slot in statement:
        if slot == "withClause":
            continue
        for node in _walk(getattr(statement, slot)):
            if (
                isinstance(node, ast.FuncCall)
                and _function_name(node) in SEQUENCE_FUNCTIONS
            ):
                return True
    assert statement.relation is not None
    table = _table(run, statement.relation)
    if table is None:
        return False
    match statement:
        case ast.InsertStmt():
            given = set(_target_names(statement.cols))
            return bool(table.drawn - given)
        case ast.UpdateStmt():
            for target in _nodes(statement.targetList):
                if (
                    isinstance(target, ast.ResTarget)
                    and isinstance(target.val, ast.SetToDefault)
                    and target.name in table.drawn
                ):
                    return True
            return False
        case ast.DeleteStmt():
            return False


def _target_names(targets: object) -> list[str]:
    names: list[str] = []
    for target in _nodes(targets):
        if isinstance(target, ast.ResTarget) and target.name is not None:
            names.append(target.name)
    return names


def _locked_first(
    run: Run, statement: ast.UpdateStmt | ast.DeleteStmt, scope: Scope
) -> bool:
    """Whether every row it touches was locked before, in a fixed order: it
    joins the rows of a WITH query by a unique key of its table, all of whose
    columns are set, and that query locks them FOR UPDATE, reading the table
    alone; the lock's own check holds it to an order without ties.
    PostgreSQL does not fold a WITH query that locks into the statement, so it
    locks them in its order before the write reaches each."""
    assert statement.relation is not None
    target = _table_name(run, statement.relation)
    table = _table(run, statement.relation)
    if target is None or table is None:
        return False
    alias = _target_alias(statement.relation)
    others = (
        statement.fromClause
        if isinstance(statement, ast.UpdateStmt)
        else statement.usingClause
    )
    for item in _nodes(others):
        if not isinstance(item, ast.RangeVar) or item.schemaname is not None:
            continue
        common = scope.tables.get(str(item.relname))
        if common is None or not _locks_for_update(run, common, target):
            continue
        assert isinstance(common.query, ast.SelectStmt)
        joined = _joined_columns(statement.whereClause, alias, _target_alias(item))
        columns = _column_names(common)
        for key in table.keys:
            if key.predicate is not None or key.nullable:
                continue
            if all(
                columns.get(joined.get(column, "")) == column for column in key.columns
            ):
                return True
    return False


def _locks_for_update(run: Run, common: CommonTable, target: str) -> bool:
    """A WITH query that reads only `target` and locks its rows FOR UPDATE."""
    query = common.query
    if not isinstance(query, ast.SelectStmt) or not query.lockingClause:
        return False
    for clause in _nodes(query.lockingClause):
        assert isinstance(clause, ast.LockingClause)
        if clause.strength != enums.LockClauseStrength.LCS_FORUPDATE:
            return False
        if clause.waitPolicy == enums.LockWaitPolicy.LockWaitSkip:
            return False
    sources = _node_list(query.fromClause)
    return (
        len(sources) == 1
        and isinstance(sources[0], ast.RangeVar)
        and _table_name(run, sources[0]) == target
    )


def _column_names(common: CommonTable) -> dict[str, str]:
    """Of a WITH query: each output that is a column of its table, by name."""
    assert isinstance(common.query, ast.SelectStmt)
    found: dict[str, str] = {}
    for place, output in enumerate(_outputs(common.query)):
        expression = output.expression
        if not isinstance(expression, ast.ColumnRef):
            continue
        name = common.names[place] if place < len(common.names) else output.name
        if name is not None:
            found[name] = _strings(expression.fields)[-1]
    return found


def _joined_columns(
    condition: ast.Node | None, target: str, other: str
) -> dict[str, str]:
    """The columns of `target` that its WHERE sets equal to one of `other`,
    each named with its alias: column, then the other's output."""
    found: dict[str, str] = {}
    for conjunct in _conjuncts(condition):
        if not (
            isinstance(conjunct, ast.A_Expr)
            and conjunct.kind == enums.A_Expr_Kind.AEXPR_OP
            and _strings(conjunct.name) == ["="]
            and isinstance(conjunct.lexpr, ast.ColumnRef)
            and isinstance(conjunct.rexpr, ast.ColumnRef)
        ):
            continue
        sides = (_strings(conjunct.lexpr.fields), _strings(conjunct.rexpr.fields))
        for one, two in (sides, sides[::-1]):
            if len(one) == 2 and len(two) == 2 and one[0] == target and two[0] == other:
                found[one[1]] = two[1]
    return found


def _check_insert(run: Run, statement: ast.InsertStmt, outer: Scope) -> bool:
    scope = _inside(outer)
    if statement.relation is not None:
        _table_facts(run, scope, statement.relation)
    conflict = statement.onConflictClause
    if conflict is not None:
        _check_expressions(run, scope, (conflict.targetList, conflict.whereClause))
    if statement.returningClause is not None:
        _check_expressions(run, scope, statement.returningClause.exprs)
    source = statement.selectStmt
    if source is None:
        return True
    if not isinstance(source, ast.SelectStmt):
        run.refusals.append(f"cannot read a {type(source).__name__}")
        return False
    query = _check_select(run, source, outer, ordered=False)
    if source.valuesLists:
        # Inserted in the order it lists them.
        return len(source.valuesLists) == 1
    single = query is not None and _at_most_one(run, query)
    if not single and _draws(run, statement):
        run.refusals.append("an INSERT … SELECT of several rows draws from a sequence")
    return single

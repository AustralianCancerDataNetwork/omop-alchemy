"""Helpers that adjust how a statement is built or executed."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Any

import sqlalchemy as sa
import sqlalchemy.orm as so
from oa_configurator import Dialect
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import CompileError
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.sql import coercions, roles
from sqlalchemy.sql.base import Executable
from sqlalchemy.sql.visitors import InternalTraversal, _TraverseInternalsType


def stream[StatementT: Executable](stmt: StatementT, batch_size: int = 10_000) -> StatementT:
    """Return stmt configured to fetch its rows in batches.

    On dialects with server-side cursors (psycopg, psycopg2) the driver sends
    ``batch_size`` rows at a time instead of the whole result at execution, so
    a consumer that stops early does not pay for the remaining rows. Other
    dialects ignore the options and behave as before.

    Each streamed result opens a named cursor, which costs more than a plain
    fetch for small results. Use it for results that can be large or
    consumers that can stop early, not for small lookups.

    Parameters
    ----------
    stmt : sqlalchemy.sql.base.Executable
        Statement to stream. It is not modified.
    batch_size : int, default 10000
        Rows fetched per round trip. Overrides any ``yield_per`` set on the
        engine or session for this statement.

    Returns
    -------
    sqlalchemy.sql.base.Executable
        A copy of stmt with ``stream_results`` and ``yield_per`` set.
    """
    return stmt.execution_options(stream_results=True, yield_per=batch_size)


class _ValueList(sa.types.TypeDecorator[list[Any]]):
    """Bind type that sends a list as one array or JSON parameter.

    Parameters
    ----------
    item_type : sqlalchemy.types.TypeEngine
        Type of each list element, used for the array on PostgreSQL and DuckDB.
    """

    impl = sa.JSON
    cache_ok = True

    def __init__(self, item_type: sa.types.TypeEngine[Any]) -> None:
        super().__init__()
        self.item_type = item_type

    def load_dialect_impl(self, dialect: sa.Dialect) -> sa.types.TypeEngine[Any]:
        if dialect.name in (Dialect.POSTGRESQL, Dialect.DUCKDB):
            return dialect.type_descriptor(postgresql.ARRAY(self.item_type))
        return dialect.type_descriptor(sa.JSON())


class InValues(sa.ColumnElement[bool]):
    """Membership test that binds the whole value list as one parameter.

    Compiles to ``column = ANY(array)`` on PostgreSQL and DuckDB and to
    ``column IN (SELECT value FROM json_each(text))`` on SQLite. The default
    dialect used by ``str()`` renders a plain ``IN`` list and any other
    dialect raises ``CompileError``. Build it with :func:`in_values`.

    Notes
    -----
    - The compiled statement is cached (`inherit_cache` is True) so the statement text stays the same whatever the values.

    Parameters
    ----------
    column : sqlalchemy.SQLColumnExpression
        Column to test.
    values : collections.abc.Iterable
        Values to match, coerced to ``int`` for integer columns and ``str``
        otherwise.

    Notes
    -----
    The list is one bind parameter, so the compiled SQL is identical for any
    values and any list length. It is cached per statement shape
    (``inherit_cache``), and only the parameter value changes between
    executions.
    """

    inherit_cache = True
    type = sa.Boolean()
    _is_implicitly_boolean = True
    _traverse_internals: _TraverseInternalsType = [  # noqa: RUF012
        ("column", InternalTraversal.dp_clauseelement),
        ("values", InternalTraversal.dp_clauseelement),
    ]

    def __init__(self, column: sa.SQLColumnExpression[Any], values: Iterable[Any]) -> None:
        self.column: sa.ColumnElement[Any] = coercions.expect(roles.ExpressionElementRole, column)
        coerce = int if isinstance(self.column.type, sa.Integer) else str
        self.items = [coerce(value) for value in values]
        self.values = sa.bindparam(None, self.items, type_=_ValueList(self.column.type))

    @property
    def _from_objects(self) -> list[sa.FromClause]:
        return self.column._from_objects


@compiles(InValues)
def _compile_in_list(element: InValues, compiler: Any, **kw: Any) -> str:
    if compiler.dialect.name != "default":
        raise CompileError(f"in_values does not support the {compiler.dialect.name} dialect")
    return compiler.process(element.column.in_(element.items), **kw)


@compiles(InValues, Dialect.POSTGRESQL)
@compiles(InValues, Dialect.DUCKDB)
def _compile_any_array(element: InValues, compiler: Any, **kw: Any) -> str:
    column = compiler.process(element.column, **kw)
    return f"{column} = ANY({compiler.process(element.values, **kw)})"


@compiles(InValues, Dialect.SQLITE)
def _compile_json_each(element: InValues, compiler: Any, **kw: Any) -> str:
    column = compiler.process(element.column, **kw)
    return f"{column} IN (SELECT value FROM json_each({compiler.process(element.values, **kw)}))"


def in_values(column: sa.SQLColumnExpression[Any], values: Iterable[Any]) -> sa.ColumnElement[bool]:
    """Return ``column IN values`` with the values sent as one bind parameter.

    A plain ``IN`` list uses one bind parameter per value, which hits the
    driver limit (32,766 on SQLite, 65,535 on PostgreSQL) and compiles a
    different statement for every list length. This sends the list as one
    parameter whatever its length, so the statement text stays the same.
    All forms are semi-joins, so duplicate values never duplicate rows.

    The dialect is read when the statement is compiled, so no dialect
    argument is needed. The compiled statement is cached whatever the values.

    Parameters
    ----------
    column : sqlalchemy.SQLColumnExpression
        Integer or text column to filter.
    values : collections.abc.Iterable
        Values to match. An empty iterable matches no rows.

    Returns
    -------
    sqlalchemy.ColumnElement[bool]
        Usable directly in a ``WHERE`` clause.
    """
    return InValues(column, values)


@dataclass(frozen=True)
class Page[RowT: tuple[Any, ...]]:
    """One window of an ordered result and the size of the whole result.

    Attributes
    ----------
    rows : list[sqlalchemy.Row]
        The rows of the window, in page order.
    total : int
        Rows in the whole result, not only the window.
    """

    rows: list[sa.Row[RowT]]
    total: int


def page[RowT: tuple[Any, ...]](
    session: so.Session | sa.Connection,
    stmt: sa.Select[RowT],
    *,
    order_by: Sequence[sa.ColumnElement[Any]],
    limit: int,
    offset: int,
) -> Page[RowT]:
    """Return one window of stmt in a fixed order, with the exact total.

    ``order_by`` replaces any ordering of stmt. Its last key must be unique
    across the rows of stmt, otherwise rows with equal keys can move between
    pages. The total counts stmt without ordering or window, in a second
    statement.

    Parameters
    ----------
    session : sqlalchemy.orm.Session or sqlalchemy.Connection
        Runs both statements.
    stmt : sqlalchemy.Select
        The unpaged statement. It is not modified.
    order_by : collections.abc.Sequence[sqlalchemy.ColumnElement]
        Sort keys of the page order, at least one.
    limit : int
        Maximum number of rows in the window, at least 1. A window near the
        end of the result holds fewer rows, and one past the end holds none.
    offset : int
        Rows skipped before the window, at least 0.

    Returns
    -------
    Page
        The rows of the window and the total.

    Raises
    ------
    ValueError
        If ``order_by`` is empty, ``limit`` is below 1 or ``offset`` is below 0.
    """
    if not order_by:
        raise ValueError("page needs at least one order_by key")
    if limit < 1:
        raise ValueError(f"limit must be at least 1, got {limit}")
    if offset < 0:
        raise ValueError(f"offset must be at least 0, got {offset}")
    unordered = stmt.order_by(None)
    total = session.execute(
        sa.select(sa.func.count()).select_from(unordered.subquery())
    ).scalar_one()
    window = unordered.order_by(*order_by).limit(limit).offset(offset)
    return Page(rows=list(session.execute(window).all()), total=total)

"""Index management commands for dropping and recreating ORM-defined secondary indexes."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Annotated, Any

import sqlalchemy as sa
import typer
from oa_configurator import (
    Dialect,
    ensure_schema,
    supports_schemas,
)
from sqlalchemy.engine.interfaces import ReflectedIndex

from omop_alchemy.cdm.base.indexing import (
    OMOP_CLUSTER_INDEX_INFO_KEY,
    IndexTier,
    include_optional_indexes,
    index_purpose,
    index_requirements,
    index_tier,
)

from ..backends import Backend, IndexUsage, backend_supports, resolve_backend
from ..config import MAINTENANCE_SCHEMA
from ._cli_utils import Status, dry_label, dry_status, omop_command
from .context import MaintenanceContext
from .tables import (
    MaintenanceTable,
    TableCategory,
    select_maintenance_tables,
    select_omop_tables,
)
from .ui import (
    console,
    render_index_listing,
    render_index_note,
    render_index_results,
    render_index_summary,
)


@dataclass(frozen=True)
class IndexTarget:
    """An ORM-defined index that currently exists in the target database."""

    table_name: str
    category: TableCategory
    schema_tag: str
    index_name: str
    column_names: tuple[str, ...]
    unique: bool
    clustered: bool
    tier: IndexTier = field(default=IndexTier.DEFAULT, kw_only=True)


@dataclass(frozen=True)
class IndexManagementResult(IndexTarget):
    """Outcome of creating or dropping one ORM-defined index, or clustering a table."""

    operation: str
    enable: bool
    status: Status
    detail: str


def _is_plain_index(reflected: Mapping[str, Any]) -> bool:
    """Determine whether a reflected index is a plain, safely-manageable index.

    A plain index has no expression components, no partial predicate, uses the
    default (btree) access method, and does not back a UNIQUE or PRIMARY KEY
    constraint. Only plain indexes are safe to treat as a faithful equivalent
    of an ORM-defined index, and safe to capture and restore: PostgreSQL
    refuses to DROP INDEX on a constraint-backed index, and partial, expression,
    or non-btree indexes can't be faithfully reconstructed from a plain column
    list alone.

    Parameters
    ----------
    reflected : Mapping[str, Any]
        A single index dict as returned by sqlalchemy.engine.Inspector.get_indexes().

    Returns
    -------
    bool
        True if the index is plain (a faithful, manageable equivalent), False otherwise.
    """
    column_names = reflected.get("column_names") or []
    if any(name is None for name in column_names):
        return False
    if reflected.get("expressions"):
        return False
    if reflected.get("duplicates_constraint"):
        return False
    dialect_options = reflected.get("dialect_options") or {}
    if _dialect_option(dialect_options, "where") is not None:
        return False
    return _dialect_option(dialect_options, "using") is None


def _dialect_option(dialect_options: Mapping[str, Any], suffix: str) -> Any | None:
    """Find a reflected index's dialect-specific option, regardless of dialect.

    SQLAlchemy always prefixes a reflected index's dialect-specific options
    with the dialect name, e.g. ``"postgresql_where"`` or ``"sqlite_where"``.
    Matching by suffix instead of a hardcoded dialect name means this works
    for any dialect, current or future, with no per-dialect registration
    needed.

    Parameters
    ----------
    dialect_options : Mapping[str, Any]
        A reflected index's ``dialect_options`` mapping.
    suffix : str
        The option name to look for, without its dialect prefix (e.g.
        ``"where"``, ``"using"``).

    Returns
    -------
    Any | None
        The matching option's value, or None if no dialect set it.
    """
    for key, value in dialect_options.items():
        # Not truthiness: a reflected WHERE predicate is a SQL clause, which has no boolean value.
        unset = value is None or value is False or (isinstance(value, str) and not value)
        if key.endswith(f"_{suffix}") and not unset:
            return value
    return None


def _find_equivalent_index(
    existing_indexes: Sequence[Mapping[str, Any]],
    column_names: tuple[str, ...],
    unique: bool | None,
) -> str | None:
    """Find the physical name of a plain existing index matching a column set.

    Parameters
    ----------
    existing_indexes : Sequence[Mapping[str, Any]]
        Reflected indexes for one table, as returned by Inspector.get_indexes().
    column_names : tuple[str, ...]
        Column names an ORM-defined index expects, in order. Matching is
        order-sensitive since composite index column order affects usability.
    unique : bool or None
        Uniqueness flag an ORM-defined index expects. None skips the
        uniqueness check entirely. Used when resolving a CLUSTER target,
        where uniqueness is irrelevant to whether an index can serve as the
        physical sort key (e.g. the official OHDSI CDM DDL always clusters
        on a plain, non-unique index even for tables whose ORM-declared
        cluster target is the primary key's own unique index).

    Returns
    -------
    str or None
        Physical name of the first plain existing index whose column_names
        tuple (and unique flag, unless unique is None) match, or None if no
        equivalent exists.
    """
    for reflected in existing_indexes:
        if not _is_plain_index(reflected):
            continue
        if tuple(reflected.get("column_names") or ()) != column_names:
            continue
        if unique is not None and bool(reflected.get("unique")) != unique:
            continue
        return str(reflected["name"])
    return None


def _find_equivalent_orm_index(
    existing_indexes: Sequence[Mapping[str, Any]], index: sa.Index
) -> str | None:
    """Find a plain existing index that can stand in for an ORM index.

    An ORM index with a partial predicate or a non-btree access method has no plain
    equivalent, since a btree index on the same columns serves different queries.
    """
    using = _dialect_option(index.dialect_kwargs, "using")
    is_plain = _dialect_option(index.dialect_kwargs, "where") is None and (
        using is None or str(using).lower() == "btree"
    )
    if not is_plain:
        return None
    return _find_equivalent_index(
        existing_indexes, tuple(column.name for column in index.columns), bool(index.unique)
    )


def _find_shape_conflict(
    existing_indexes: Sequence[Mapping[str, Any]],
    column_names: tuple[str, ...],
    unique: bool,
) -> Mapping[str, Any] | None:
    """Find a non-plain existing index covering the same columns.

    Like _find_equivalent_index but for a match that can't be safely treated
    as equivalent (expression, partial, non-btree, or constraint-backed). Used
    only to explain why such an index is left alone rather than captured.

    Parameters
    ----------
    existing_indexes : Sequence[Mapping[str, Any]]
        Reflected indexes for one table, as returned by Inspector.get_indexes().
    column_names : tuple[str, ...]
        Column names an ORM-defined index expects, in order.
    unique : bool
        Uniqueness flag an ORM-defined index expects.

    Returns
    -------
    Mapping[str, Any] or None
        The reflected index dict of the conflicting index, or None if no
        such index exists.
    """
    for reflected in existing_indexes:
        column_names_reflected = reflected.get("column_names") or []
        if any(name is None for name in column_names_reflected):
            continue
        if tuple(column_names_reflected) != column_names:
            continue
        if bool(reflected.get("unique")) != unique:
            continue
        if _is_plain_index(reflected):
            continue
        return reflected
    return None


def _describe_shape_conflict(reflected: Mapping[str, Any]) -> str:
    """Describe why a reflected index can't be safely captured or treated as equivalent.

    Parameters
    ----------
    reflected : Mapping[str, Any]
        A reflected index dict, as returned by _find_shape_conflict.

    Returns
    -------
    str
        Human-readable reason(s), comma-separated.
    """
    dialect_options = reflected.get("dialect_options") or {}
    reasons: list[str] = []
    if reflected.get("duplicates_constraint"):
        reasons.append("backs a UNIQUE/PRIMARY KEY constraint")
    if _dialect_option(dialect_options, "where") is not None:
        reasons.append("has a partial WHERE predicate")
    using = _dialect_option(dialect_options, "using")
    if using is not None:
        reasons.append(f"uses non-btree access method '{using}'")
    if not reasons:
        reasons.append("has an unsupported definition")
    return ", ".join(reasons)


def _expected_index_signature(index: sa.Index, backend: Backend) -> tuple[str, ...]:
    """Per-position signature for index: a plain column's name, or the
    normalized compiled SQL text of an expression (e.g. ``func.lower(...)``),
    matching how the database reflects a functional index back. Expression
    normalization is dialect-specific (e.g. Postgres's own catalog inserts
    casts as reflection noise), so it's delegated to backend.
    """
    signature = []
    for expr in index.expressions:
        if isinstance(expr, sa.Column):
            signature.append(expr.name)
        elif isinstance(expr, str):
            signature.append(backend.normalize_index_expression(expr))
        else:
            compiled = str(expr.compile(compile_kwargs={"literal_binds": True}))
            signature.append(backend.normalize_index_expression(compiled))
    return tuple(signature)


def _actual_index_signature(actual_index: ReflectedIndex, backend: Backend) -> tuple[str, ...]:
    """Per-position signature for a reflected index, matching
    :func:`_expected_index_signature`'s shape.

    ``expressions`` (when present) is fully positional, parallel to
    ``column_names``.
    """
    column_names = actual_index.get("column_names") or []
    if "expressions" not in actual_index:
        return tuple(name for name in column_names if name is not None)
    expressions = actual_index.get("expressions") or []
    return tuple(
        name if name is not None else backend.normalize_index_expression(expression)
        for name, expression in zip(column_names, expressions)
    )


@dataclass(frozen=True)
class IndexDifference:
    """One way a live index differs from its ORM definition.

    Attributes
    ----------
    label : str
        What differs, phrased to follow "Index ", such as ``columns differ``.
    expected : str
        The ORM value.
    actual : str
        The live value.
    """

    label: str
    expected: str
    actual: str


def _expected_dialect_option(index: sa.Index, dialect_name: str, option: str) -> Any | None:
    """A dialect-specific option set on an ORM index, or None when unset or unknown to the dialect."""
    try:
        value = index.dialect_options[dialect_name][option]
    except KeyError:
        return None
    return None if value is None or value is False else value


def _predicate_key(predicate: Any, backend: Backend) -> str | None:
    """Comparable form of a partial-index WHERE predicate, or None when there is none."""
    if predicate is None:
        return None
    text = (
        predicate
        if isinstance(predicate, str)
        else str(predicate.compile(compile_kwargs={"literal_binds": True}))
    )
    return backend.normalize_index_predicate(text)


def _index_differences(
    index: sa.Index,
    actual: ReflectedIndex,
    backend: Backend,
    dialect: sa.Dialect,
) -> list[IndexDifference]:
    """Compare a live index with its ORM definition.

    Compares the columns or expressions, uniqueness, access method and partial
    predicate.

    Parameters
    ----------
    index : sqlalchemy.Index
        The ORM index.
    actual : ReflectedIndex
        The live index of the same name, as reflected.
    backend : Backend
        Backend of the database holding *actual*.
    dialect : sqlalchemy.Dialect
        Dialect of the database holding *actual*.

    Returns
    -------
    list of IndexDifference
        Empty when the definitions match.
    """
    differences: list[IndexDifference] = []
    expected_signature = _expected_index_signature(index, backend)
    actual_signature = _actual_index_signature(actual, backend)
    if expected_signature != actual_signature:
        differences.append(
            IndexDifference(
                "columns differ", ", ".join(expected_signature), ", ".join(actual_signature)
            )
        )
    if bool(index.unique) != bool(actual.get("unique")):
        differences.append(
            IndexDifference(
                "uniqueness differs",
                "unique" if index.unique else "non-unique",
                "unique" if actual.get("unique") else "non-unique",
            )
        )
    actual_options = actual.get("dialect_options") or {}
    expected_method = str(_expected_dialect_option(index, dialect.name, "using") or "btree").lower()
    actual_method = str(_dialect_option(actual_options, "using") or "btree").lower()
    if expected_method != actual_method:
        differences.append(IndexDifference("access method differs", expected_method, actual_method))
    expected_where = _predicate_key(_expected_dialect_option(index, dialect.name, "where"), backend)
    actual_where = _predicate_key(_dialect_option(actual_options, "where"), backend)
    if expected_where != actual_where:
        differences.append(
            IndexDifference(
                "WHERE predicate differs", expected_where or "none", actual_where or "none"
            )
        )
    return differences


def _unmet_requirement(index: sa.Index, backend: Backend, connection: sa.Connection) -> str | None:
    """What an optional index needs that the database lacks, or None when it can be created."""
    requirements = index_requirements(index)
    if requirements.dialects and connection.dialect.name not in requirements.dialects:
        return f"dialect {' or '.join(requirements.dialects)}"
    if requirements.extension and not backend.extension_installed(
        connection, requirements.extension
    ):
        return f"extension {requirements.extension}"
    return None


@dataclass(frozen=True)
class IndexSelection:
    """Which ORM indexes a command acts on.

    Attributes
    ----------
    tiers : frozenset of IndexTier
        Tiers selected when no names are given.
    names : frozenset of str
        ORM index names. When given they select exactly those indexes, in any tier.
    """

    tiers: frozenset[IndexTier] = frozenset({IndexTier.DEFAULT})
    names: frozenset[str] = frozenset()

    def selects(self, index: sa.Index) -> bool:
        """Whether *index* is selected."""
        if self.names:
            return str(index.name) in self.names
        return index_tier(index) in self.tiers

    @property
    def covers_default_tier(self) -> bool:
        """Whether the selection is the whole default tier, which includes table clustering."""
        return not self.names and IndexTier.DEFAULT in self.tiers


class UnknownIndexError(RuntimeError):
    """Raised when a requested index name is not defined by the ORM."""


def _check_selection_names(selection: IndexSelection, tables: list[MaintenanceTable]) -> None:
    """Raise UnknownIndexError for any selected name that no selected table defines."""
    known = {str(index.name) for table in tables for index in table.table.indexes}
    unknown = sorted(selection.names - known)
    if unknown:
        raise UnknownIndexError(
            f"Unknown index name(s): {', '.join(unknown)}. Run 'omop-alchemy indexes list' to see them."
        )


# ── Foreign index capture/restore bookkeeping ───────────────────────────────────

_DROPPED_INDEXES_TABLE_NAME = "dropped_indexes"
_DROPPED_INDEXES_UNIQUE_CONSTRAINT_NAME = "uq_dropped_indexes_table_columns"


def _schema_key(db_schema: str | None) -> str:
    """Normalize db_schema to a non-null string for use in the bookkeeping table.

    SQL UNIQUE constraints treat every NULL as distinct from every other NULL,
    so a nullable db_schema column would silently defeat uniqueness whenever
    db_schema is None (SQLite always, and PostgreSQL whenever no explicit
    schema is configured). As a result, two captures for the same table/column-set
    could both succeed instead of the second being rejected.

    Parameters
    ----------
    db_schema : str or None
        Schema name, or None for "no explicit schema".

    Returns
    -------
    str
        db_schema unchanged, or "" when db_schema is None.
    """
    return db_schema or ""


def get_bookkeeping_schema(connection: sa.Connection | sa.Engine) -> str | None:
    """Return the reserved schema name for the dropped-index bookkeeping table.

    Parameters
    ----------
    connection : sqlalchemy.Connection or sqlalchemy.Engine
        The connection or engine the bookkeeping table would be created on.

    Returns
    -------
    str or None
        MAINTENANCE_SCHEMA on a dialect with a genuine multi-schema concept
        (like PostgreSQL), or None on one that doesn't (like SQLite).
    """
    if supports_schemas(connection):
        return MAINTENANCE_SCHEMA
    return None


def _dropped_indexes_table(bookkeeping_schema: str | None) -> sa.Table:
    """Build the dropped-index bookkeeping table definition.

    disable drops indexes to speed up bulk loads. If the only index covering
    an ORM-defined column set is a foreign (non-OMOP_Alchemy) index, e.g. one
    created by the official OHDSI CDM DDL script, dropping it still gives the
    bulk-load speed benefit, but its definition must be captured somewhere that
    survives across separate CLI invocations, since disable and enable are
    documented as usable as two separate commands, not just paired within a
    single process. This table records that definition in a reserved schema
    before the foreign index is dropped, so a later enable call can recreate
    it under its original name. db_schema is part of the row identity so two
    same-named tables in different schemas of one database never collide.

    Parameters
    ----------
    bookkeeping_schema : str or None
        Schema to qualify the table with, from get_bookkeeping_schema().

    Returns
    -------
    sqlalchemy.Table
        The (unbound) table definition. Not yet created in the database.
    """
    metadata = sa.MetaData()
    return sa.Table(
        _DROPPED_INDEXES_TABLE_NAME,
        metadata,
        sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
        sa.Column("table_name", sa.String(128), nullable=False),
        sa.Column("db_schema", sa.String(128), nullable=False),
        sa.Column("index_name", sa.String(128), nullable=False),
        sa.Column("column_names_json", sa.Text, nullable=False),
        sa.Column("is_unique", sa.Boolean, nullable=False, server_default=sa.false()),
        sa.Column("captured_at", sa.DateTime, server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint(
            "table_name",
            "db_schema",
            "column_names_json",
            "is_unique",
            name=_DROPPED_INDEXES_UNIQUE_CONSTRAINT_NAME,
        ),
        schema=bookkeeping_schema,
    )


def _insert_ignoring_conflict(
    connection: sa.Connection,
    table: sa.Table,
    values: Mapping[str, Any],
    *,
    index_elements: Sequence[str],
) -> bool:
    """INSERT values into table, doing nothing on a unique-constraint conflict.

    Dialect-dispatched ON CONFLICT DO NOTHING, atomic and with no race window.
    This needs no SAVEPOINT on any dialect.

    Parameters
    ----------
    connection : sqlalchemy.Connection
    table : sqlalchemy.Table
    values : Mapping[str, Any]
        Column values for the row to insert.
    index_elements : Sequence[str]
        Column names identifying the unique constraint to ignore conflicts on.

    Returns
    -------
    bool
        True if a row was actually inserted, False if it conflicted and was
        skipped.

    Notes
    -----
    - An explicit RETURNING clause is used to check whether a row was inserted.
    """
    dialect = connection.dialect.name
    if dialect == Dialect.POSTGRESQL:
        from sqlalchemy.dialects.postgresql import insert as dialect_insert
    elif dialect == Dialect.SQLITE:
        from sqlalchemy.dialects.sqlite import insert as dialect_insert
    elif dialect == Dialect.DUCKDB:
        from duckdb_sqlalchemy import insert as dialect_insert
    else:
        raise ValueError(f"No ON CONFLICT DO NOTHING support registered for dialect {dialect!r}.")

    pk_column = next(iter(table.primary_key.columns))
    stmt = (
        dialect_insert(table)
        .values(**values)
        .on_conflict_do_nothing(index_elements=index_elements)
        .returning(pk_column)
    )
    result = connection.execute(stmt)
    return result.first() is not None


def _record_captured_index(
    connection: sa.Connection,
    *,
    table_name: str,
    db_schema: str | None,
    index_name: str,
    column_names: tuple[str, ...],
    unique: bool,
) -> bool:
    """Capture a foreign index's definition into the bookkeeping table before dropping it.

    Returns False, recording nothing, if this table/schema/column-set already
    has a pending capture awaiting restore, e.g. a second disable run,
    without an intervening enable, that finds a different foreign index than
    the one already captured. The bookkeeping table's unique constraint only
    allows one pending capture per table/schema/column-set/uniqueness, since
    only one original name could ever be restored to that slot; the caller
    must leave the second index in place rather than dropping something it can
    no longer track.

    Parameters
    ----------
    connection : sqlalchemy.Connection
        Open connection/transaction the capture is recorded on.
    table_name : str
        Name of the table the foreign index belongs to.
    db_schema : str or None
        Schema the target table lives in, so captures from different schemas
        of a same-named table never collide.
    index_name : str
        Original physical name of the foreign index being captured.
    column_names : tuple[str, ...]
        Column names the foreign index covers, in order.
    unique : bool
        Uniqueness flag of the foreign index.

    Returns
    -------
    bool
        True if the capture was recorded, False if a pending capture already
        existed for this table/schema/column-set/uniqueness.
    """
    bookkeeping_schema = get_bookkeeping_schema(connection)
    ensure_schema(connection, bookkeeping_schema)
    bookkeeping_table = _dropped_indexes_table(bookkeeping_schema)
    bookkeeping_table.create(bind=connection, checkfirst=True)

    return _insert_ignoring_conflict(
        connection,
        bookkeeping_table,
        {
            "table_name": table_name,
            "db_schema": _schema_key(db_schema),
            "index_name": index_name,
            "column_names_json": json.dumps(list(column_names)),
            "is_unique": unique,
        },
        index_elements=["table_name", "db_schema", "column_names_json", "is_unique"],
    )


def _peek_captured_index(
    connection: sa.Connection,
    *,
    table_name: str,
    db_schema: str | None,
    column_names: tuple[str, ...],
    unique: bool,
) -> tuple[str | None, sa.Table | None, sa.Row | None]:
    """Look up a pending capture's original index name without restoring or deleting it.

    Read-only counterpart to _restore_captured_index, used to preview what a
    live run would do (a restore, or a capture-conflict) without mutating the
    bookkeeping table.

    Parameters
    ----------
    connection : sqlalchemy.Connection
        Open connection the lookup is performed on.
    table_name : str
        Name of the table the index belongs to.
    db_schema : str or None
        Schema the target table lives in.
    column_names : tuple[str, ...]
        Column names the captured index covers, in order.
    unique : bool
        Uniqueness flag of the captured index.

    Returns
    -------
    restored_index_name : str or None
        The captured index's original physical name, or None if nothing is
        captured for this table/schema/column-set/uniqueness.
    bookkeeping_table : sqlalchemy.Table or None
        The bookkeeping table definition, for use in a later restore or
        delete. None if the bookkeeping table doesn't exist yet.
    row : sqlalchemy.Row or None
        The matched bookkeeping row, for use in a later delete by id. None if
        nothing is captured for this table/schema/column-set/uniqueness.
    """
    bookkeeping_schema = get_bookkeeping_schema(connection)
    inspector = sa.inspect(connection)
    if not inspector.has_table(_DROPPED_INDEXES_TABLE_NAME, schema=bookkeeping_schema):
        return None, None, None

    bookkeeping_table = _dropped_indexes_table(bookkeeping_schema)
    column_names_json = json.dumps(list(column_names))
    row = connection.execute(
        sa.select(bookkeeping_table.c.id, bookkeeping_table.c.index_name).where(
            bookkeeping_table.c.table_name == table_name,
            bookkeeping_table.c.db_schema == _schema_key(db_schema),
            bookkeeping_table.c.column_names_json == column_names_json,
            bookkeeping_table.c.is_unique == unique,
        )
    ).one_or_none()
    return str(row.index_name) if row is not None else None, bookkeeping_table, row


def _restore_captured_index(
    connection: sa.Connection,
    *,
    table_name: str,
    db_schema: str | None,
    schema_tag: str,
    column_names: tuple[str, ...],
    unique: bool,
) -> str | None:
    """Recreate a previously captured foreign index under its original name.

    Removes the corresponding bookkeeping row on success.

    Parameters
    ----------
    connection : sqlalchemy.Connection
        Open connection/transaction the index is created on.
    table_name : str
        Name of the table to recreate the index on.
    db_schema : str or None
        Schema the target table lives in.
    schema_tag : str
        schema_translate_map tag db_schema resolves from, for the native
        per-backend index_exists() check (see Notes).
    column_names : tuple[str, ...]
        Column names the restored index should cover, in order.
    unique : bool
        Uniqueness flag the restored index should have.

    Returns
    -------
    str or None
        The restored physical index name, or None if nothing was captured
        for this table/schema/column-set, or if it was already recreated by
        someone else in the meantime (see Notes).

    Notes
    -----
    If the captured index was already recreated out-of-band (e.g. a concurrent
    enable invocation, or a manually restored backup), an explicit existence
    check beforehand treats that as a no-op restore.
    """
    restored_index_name, bookkeeping_table, row = _peek_captured_index(
        connection=connection,
        table_name=table_name,
        db_schema=db_schema,
        column_names=column_names,
        unique=unique,
    )
    if restored_index_name is None or bookkeeping_table is None or row is None:
        return None

    # A lightweight, untyped Table (no autoload_with reflection) is sufficient:
    # CREATE INDEX DDL only needs column names, not real types, PKs, FKs, or
    # constraints. Reflecting the whole table would cost several extra
    # catalog round-trips to fetch metadata this function never uses.
    lightweight_table = sa.Table(
        table_name,
        sa.MetaData(),
        *(sa.Column(name) for name in column_names),
        schema=db_schema,
    )
    restored_index = sa.Index(
        restored_index_name, *[lightweight_table.c[name] for name in column_names], unique=unique
    )
    already_exists = resolve_backend(connection).index_exists(
        connection, restored_index_name, schema_tag=schema_tag
    )
    if not already_exists:
        restored_index.create(bind=connection)
    connection.execute(bookkeeping_table.delete().where(bookkeeping_table.c.id == row.id))
    return restored_index_name


def _schema_metadata_indexes(
    tables: list[MaintenanceTable],
) -> dict[tuple[str, str], sa.Index]:
    """Return a (table_name, index_name) -> Index mapping from ORM metadata.

    Index name/columns don't depend on which schema a table is tagged with,
    so this reads straight off each table's own ORM metadata.
    """
    indexes: dict[tuple[str, str], sa.Index] = {}
    for table in tables:
        for index in table.table.indexes:
            indexes[(table.table_name, str(index.name))] = index
    return indexes


def _cluster_target_name(table: MaintenanceTable) -> str | None:
    """Return the name of the ORM-designated cluster index for a table, or None if no cluster target is defined."""
    cluster_indexes = [
        str(index.name)
        for index in table.table.indexes
        if index.info.get(OMOP_CLUSTER_INDEX_INFO_KEY) is True
    ]
    if cluster_indexes:
        return cluster_indexes[0]

    cluster_name = table.table.info.get(OMOP_CLUSTER_INDEX_INFO_KEY)
    if isinstance(cluster_name, str):
        return cluster_name

    return None


def _cluster_column_names(
    table: MaintenanceTable,
    cluster_index_name: str,
) -> tuple[str, ...]:
    """Return the column names of the named cluster index. Falls back to the primary key if the index is not found."""
    for index in table.table.indexes:
        if str(index.name) == cluster_index_name:
            return tuple(column.name for column in index.columns)
    return table.primary_key_names


def _resolve_physical_cluster_name(
    existing_indexes: Sequence[Mapping[str, Any]],
    cluster_index_name: str,
    cluster_columns: tuple[str, ...],
) -> str:
    """Resolve the physical name of a table's cluster-target index.

    The ORM-designated cluster index may not physically exist under its own
    name if the database was pre-indexed by an external script (e.g. the
    OHDSI CDM DDL script), so this falls back to whichever plain index
    actually covers the same columns. Shared by the standalone indexes
    cluster command and _manage_indexes()'s cluster step (for the
    primary-key-based cluster target case, which _manage_indexes() otherwise
    resolves more precisely via its own per-run physical_index_names tracking
    -- see the comment at its call site).

    Notes
    -----
    Equivalence ignores uniqueness: CLUSTER only needs an index to sort the
    table's physical storage by, and a foreign index doesn't need to be
    unique to serve that role. The official OHDSI CDM DDL always clusters on
    a plain, non-unique index even for tables whose ORM-declared cluster
    target is the primary key's own unique index (e.g. `idx_person_id`,
    non-unique, vs. our own `pk_person`), so requiring a uniqueness match
    here would fail to recognize exactly the databases this exists to support.

    Parameters
    ----------
    existing_indexes : Sequence[Mapping[str, Any]]
        Reflected indexes for the table, as returned by Inspector.get_indexes().
    cluster_index_name : str
        The ORM's own name for the cluster-target index.
    cluster_columns : tuple[str, ...]
        Column names the cluster-target index covers, in order.

    Returns
    -------
    str
        cluster_index_name if it physically exists under that name, otherwise
        the physical name of a plain equivalent index if one is found,
        otherwise cluster_index_name unchanged.
    """
    existing_names = {index["name"] for index in existing_indexes}
    if cluster_index_name in existing_names:
        return cluster_index_name
    equivalent_name = _find_equivalent_index(existing_indexes, cluster_columns, None)
    return equivalent_name if equivalent_name is not None else cluster_index_name


def collect_index_targets(
    context: MaintenanceContext,
    *,
    vocabulary_included: bool = False,
) -> list[IndexTarget]:
    """List ORM-defined indexes that currently exist, each read on its table's own engine."""
    selected_tables = select_omop_tables(vocabulary_included=vocabulary_included)

    targets: list[IndexTarget] = []
    for table_target in context.targets(selected_tables):
        if not table_target.exists():
            continue
        table = table_target.table
        existing_indexes = sa.inspect(table_target.bind).get_indexes(
            table.table_name, schema=table_target.physical_schema
        )
        existing_index_names = {index["name"] for index in existing_indexes}

        for metadata_index in sorted(table.table.indexes, key=lambda idx: idx.name or ""):
            column_names = tuple(column.name for column in metadata_index.columns)
            unique = bool(metadata_index.unique)
            if metadata_index.name in existing_index_names:
                physical_name = str(metadata_index.name)
            else:
                equivalent_name = _find_equivalent_orm_index(existing_indexes, metadata_index)
                if equivalent_name is None:
                    continue
                physical_name = equivalent_name

            targets.append(
                IndexTarget(
                    table_name=table.table_name,
                    category=table.category,
                    schema_tag=table.schema_tag,
                    index_name=physical_name,
                    column_names=column_names,
                    unique=unique,
                    clustered=metadata_index.info.get(OMOP_CLUSTER_INDEX_INFO_KEY) is True,
                    tier=index_tier(metadata_index),
                )
            )

    return targets


@dataclass(frozen=True)
class IndexListing:
    """One ORM-defined index and its state in the target database.

    Attributes
    ----------
    index_name : str
        The ORM name of the index.
    physical_name : str or None
        The name of the live index, which differs from *index_name* for an equivalent
        foreign index. None when no index exists.
    status : Status
        ``MATCHED`` for a live index with the ORM definition, ``MISMATCH`` for one with a
        different definition, ``RENAMED`` for an equivalent index under another name,
        ``MISSING`` for an absent default index and ``OPTIONAL`` for an absent optional one.
    usage : IndexUsage
        Size and scan count of the live index. Empty when absent or not reported.
    requirements : str
        What the index needs, with "(unavailable)" when the database lacks it. ``-`` for none.
    purpose : str or None
        What an optional index is for.
    """

    table_name: str
    category: TableCategory
    schema_tag: str
    index_name: str
    physical_name: str | None
    column_names: tuple[str, ...]
    unique: bool
    tier: IndexTier
    status: Status
    usage: IndexUsage
    requirements: str
    purpose: str | None


def _requirements_text(index: sa.Index, backend: Backend, connection: sa.Connection) -> str:
    """Display form of an index's requirements, flagged when the database lacks them."""
    requirements = index_requirements(index)
    parts = [*requirements.dialects]
    if requirements.extension:
        parts.append(f"extension {requirements.extension}")
    if not parts:
        return "-"
    unavailable = _unmet_requirement(index, backend, connection) is not None
    return f"{', '.join(parts)}{' (unavailable)' if unavailable else ''}"


def collect_index_listing(
    context: MaintenanceContext,
    *,
    vocabulary_included: bool = False,
    selection: IndexSelection | None = None,
) -> list[IndexListing]:
    """List the selected ORM-defined indexes of every existing table with their live state.

    Parameters
    ----------
    context : MaintenanceContext
        Each table is read on its own engine.
    vocabulary_included : bool
        Whether vocabulary tables are included.
    selection : IndexSelection or None
        Which indexes to list. Defaults to every tier.
    """
    selection = selection or IndexSelection(tiers=frozenset(IndexTier))
    selected_tables = select_omop_tables(vocabulary_included=vocabulary_included)
    _check_selection_names(selection, selected_tables)

    listings: list[IndexListing] = []
    for table_target in context.targets(selected_tables):
        if not table_target.exists():
            continue
        table = table_target.table
        backend = resolve_backend(table_target.bind)
        existing_indexes = sa.inspect(table_target.bind).get_indexes(
            table.table_name, schema=table_target.physical_schema
        )
        existing_by_name = {index["name"]: index for index in existing_indexes}

        with table_target.bind.connect() as connection:
            for index in sorted(table.table.indexes, key=lambda idx: idx.name or ""):
                if not selection.selects(index):
                    continue
                index_name = str(index.name)
                column_names = tuple(column.name for column in index.columns)
                unique = bool(index.unique)
                physical_name: str | None = None
                if index_name in existing_by_name:
                    physical_name = index_name
                    differs = _index_differences(
                        index, existing_by_name[index_name], backend, connection.dialect
                    )
                    status = Status.MISMATCH if differs else Status.MATCHED
                else:
                    physical_name = _find_equivalent_orm_index(existing_indexes, index)
                    if physical_name is not None:
                        status = Status.RENAMED
                    elif index_tier(index) is IndexTier.OPTIONAL:
                        status = Status.OPTIONAL
                    else:
                        status = Status.MISSING
                listings.append(
                    IndexListing(
                        table_name=table.table_name,
                        category=table.category,
                        schema_tag=table.schema_tag,
                        index_name=index_name,
                        physical_name=physical_name,
                        column_names=column_names,
                        unique=unique,
                        tier=index_tier(index),
                        status=status,
                        usage=(
                            backend.index_usage(
                                connection, physical_name, schema_tag=table.schema_tag
                            )
                            if physical_name is not None
                            else IndexUsage()
                        ),
                        requirements=_requirements_text(index, backend, connection),
                        purpose=index_purpose(index),
                    )
                )
    return listings


@dataclass(frozen=True)
class _IndexOutcome:
    """Resolved outcome of processing one ORM-defined index in _manage_indexes().

    Built directly at the point each outcome is determined, in the live-run
    or dry-run branch -- there is exactly one place that decides status,
    detail, and physical_name for a given case, not a separate translation
    step that could fall out of sync with the branch that determined it.

    Parameters
    ----------
    status : Status
        The status to report for this index.
    detail : str
        Human-readable detail text to report for this index.
    physical_name : str
        The physical index name to report. The ORM's own index_name unless a
        foreign name was captured, restored, or found equivalent.
    """

    status: Status
    detail: str
    physical_name: str


def _manage_indexes(
    context: MaintenanceContext,
    *,
    enable: bool,
    vocabulary_included: bool = False,
    vocabulary_only: bool = False,
    dry_run: bool = False,
    cluster: bool = True,
    selection: IndexSelection | None = None,
    replace: bool = False,
) -> list[IndexManagementResult]:
    """Create or drop the selected ORM-defined indexes. CLUSTERs tables when enabling the default tier and cluster=True.

    Parameters
    ----------
    selection : IndexSelection
        Which indexes to act on. Defaults to the default tier.
    replace : bool
        When enabling, drop and recreate an index whose live definition differs from the ORM.

    Notes
    -----
    - No provenance guard as the engines were just built in `omop_command`. There is no
    possibility of schema drift between their creation and this command's execution.
    - Optional indexes are created only when selected, and are blocked with a reason when the
      database lacks a required dialect or extension.
    """
    selected_tables = (
        select_maintenance_tables(categories=(TableCategory.VOCABULARY,))
        if vocabulary_only
        else select_omop_tables(vocabulary_included=vocabulary_included)
    )
    selection = selection or IndexSelection()
    _check_selection_names(selection, selected_tables)
    metadata_indexes = _schema_metadata_indexes(selected_tables)
    backends_by_engine = {candidate: resolve_backend(candidate) for candidate in context.engines}
    clustering_supported = any(
        backend_supports(candidate_backend, "cluster_table")
        for candidate_backend in backends_by_engine.values()
    )

    results: list[IndexManagementResult] = []

    for target in context.targets(selected_tables):
        if not target.exists():
            continue
        table = target.table
        table_engine = target.bind
        backend = backends_by_engine[table_engine]
        db_schema = target.physical_schema
        inspector = sa.inspect(table_engine)

        existing_indexes = inspector.get_indexes(table.table_name, schema=db_schema)
        existing_by_name = {index["name"]: index for index in existing_indexes}
        existing_index_names = set(existing_by_name)

        created_any = False
        clustered_now = False
        physical_index_names: dict[str, str] = {}

        for metadata_index in sorted(table.table.indexes, key=lambda idx: idx.name or ""):
            if not selection.selects(metadata_index):
                continue
            index_name = str(metadata_index.name)
            column_names = tuple(column.name for column in metadata_index.columns)
            unique = bool(metadata_index.unique)
            exists = index_name in existing_index_names
            differences = (
                _index_differences(
                    metadata_index, existing_by_name[index_name], backend, table_engine.dialect
                )
                if enable and replace and exists
                else []
            )
            should_apply = (not enable) or (enable and not exists) or bool(differences)

            if not should_apply:
                physical_index_names[index_name] = index_name
                continue

            schema_index = metadata_indexes[(table.table_name, index_name)]
            # Plain create/drop succeeding is the common case for both live and
            # dry runs, so it's the default outcome; every branch below only
            # overrides it for a foreign-index or already-in-place case.
            outcome = _IndexOutcome(
                status=dry_status(dry_run),
                detail=dry_label(
                    dry_run,
                    planned="metadata-defined index would be dropped"
                    if not enable
                    else "metadata-defined index would be created",
                    applied="metadata-defined index dropped"
                    if not enable
                    else "metadata-defined index created",
                ),
                physical_name=index_name,
            )

            # Each index gets its own connection: a transaction when actually
            # mutating (not dry_run, so WAL is committed and checkpointable
            # before the next index build begins), a plain read-only
            # connection when only previewing.
            connection_factory = table_engine.begin if not dry_run else table_engine.connect
            with connection_factory() as connection:
                unmet = (
                    _unmet_requirement(schema_index, backend, connection)
                    if enable and not exists
                    else None
                )
                if unmet is not None:
                    outcome = _IndexOutcome(
                        status=Status.BLOCKED,
                        detail=f"optional index needs {unmet}; not created",
                        physical_name=index_name,
                    )
                elif differences:
                    summary = ", ".join(difference.label for difference in differences)
                    if not dry_run:
                        backend.drop_index_if_exists(
                            connection, index_name, schema_tag=table.schema_tag
                        )
                        include_optional_indexes(connection)
                        schema_index.create(bind=connection)
                        created_any = True
                    outcome = _IndexOutcome(
                        status=dry_status(dry_run),
                        detail=dry_label(
                            dry_run,
                            planned=f"index would be rebuilt: {summary}",
                            applied=f"index rebuilt: {summary}",
                        ),
                        physical_name=index_name,
                    )
                elif not enable:
                    if not dry_run:
                        existed_before_drop = backend.index_exists(
                            connection, index_name, schema_tag=table.schema_tag
                        )
                    else:
                        existed_before_drop = exists
                    if not existed_before_drop:
                        # Index under a different naming scheme than ours
                        equivalent_name = _find_equivalent_orm_index(
                            existing_indexes, metadata_index
                        )
                        if equivalent_name is not None:
                            if not dry_run:
                                captured = _record_captured_index(
                                    connection,
                                    table_name=table.table_name,
                                    db_schema=db_schema,
                                    index_name=equivalent_name,
                                    column_names=column_names,
                                    unique=unique,
                                )
                            else:
                                pending_capture, _, _ = _peek_captured_index(
                                    connection,
                                    table_name=table.table_name,
                                    db_schema=db_schema,
                                    column_names=column_names,
                                    unique=unique,
                                )
                                captured = pending_capture is None
                            if captured:
                                if not dry_run:
                                    backend.drop_index_if_exists(
                                        connection, equivalent_name, schema_tag=table.schema_tag
                                    )
                                outcome = _IndexOutcome(
                                    status=dry_status(dry_run, Status.CAPTURED),
                                    detail=dry_label(
                                        dry_run,
                                        planned=f"foreign index '{equivalent_name}' would be captured and dropped for bulk load",
                                        applied=f"foreign index '{equivalent_name}' captured and dropped for bulk load",
                                    ),
                                    physical_name=equivalent_name,
                                )
                            else:
                                # A different foreign index for this table/column-set is
                                # already captured and awaiting restore. Leave this one
                                # in place rather than dropping something we can no
                                # longer track.
                                outcome = _IndexOutcome(
                                    status=Status.WARNING,
                                    detail=dry_label(
                                        dry_run,
                                        planned=(
                                            f"foreign index '{equivalent_name}' would be left in place: a different "
                                            "foreign index for this table/column-set is already captured and "
                                            "awaiting restore"
                                        ),
                                        applied=(
                                            f"foreign index '{equivalent_name}' left in place: a different "
                                            "foreign index for this table/column-set is already captured and "
                                            "awaiting restore"
                                        ),
                                    ),
                                    physical_name=equivalent_name,
                                )
                        else:
                            conflict = _find_shape_conflict(existing_indexes, column_names, unique)
                            if conflict is not None:
                                conflict_name = str(conflict["name"])
                                outcome = _IndexOutcome(
                                    status=Status.WARNING,
                                    detail=dry_label(
                                        dry_run,
                                        planned=f"foreign index '{conflict_name}' {_describe_shape_conflict(conflict)}; would be left in place",
                                        applied=f"foreign index '{conflict_name}' {_describe_shape_conflict(conflict)}; left in place",
                                    ),
                                    physical_name=conflict_name,
                                )
                            else:
                                outcome = _IndexOutcome(
                                    status=Status.SKIPPED,
                                    detail="metadata-defined index already absent (skipped)",
                                    physical_name=index_name,
                                )
                    elif not dry_run:
                        backend.drop_index_if_exists(
                            connection, index_name, schema_tag=table.schema_tag
                        )
                        # outcome stays default: applied / "metadata-defined index dropped"
                    # dry-run, existed_before_drop True: outcome stays default ("would be dropped")
                else:
                    if not dry_run:
                        restored_name = _restore_captured_index(
                            connection,
                            table_name=table.table_name,
                            db_schema=db_schema,
                            schema_tag=table.schema_tag,
                            column_names=column_names,
                            unique=unique,
                        )
                    else:
                        restored_name, _, _ = _peek_captured_index(
                            connection,
                            table_name=table.table_name,
                            db_schema=db_schema,
                            column_names=column_names,
                            unique=unique,
                        )
                    if restored_name is not None:
                        if not dry_run:
                            created_any = True
                        outcome = _IndexOutcome(
                            status=dry_status(dry_run, Status.RESTORED),
                            detail=dry_label(
                                dry_run,
                                planned=f"foreign index '{restored_name}' would be restored from bulk-load capture",
                                applied=f"foreign index '{restored_name}' restored from bulk-load capture",
                            ),
                            physical_name=restored_name,
                        )
                    else:
                        equivalent_name = _find_equivalent_orm_index(
                            existing_indexes, metadata_index
                        )
                        if equivalent_name is not None:
                            outcome = _IndexOutcome(
                                status=Status.SKIPPED,
                                detail=dry_label(
                                    dry_run,
                                    planned=f"equivalent foreign index '{equivalent_name}' already provides this coverage (would skip creation)",
                                    applied=f"equivalent foreign index '{equivalent_name}' already provides this coverage (skipped)",
                                ),
                                physical_name=equivalent_name,
                            )
                        elif not dry_run:
                            # Fresh check as a concurrent session could have
                            # create this index in the meantime.
                            already_exists = backend.index_exists(
                                connection, index_name, schema_tag=table.schema_tag
                            )
                            if already_exists:
                                outcome = _IndexOutcome(
                                    status=Status.SKIPPED,
                                    detail="metadata-defined index already exists (skipped)",
                                    physical_name=index_name,
                                )
                            else:
                                include_optional_indexes(connection)
                                schema_index.create(bind=connection)
                                created_any = True
                                # outcome stays default: applied / "metadata-defined index created"
                        # dry-run, no restore, no equivalent: outcome stays default ("would be created")

            physical_name = outcome.physical_name
            physical_index_names[index_name] = physical_name
            results.append(
                IndexManagementResult(
                    operation="index",
                    table_name=table.table_name,
                    category=table.category,
                    schema_tag=table.schema_tag,
                    index_name=physical_name,
                    column_names=column_names,
                    unique=unique,
                    clustered=metadata_index.info.get(OMOP_CLUSTER_INDEX_INFO_KEY) is True,
                    tier=index_tier(metadata_index),
                    enable=enable,
                    status=outcome.status,
                    detail=outcome.detail,
                )
            )

        # Clustering for perfomance is a separate operation from index creation
        if enable and selection.covers_default_tier:
            cluster_index_name = _cluster_target_name(table)
            if cluster_index_name is not None:
                cluster_columns = _cluster_column_names(table, cluster_index_name)
                if cluster_index_name in physical_index_names:
                    # Resolved authoritatively from what actually happened in this
                    # run's per-index loop (own name, captured, restored, or a
                    # skip-equivalent) -- more precise than re-deriving from the
                    # now-stale existing_indexes snapshot, since e.g. a
                    # just-restored index wouldn't appear in it.
                    physical_cluster_name = physical_index_names[cluster_index_name]
                else:
                    # Primary-key-based cluster target: never entered the per-index
                    # loop, so resolve it the same way the standalone `indexes
                    # cluster` command does.
                    physical_cluster_name = _resolve_physical_cluster_name(
                        existing_indexes,
                        cluster_index_name,
                        cluster_columns,
                    )
                if not clustering_supported or not cluster:
                    results.append(
                        IndexManagementResult(
                            operation="cluster",
                            table_name=table.table_name,
                            category=table.category,
                            schema_tag=table.schema_tag,
                            index_name=physical_cluster_name,
                            column_names=cluster_columns,
                            unique=False,
                            clustered=True,
                            tier=IndexTier.DEFAULT,
                            enable=enable,
                            status=Status.SKIPPED,
                            detail=(
                                f"cluster metadata present but unsupported on {backend.name}"
                                if not clustering_supported
                                else "clustering skipped (run 'indexes cluster' to apply)"
                            ),
                        )
                    )
                else:
                    if not dry_run:
                        with table_engine.begin() as connection:
                            backend.cluster_table(
                                connection,
                                table.table_name,
                                physical_cluster_name,
                                schema_tag=table.schema_tag,
                            )
                        clustered_now = True

                    results.append(
                        IndexManagementResult(
                            operation="cluster",
                            table_name=table.table_name,
                            category=table.category,
                            schema_tag=table.schema_tag,
                            index_name=physical_cluster_name,
                            column_names=cluster_columns,
                            unique=False,
                            clustered=True,
                            tier=IndexTier.DEFAULT,
                            enable=enable,
                            status=dry_status(dry_run),
                            detail=dry_label(
                                dry_run,
                                "table would be clustered using ORM-defined metadata",
                                "table clustered using ORM-defined metadata",
                            ),
                        )
                    )

        if not dry_run and (created_any or clustered_now):
            with table_engine.connect() as connection:
                backend.analyze_table(connection, table.table_name, schema_tag=table.schema_tag)
                connection.commit()

    return results


app = typer.Typer(
    help="Manage ORM-defined secondary indexes.",
    rich_markup_mode="rich",
)

_TierOption = Annotated[
    list[IndexTier] | None,
    typer.Option(
        "--tier",
        help="Index tier to act on. Repeat to select several. Ignored when --name is given.",
    ),
]
_NameOption = Annotated[
    list[str] | None,
    typer.Option(
        "--name",
        help="ORM index name to act on, in any tier. Repeat to select several.",
    ),
]


def _selection(
    tiers: list[IndexTier] | None, names: list[str] | None, *, default: frozenset[IndexTier]
) -> IndexSelection:
    """The selection a command's ``--tier`` and ``--name`` options describe."""
    return IndexSelection(
        tiers=frozenset(tiers) if tiers else default, names=frozenset(names or ())
    )


@app.command("disable")
@omop_command("indexes disable", dry_run=True)
def disable_indexes_command(
    conn: MaintenanceContext,
    vocabulary_included: Annotated[
        bool,
        typer.Option("--vocab/--no-vocab", help="Include OMOP vocabulary tables in the selection."),
    ] = False,
    tiers: _TierOption = None,
    names: _NameOption = None,
    dry_run: bool = False,
) -> None:
    """Drop ORM-defined secondary indexes from the target database. Useful before bulk data loads.

    Drops the default tier unless --tier or --name says otherwise.
    """
    with console.status("Managing metadata-defined indexes..."):
        results = _manage_indexes(
            conn,
            enable=False,
            vocabulary_included=vocabulary_included,
            dry_run=dry_run,
            selection=_selection(tiers, names, default=frozenset({IndexTier.DEFAULT})),
        )
    console.print(render_index_results(results))
    console.print(render_index_summary(results, dry_run=dry_run))
    console.print(render_index_note(enable=False))


@app.command("enable")
@omop_command("indexes enable", dry_run=True)
def enable_indexes_command(
    conn: MaintenanceContext,
    vocabulary_included: Annotated[
        bool,
        typer.Option("--vocab/--no-vocab", help="Include OMOP vocabulary tables in the selection."),
    ] = False,
    cluster: Annotated[
        bool,
        typer.Option(
            "--cluster/--no-cluster",
            help="Also CLUSTER tables using their ORM-designated cluster index. Use --no-cluster to skip the full heap rewrite on large vocabulary tables.",
        ),
    ] = True,
    tiers: _TierOption = None,
    names: _NameOption = None,
    replace: Annotated[
        bool,
        typer.Option(
            "--replace",
            help="Drop and recreate an index whose live definition differs from the ORM definition.",
        ),
    ] = False,
    dry_run: bool = False,
) -> None:
    """Create ORM-defined secondary indexes. Also CLUSTERs tables on PostgreSQL where metadata specifies it.

    Creates the default tier unless --tier or --name says otherwise. Optional indexes are
    created only when selected, and are not created when the database lacks a required
    dialect or extension. Clustering runs only when the whole default tier is selected.

    Note: CLUSTER rewrites the full heap and requires ~2× the table size in free disk space.
    Pass --no-cluster to create/recreate indexes only, or run 'indexes cluster' as a
    separate step once you've confirmed sufficient disk headroom for large vocabulary tables.
    """
    with console.status("Managing metadata-defined indexes..."):
        results = _manage_indexes(
            conn,
            enable=True,
            vocabulary_included=vocabulary_included,
            dry_run=dry_run,
            cluster=cluster,
            selection=_selection(tiers, names, default=frozenset({IndexTier.DEFAULT})),
            replace=replace,
        )
    console.print(render_index_results(results))
    console.print(render_index_summary(results, dry_run=dry_run))
    console.print(render_index_note(enable=True))


@app.command("list")
@omop_command("indexes list", writes=False)
def list_indexes_command(
    conn: MaintenanceContext,
    vocabulary_included: Annotated[
        bool,
        typer.Option("--vocab/--no-vocab", help="Include OMOP vocabulary tables in the listing."),
    ] = False,
    tiers: _TierOption = None,
    names: _NameOption = None,
) -> None:
    """List ORM-defined indexes with their tier, state, size, requirements and purpose.

    Lists every tier unless --tier or --name says otherwise. Size and scan counts are
    reported on PostgreSQL only.
    """
    listings = collect_index_listing(
        conn,
        vocabulary_included=vocabulary_included,
        selection=_selection(tiers, names, default=frozenset(IndexTier)),
    )
    console.print(render_index_listing(listings))


@app.command("cluster")
@omop_command("indexes cluster", dry_run=True)
def cluster_tables_command(
    conn: MaintenanceContext,
    vocabulary_included: Annotated[
        bool,
        typer.Option("--vocab/--no-vocab", help="Include OMOP vocabulary tables in the selection."),
    ] = False,
    dry_run: bool = False,
) -> None:
    """CLUSTER tables using their ORM-designated cluster index.

    Physically rewrites table data sorted by the cluster index for improved sequential-scan
    performance. Requires approximately 2x the table size in free disk space per table.

    Run this after 'indexes enable' once you have confirmed sufficient disk headroom.
    On Docker, check Docker Desktop → Resources → Virtual Disk Limit before running on
    vocabulary tables (concept_ancestor alone needs ~5 GB free).

    Notes
    -----
    - No provenance guard as the engines were just built in `omop_command`. There is no
    possibility of schema drift between their creation and this command's execution.
    """
    backends_by_engine = {candidate: resolve_backend(candidate) for candidate in conn.engines}
    if not any(
        backend_supports(candidate_backend, "cluster_table")
        for candidate_backend in backends_by_engine.values()
    ):
        console.print(
            f"[yellow]Clustering is not supported on {resolve_backend(conn.engine).name}.[/yellow]"
        )
        raise typer.Exit(0)

    selected_tables = select_omop_tables(vocabulary_included=vocabulary_included)
    results: list[IndexManagementResult] = []

    for target in conn.targets(selected_tables):
        if not target.exists():
            continue
        table = target.table
        table_engine = target.bind
        backend = backends_by_engine[table_engine]
        table_schema = target.physical_schema
        inspector = sa.inspect(table_engine)

        cluster_index_name = _cluster_target_name(table)
        if cluster_index_name is None:
            continue

        cluster_columns = _cluster_column_names(table, cluster_index_name)
        existing_indexes = inspector.get_indexes(table.table_name, schema=table_schema)
        physical_cluster_name = _resolve_physical_cluster_name(
            existing_indexes,
            cluster_index_name,
            cluster_columns,
        )

        if not dry_run:
            with table_engine.begin() as connection:
                backend.cluster_table(
                    connection, table.table_name, physical_cluster_name, schema_tag=table.schema_tag
                )
            with table_engine.connect() as connection:
                backend.analyze_table(connection, table.table_name, schema_tag=table.schema_tag)
                connection.commit()

        results.append(
            IndexManagementResult(
                operation="cluster",
                table_name=table.table_name,
                category=table.category,
                schema_tag=table.schema_tag,
                index_name=physical_cluster_name,
                column_names=cluster_columns,
                unique=False,
                clustered=True,
                tier=IndexTier.DEFAULT,
                enable=True,
                status=dry_status(dry_run),
                detail=dry_label(
                    dry_run, "table would be clustered and analyzed", "table clustered and analyzed"
                ),
            )
        )

    console.print(render_index_results(results))
    console.print(render_index_summary(results, dry_run=dry_run))

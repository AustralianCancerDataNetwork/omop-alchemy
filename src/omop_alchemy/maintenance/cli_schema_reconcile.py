"""Schema reconciliation domain: comparing ORM metadata against the live database column types, indexes, FK constraints, and cluster state."""

from __future__ import annotations

import re
from contextlib import ExitStack
from dataclasses import dataclass
from typing import Literal

import sqlalchemy as sa
from oa_configurator import (
    claimed_schema_tags,
    find_table_in_other_schemas,
    physical_schema_of,
    reflects_float_as_double_precision,
    reflects_text_as_varchar,
    reflects_varchar_length,
    supports_schemas,
)
from orm_loader.backends import DatabaseBackend
from orm_loader.backends import resolve_backend as resolve_loader_backend
from orm_loader.tables.typing import FileTableProtocol
from sqlalchemy.engine.interfaces import (
    ReflectedColumn,
    ReflectedForeignKeyConstraint,
    ReflectedIndex,
)

from ..backends import Backend, SidecarConfig, backend_supports, resolve_backend
from ._cli_utils import Severity, Status
from .cli_indexes import (
    _cluster_column_names,
    _cluster_target_name,
    _find_equivalent_index,
)
from .context import MaintenanceContext
from .tables import (
    MaintenanceTable,
    TableCategory,
    select_maintenance_tables,
)

_VARCHAR_LENGTH = re.compile(r"(varchar)\(\d+\)")


def is_blocking_issue(issue: ReconciliationIssue) -> bool:
    """Whether a reconciliation issue represents actual drift requiring attention.

    Parameters
    ----------
    issue : ReconciliationIssue
        A single reconciliation issue.

    Returns
    -------
    bool
        True when the issue's status has Severity.ERROR.
    """
    return issue.status.severity == Severity.ERROR


@dataclass(frozen=True)
class ReconciliationIssue:
    """A schema difference or nonblocking notice about a column, index, FK, or cluster."""

    table_name: str
    category: TableCategory
    component: str
    object_name: str
    status: Status
    expected: str | None
    actual: str | None
    detail: str


@dataclass(frozen=True)
class TableReconciliationResult:
    """Per-table schema summary, counting blocking differences in ``issue_count``."""

    table_name: str
    category: TableCategory
    status: Status
    issue_count: int
    detail: str


@dataclass(frozen=True)
class SchemaReconciliationReport:
    """Complete reconciliation report across all selected ORM-managed tables."""

    backend: str
    table_results: tuple[TableReconciliationResult, ...]
    issues: tuple[ReconciliationIssue, ...]


def _schema_qualified_tables(engine: sa.Engine) -> dict[int, sa.Table]:
    """Schema-qualified copy of every table in Base.metadata, keyed by id() of the original.

    Copied into one shared MetaData() since to_metadata() won't bring a referenced table's copy along on its own, which FK targets need present.
    """
    from orm_loader.helpers import Base

    metadata = sa.MetaData()

    def _referred_schema(_table: sa.Table, _to_schema, _constraint, referred_schema: str | None):
        # to_metadata(): None means "unchanged", BLANK_SCHEMA actually clears the schema.
        target = physical_schema_of(engine, schema_tag=referred_schema)
        return target if target is not None else sa.BLANK_SCHEMA

    return {
        id(table): table.to_metadata(
            metadata,
            # SQLAlchemy's own stub omits None from schema's declared type,
            # despite accepting and correctly handling it at runtime
            schema=physical_schema_of(engine, schema_tag=table.schema),  # ty: ignore[invalid-argument-type]
            referred_schema_fn=_referred_schema,
        )
        for table in Base.metadata.tables.values()
    }


def _normalized_type(type_: sa.types.TypeEngine[object], dialect: sa.engine.Dialect) -> str:
    """Compile a SQLAlchemy type to its dialect-specific string and normalise whitespace/case for comparison.

    Strips a varchar length qualifier from the result when *dialect* reflects
    a declared VARCHAR(n) back without its length, so that comparison
    doesn't flag a difference reflection itself can never resolve. Likewise
    folds "text" into "varchar" when dialect reflects a declared TEXT
    column back as VARCHAR, and "float" into "doubleprecision" when dialect
    reflects an unparameterized FLOAT column back as DOUBLE PRECISION.
    On DuckDB, DOUBLE PRECISION and its reflected DOUBLE spelling share
    the normalized name "double".
    """
    normalized = type_.compile(dialect=dialect).lower().replace(" ", "")
    if not reflects_varchar_length(dialect.name):
        normalized = _VARCHAR_LENGTH.sub(r"\1", normalized)
    if reflects_text_as_varchar(dialect.name) and normalized == "text":
        normalized = "varchar"
    if reflects_float_as_double_precision(dialect.name) and normalized == "float":
        normalized = "doubleprecision"
    if dialect.name == "duckdb" and normalized == "doubleprecision":
        normalized = "double"
    return normalized


def _fk_signature(
    constraint: sa.ForeignKeyConstraint,
) -> tuple[tuple[str, ...], str, tuple[str, ...]]:
    """(constrained_cols, referred_table, referred_cols) for an ORM-defined FK constraint, used as a diffing key."""
    constrained_columns = tuple(element.parent.name for element in constraint.elements)
    referred_columns = tuple(element.column.name for element in constraint.elements)
    referred_table = constraint.referred_table.name
    return (constrained_columns, referred_table, referred_columns)


def _expected_foreign_keys(
    table: sa.Table,
) -> dict[tuple[tuple[str, ...], str, tuple[str, ...]], sa.ForeignKeyConstraint]:
    """Index ORM-defined FK constraints by (constrained_cols, referred_table, referred_cols) for diffing."""
    return {_fk_signature(constraint): constraint for constraint in table.foreign_key_constraints}


def _deferred_fk_signatures(
    loader_backend: DatabaseBackend, table_cls: type[FileTableProtocol]
) -> dict[tuple[tuple[str, ...], str, tuple[str, ...]], sa.ForeignKeyConstraint]:
    """table_cls's FK constraints this engine's loader backend never enforces at the DB level,
    keyed the same way as _expected_foreign_keys. Empty for every backend but DuckDB today."""
    return {
        _fk_signature(constraint): constraint
        for constraint in loader_backend.deferred_fk_constraints(table_cls)
    }


def _actual_foreign_keys(
    inspector: sa.Inspector,
    table_name: str,
    db_schema: str | None,
) -> dict[tuple[tuple[str, ...], str, tuple[str, ...]], ReflectedForeignKeyConstraint]:
    """Index live FK constraints from the database inspector by the same key tuple used by _expected_foreign_keys."""
    actual: dict[tuple[tuple[str, ...], str, tuple[str, ...]], ReflectedForeignKeyConstraint] = {}
    for foreign_key in inspector.get_foreign_keys(table_name, schema=db_schema):
        constrained_columns = tuple(foreign_key.get("constrained_columns") or [])
        referred_columns = tuple(foreign_key.get("referred_columns") or [])
        referred_table = str(foreign_key.get("referred_table"))
        actual[(constrained_columns, referred_table, referred_columns)] = foreign_key
    return actual


def _expected_indexes(table: sa.Table) -> dict[str, sa.Index]:
    """Return ORM-defined named indexes for a table, keyed by index name."""
    return {str(index.name): index for index in table.indexes if index.name is not None}


def _actual_indexes(
    inspector: sa.Inspector,
    table_name: str,
    db_schema: str | None,
) -> dict[str, ReflectedIndex]:
    """Return live named indexes from the database inspector, keyed by index name."""
    return {
        str(index["name"]): index
        for index in inspector.get_indexes(table_name, schema=db_schema)
        if index.get("name") is not None
    }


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
class _TableInspection:
    """Inputs shared by the component checks of one table.

    Attributes
    ----------
    table : MaintenanceTable
        The table being reconciled.
    expected_table : sqlalchemy.Table
        The ORM table qualified with its physical schema.
    connection : sqlalchemy.Connection
        Connection to the engine hosting the table.
    inspector : sqlalchemy.Inspector
        Inspector bound to *connection*.
    backend : Backend
        Backend of the hosting engine.
    schema_tag : str
        Schema tag the table's rows live under.
    physical_schema : str or None
        Schema the tag resolves to on the hosting engine.
    actual_columns : dict
        Reflected columns by name.
    actual_indexes : dict
        Reflected named indexes by name.
    sidecars : tuple
        Sidecars the backend may add to the table.
    """

    table: MaintenanceTable
    expected_table: sa.Table
    connection: sa.Connection
    inspector: sa.Inspector
    backend: Backend
    schema_tag: str
    physical_schema: str | None
    actual_columns: dict[str, ReflectedColumn]
    actual_indexes: dict[str, ReflectedIndex]
    sidecars: tuple[SidecarConfig, ...]

    def issue(
        self,
        component: str,
        object_name: str,
        status: Status,
        *,
        expected: str | None,
        actual: str | None,
        detail: str,
    ) -> ReconciliationIssue:
        """Build an issue for this table."""
        return ReconciliationIssue(
            table_name=self.table.table_name,
            category=self.table.category,
            component=component,
            object_name=object_name,
            status=status,
            expected=expected,
            actual=actual,
            detail=detail,
        )


def _sidecar_notice(
    inspection: _TableInspection, component: Literal["column", "index"], name: str
) -> tuple[Status, str] | None:
    """Status and detail for a live column or index that belongs to a backend sidecar.

    Returns
    -------
    tuple or None
        ``OPTIONAL`` when the sidecar's column and index are both present, ``WARNING``
        when only one is. None when *name* belongs to no sidecar.
    """
    for sidecar in inspection.sidecars:
        if component == "column" and name == sidecar.column_name:
            partner_component, partner_name = "index", sidecar.index_name
            partner_present = partner_name in inspection.actual_indexes
        elif component == "index" and name == sidecar.index_name:
            partner_component, partner_name = "column", sidecar.column_name
            partner_present = partner_name in inspection.actual_columns
        else:
            continue
        if partner_present:
            return (
                Status.OPTIONAL,
                f"{sidecar.feature} {component} installed by '{sidecar.setup_hint}'.",
            )
        return Status.WARNING, (
            f"{sidecar.feature} {component} is installed without its {partner_component} "
            f"('{partner_name}'). Run '{sidecar.setup_hint}'."
        )
    return None


def _absent_table_outcome(
    table: MaintenanceTable,
    connection: sa.Connection,
    physical_schema: str | None,
) -> tuple[ReconciliationIssue, TableReconciliationResult]:
    """The issue and result for a table that is not in its expected schema."""
    relocated_to = find_table_in_other_schemas(
        connection, table.table_name, physical_schema=physical_schema
    )
    if relocated_to:
        detail = (
            f"Table is absent from schema {physical_schema!r} but found in "
            f"{', '.join(sorted(relocated_to))!r}."
        )
        issue = ReconciliationIssue(
            table_name=table.table_name,
            category=table.category,
            component="table",
            object_name=table.table_name,
            status=Status.RELOCATED,
            expected=physical_schema,
            actual=", ".join(sorted(relocated_to)),
            detail=detail,
        )
        status = Status.RELOCATED
    else:
        detail = "Table is missing from the target database."
        issue = ReconciliationIssue(
            table_name=table.table_name,
            category=table.category,
            component="table",
            object_name=table.table_name,
            status=Status.MISSING,
            expected="present",
            actual="absent",
            detail="ORM-managed table is missing from the target database.",
        )
        status = Status.MISSING
    result = TableReconciliationResult(
        table_name=table.table_name,
        category=table.category,
        status=status,
        issue_count=1,
        detail=detail,
    )
    return issue, result


def _reconcile_columns(inspection: _TableInspection) -> list[ReconciliationIssue]:
    """Missing, unexpected and mismatched columns, including nullability."""
    dialect = inspection.connection.dialect
    expected_columns = {column.name: column for column in inspection.expected_table.columns}
    actual_columns = inspection.actual_columns
    actual_pk_names = _actual_primary_key(inspection)
    expected_pk_names = _expected_primary_key(inspection)
    issues: list[ReconciliationIssue] = []

    for column_name, column in expected_columns.items():
        if column_name not in actual_columns:
            issues.append(
                inspection.issue(
                    "column",
                    column_name,
                    Status.MISSING,
                    expected=_normalized_type(column.type, dialect),
                    actual=None,
                    detail="Column is defined in ORM metadata but missing from the database.",
                )
            )

    for column_name, actual_column in actual_columns.items():
        if column_name not in expected_columns:
            status, detail = _sidecar_notice(inspection, "column", column_name) or (
                Status.UNEXPECTED,
                "Column exists in the database but is not defined in ORM metadata.",
            )
            issues.append(
                inspection.issue(
                    "column",
                    column_name,
                    status,
                    expected=None,
                    actual=_normalized_type(actual_column["type"], dialect),
                    detail=detail,
                )
            )

    for column_name in sorted(set(expected_columns).intersection(actual_columns)):
        expected_column = expected_columns[column_name]
        actual_column = actual_columns[column_name]
        expected_type = _normalized_type(expected_column.type, dialect)
        actual_type = _normalized_type(actual_column["type"], dialect)
        if expected_type != actual_type:
            issues.append(
                inspection.issue(
                    "column",
                    column_name,
                    Status.MISMATCH,
                    expected=expected_type,
                    actual=actual_type,
                    detail="Column type differs from ORM metadata.",
                )
            )

        expected_nullable = (
            False if column_name in expected_pk_names else bool(expected_column.nullable)
        )
        actual_nullable = (
            False if column_name in actual_pk_names else bool(actual_column["nullable"])
        )
        if expected_nullable != actual_nullable:
            issues.append(
                inspection.issue(
                    "column",
                    column_name,
                    Status.MISMATCH,
                    expected="nullable" if expected_nullable else "not nullable",
                    actual="nullable" if actual_nullable else "not nullable",
                    detail="Column nullability differs from ORM metadata.",
                )
            )
    return issues


def _expected_primary_key(inspection: _TableInspection) -> tuple[str, ...]:
    """Primary key column names of the ORM table."""
    return tuple(column.name for column in inspection.expected_table.primary_key.columns)


def _actual_primary_key(inspection: _TableInspection) -> tuple[str, ...]:
    """Primary key column names of the live table."""
    constraint = inspection.inspector.get_pk_constraint(
        inspection.table.table_name, schema=inspection.physical_schema
    )
    return tuple(constraint.get("constrained_columns") or [])


def _reconcile_primary_key(inspection: _TableInspection) -> list[ReconciliationIssue]:
    """A mismatch between the ORM and live primary key columns."""
    expected_pk_names = _expected_primary_key(inspection)
    actual_pk_names = _actual_primary_key(inspection)
    if expected_pk_names == actual_pk_names:
        return []
    return [
        inspection.issue(
            "primary_key",
            inspection.table.table_name,
            Status.MISMATCH,
            expected=", ".join(expected_pk_names),
            actual=", ".join(actual_pk_names) if actual_pk_names else None,
            detail="Primary key columns differ from ORM metadata.",
        )
    ]


def _foreign_key_text(signature: tuple[tuple[str, ...], str, tuple[str, ...]]) -> str:
    """Display form ``cols -> table(cols)`` of a foreign key signature."""
    constrained_columns, referred_table, referred_columns = signature
    return f"{','.join(constrained_columns)} -> {referred_table}({','.join(referred_columns)})"


def _reconcile_foreign_keys(
    inspection: _TableInspection,
    context: MaintenanceContext,
    *,
    physical_schemas: dict[str, str | None],
    cross_schema_fk_supported: bool,
) -> list[ReconciliationIssue]:
    """Missing, unexpected and unenforced foreign keys.

    Parameters
    ----------
    inspection : _TableInspection
        The table being reconciled.
    context : MaintenanceContext
        Used to resolve the loader backend and cross-schema reach.
    physical_schemas : dict
        Physical schema of every claimed tag on the table's engine.
    cross_schema_fk_supported : bool
        Whether the primary engine supports schemas at all.
    """
    table = inspection.table
    expected_fks = _expected_foreign_keys(inspection.expected_table)
    actual_fks = _actual_foreign_keys(
        inspection.inspector, table.table_name, inspection.physical_schema
    )
    # Uses the unqualified table, since two differently-tagged tables can collapse to
    # the same schema (e.g. all-None on SQLite) and hide a genuine cross-tag FK.
    raw_expected_fks = _expected_foreign_keys(table.table)
    deferred_fks = _deferred_fk_signatures(
        resolve_loader_backend(inspection.connection.engine, resolved=context.resolved),
        table.model_cls,
    )
    issues: list[ReconciliationIssue] = []

    for signature, constraint in expected_fks.items():
        constrained_columns, referred_table, referred_columns = signature
        object_name = (
            constraint.name if isinstance(constraint.name, str) else ",".join(constrained_columns)
        )
        if signature in deferred_fks:
            # Anti-join for deferred FKS since presence can't be checked
            # by reflection.
            referred_schema_tag = deferred_fks[signature].referred_table.schema
            if referred_schema_tag is None:
                raise TypeError(f"{referred_table}: table has no schema tag.")
            violation_count = inspection.backend.count_fk_violations(
                inspection.connection,
                table.table_name,
                referred_table,
                list(constrained_columns),
                list(referred_columns),
                source_schema_tag=inspection.schema_tag,
                referred_schema_tag=referred_schema_tag,
            )
            issues.append(
                inspection.issue(
                    "foreign_key" if violation_count else "foreign_key_enforcement",
                    object_name,
                    Status.MISMATCH if violation_count else Status.LIMITED,
                    expected=_foreign_key_text(signature),
                    actual=(
                        f"{violation_count} orphaned row(s)"
                        if violation_count
                        else "not enforced by the database; no orphans found"
                    ),
                    detail=(
                        "Foreign key is not enforced by this backend and an anti-join found orphaned references."
                        if violation_count
                        else "Foreign key is not enforced by this backend; an anti-join found no orphaned references."
                    ),
                )
            )
            continue
        if signature in actual_fks:
            continue
        raw_constraint = raw_expected_fks.get(signature)
        referred_tag = raw_constraint.referred_table.schema if raw_constraint is not None else None
        if (
            referred_tag is not None
            and referred_tag != inspection.schema_tag
            and not (
                cross_schema_fk_supported
                and context.resolved.foreign_key_can_span(
                    inspection.schema_tag,
                    referred_tag,
                    physical_schemas=physical_schemas,
                )
            )
        ):
            # SQLite cannot create an inline cross-schema FK at all, and no
            # dialect can create one spanning two databases.
            continue
        issues.append(
            inspection.issue(
                "foreign_key",
                object_name,
                Status.MISSING,
                expected=_foreign_key_text(signature),
                actual=None,
                detail="Foreign key is defined in ORM metadata but missing from the database.",
            )
        )

    for signature, foreign_key in actual_fks.items():
        if signature not in expected_fks:
            issues.append(
                inspection.issue(
                    "foreign_key",
                    str(foreign_key.get("name") or ",".join(signature[0])),
                    Status.UNEXPECTED,
                    expected=None,
                    actual=_foreign_key_text(signature),
                    detail="Foreign key exists in the database but is not defined in ORM metadata.",
                )
            )
    return issues


def _reconcile_declared_indexes(
    inspection: _TableInspection,
    expected_indexes: dict[str, sa.Index],
) -> tuple[list[ReconciliationIssue], set[str]]:
    """Missing, renamed and mismatched ORM-declared indexes.

    Returns
    -------
    tuple
        The issues, and the names of live indexes found under a different
        name than the ORM declares.
    """
    actual_index_list = list(inspection.actual_indexes.values())
    renamed_actual_names: set[str] = set()
    issues: list[ReconciliationIssue] = []

    for index_name, index in expected_indexes.items():
        if index_name not in inspection.actual_indexes:
            expected_columns = tuple(column.name for column in index.columns)
            equivalent_name = _find_equivalent_index(
                actual_index_list, expected_columns, bool(index.unique)
            )
            if equivalent_name is not None:
                renamed_actual_names.add(equivalent_name)
                issues.append(
                    inspection.issue(
                        "index",
                        index_name,
                        Status.RENAMED,
                        expected=index_name,
                        actual=equivalent_name,
                        detail=(
                            f"Index is present under a different name ('{equivalent_name}') "
                            f"than ORM metadata expects ('{index_name}')."
                        ),
                    )
                )
            else:
                issues.append(
                    inspection.issue(
                        "index",
                        index_name,
                        Status.MISSING,
                        expected=", ".join(expected_columns),
                        actual=None,
                        detail="Index is defined in ORM metadata but missing from the database.",
                    )
                )
            continue

        actual_index = inspection.actual_indexes[index_name]
        expected_signature = _expected_index_signature(index, inspection.backend)
        actual_signature = _actual_index_signature(actual_index, inspection.backend)
        if expected_signature != actual_signature:
            issues.append(
                inspection.issue(
                    "index",
                    index_name,
                    Status.MISMATCH,
                    expected=", ".join(expected_signature),
                    actual=", ".join(actual_signature) if actual_signature else None,
                    detail="Index columns differ from ORM metadata.",
                )
            )
        if bool(index.unique) != bool(actual_index.get("unique")):
            issues.append(
                inspection.issue(
                    "index",
                    index_name,
                    Status.MISMATCH,
                    expected="unique" if index.unique else "non-unique",
                    actual="unique" if actual_index.get("unique") else "non-unique",
                    detail="Index uniqueness differs from ORM metadata.",
                )
            )
    return issues, renamed_actual_names


def _reconcile_cluster(
    inspection: _TableInspection, renamed_actual_names: set[str]
) -> list[ReconciliationIssue]:
    """A difference between the ORM and live clustering of the table.

    May be a rename, not drift, so it is treated like a renamed index. Uniqueness
    is ignored, as it is irrelevant to CLUSTER. A matched index is added to
    *renamed_actual_names* so the unexpected-index check does not flag it again.
    """
    table = inspection.table
    if not backend_supports(inspection.backend, "get_clustered_index_name"):
        return []
    expected_cluster = _cluster_target_name(table)
    actual_cluster = inspection.backend.get_clustered_index_name(
        inspection.connection, table.table_name, schema_tag=inspection.schema_tag
    )
    if expected_cluster == actual_cluster:
        return []

    equivalent_cluster_name: str | None = None
    if expected_cluster is not None and actual_cluster is not None:
        equivalent_cluster_name = _find_equivalent_index(
            list(inspection.actual_indexes.values()),
            _cluster_column_names(table, expected_cluster),
            None,
        )
    if equivalent_cluster_name is not None and equivalent_cluster_name == actual_cluster:
        renamed_actual_names.add(equivalent_cluster_name)
        return [
            inspection.issue(
                "cluster",
                table.table_name,
                Status.RENAMED,
                expected=expected_cluster,
                actual=actual_cluster,
                detail="Table is clustered on a differently-named equivalent index.",
            )
        ]
    if expected_cluster and not actual_cluster:
        status = Status.MISSING
    elif actual_cluster and not expected_cluster:
        status = Status.UNEXPECTED
    else:
        status = Status.MISMATCH
    return [
        inspection.issue(
            "cluster",
            table.table_name,
            status,
            expected=expected_cluster,
            actual=actual_cluster,
            detail="Table clustering differs from ORM metadata.",
        )
    ]


def _reconcile_unexpected_indexes(
    inspection: _TableInspection,
    expected_indexes: dict[str, sa.Index],
    renamed_actual_names: set[str],
) -> list[ReconciliationIssue]:
    """Live indexes the ORM does not declare and that are not a renamed match.

    An index owned by a backend sidecar is reported as such instead of as unexpected.
    """
    issues: list[ReconciliationIssue] = []
    for index_name, index in inspection.actual_indexes.items():
        if index_name in expected_indexes or index_name in renamed_actual_names:
            continue
        status, detail = _sidecar_notice(inspection, "index", index_name) or (
            Status.UNEXPECTED,
            "Index exists in the database but is not defined in ORM metadata.",
        )
        issues.append(
            inspection.issue(
                "index",
                index_name,
                status,
                expected=None,
                actual=", ".join(c for c in (index.get("column_names") or []) if c is not None),
                detail=detail,
            )
        )
    return issues


def _reconcile_indexes(inspection: _TableInspection) -> list[ReconciliationIssue]:
    """Index and cluster checks, in the order that lets renames suppress later reports."""
    expected_indexes = _expected_indexes(inspection.expected_table)
    issues, renamed_actual_names = _reconcile_declared_indexes(inspection, expected_indexes)
    issues.extend(_reconcile_cluster(inspection, renamed_actual_names))
    issues.extend(_reconcile_unexpected_indexes(inspection, expected_indexes, renamed_actual_names))
    return issues


def reconcile_schema(
    context: MaintenanceContext,
    *,
    vocabulary_included: bool = False,
) -> SchemaReconciliationReport:
    """Compare ORM metadata against the live database schema.

    Parameters
    ----------
    context : MaintenanceContext
        Each table is inspected on its own engine and schema, with that
        engine's backend used for cluster-state checks.
    vocabulary_included : bool, optional
        Whether vocabulary tables are included in the diff.

    Returns
    -------
    SchemaReconciliationReport
        Per-table status plus every column, index, FK, and cluster issue
        found.
    """
    excluded_categories: tuple[TableCategory, ...] = (
        () if vocabulary_included else (TableCategory.VOCABULARY,)
    )
    cross_schema_fk_supported = supports_schemas(context.engine)
    selected_tables = select_maintenance_tables(exclude_categories=excluded_categories)
    schema_qualified_tables = _schema_qualified_tables(context.engine)
    all_issues: list[ReconciliationIssue] = []
    table_results: list[TableReconciliationResult] = []

    with ExitStack() as connections:
        engine_connections = {
            candidate_engine: connections.enter_context(candidate_engine.connect())
            for candidate_engine in context.engines
        }
        engine_backends = {
            candidate_engine: resolve_backend(candidate_engine)
            for candidate_engine in engine_connections
        }
        # Includes tags claimed only via create_engine(schema_claims=[...]),
        # for foreign_key_can_span().
        engine_physical_schemas = {
            candidate_engine: {
                tag: physical_schema_of(candidate_engine, schema_tag=tag)
                for tag in claimed_schema_tags(candidate_engine)
            }
            for candidate_engine in context.engines
        }
        for target in context.targets(selected_tables):
            table = target.table
            connection = engine_connections[target.bind]
            inspector = sa.inspect(connection)
            if not inspector.has_table(table.table_name, schema=target.physical_schema):
                issue, result = _absent_table_outcome(table, connection, target.physical_schema)
                all_issues.append(issue)
                table_results.append(result)
                continue

            inspection = _TableInspection(
                table=table,
                expected_table=schema_qualified_tables[id(table.table)],
                connection=connection,
                inspector=inspector,
                backend=engine_backends[target.bind],
                schema_tag=target.schema_tag,
                physical_schema=target.physical_schema,
                actual_columns={
                    str(column["name"]): column
                    for column in inspector.get_columns(
                        table.table_name, schema=target.physical_schema
                    )
                },
                actual_indexes=_actual_indexes(inspector, table.table_name, target.physical_schema),
                sidecars=engine_backends[target.bind].owned_sidecars(table.table_name),
            )
            table_issues = [
                *_reconcile_columns(inspection),
                *_reconcile_primary_key(inspection),
                *_reconcile_foreign_keys(
                    inspection,
                    context,
                    physical_schemas=engine_physical_schemas[target.bind],
                    cross_schema_fk_supported=cross_schema_fk_supported,
                ),
                *_reconcile_indexes(inspection),
            ]
            blocking_issues = [issue for issue in table_issues if is_blocking_issue(issue)]
            table_results.append(
                TableReconciliationResult(
                    table_name=table.table_name,
                    category=table.category,
                    status=Status.MATCHED if not blocking_issues else Status.DRIFTED,
                    issue_count=len(blocking_issues),
                    detail=(
                        "No differences detected."
                        if not blocking_issues
                        else f"{len(blocking_issues)} difference(s) detected."
                    ),
                )
            )
            all_issues.extend(table_issues)

    return SchemaReconciliationReport(
        backend=context.engine.dialect.name,
        table_results=tuple(table_results),
        issues=tuple(all_issues),
    )

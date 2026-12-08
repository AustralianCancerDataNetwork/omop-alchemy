from __future__ import annotations

import re
from abc import ABC, abstractmethod
from collections.abc import Sequence
from dataclasses import dataclass

import sqlalchemy as sa
from oa_configurator import Role

# ── Fulltext types ────────────────────────────────────────────────────────────

CONCEPT_NAME_TSVECTOR_COLUMN = "concept_name_tsvector"
CONCEPT_SYNONYM_NAME_TSVECTOR_COLUMN = "concept_synonym_name_tsvector"


@dataclass(frozen=True)
class FullTextTargetConfig:
    """Primitive fulltext target owned by the backend — no ORM dependencies."""

    table_name: str
    source_column_name: str
    vector_column_name: str
    index_name: str


_STRING_LITERAL = re.compile(r"'(?:[^']|'')*'")
_IGNORED_PREDICATE_TEXT = re.compile(r"[\s()]")


@dataclass(frozen=True)
class SidecarConfig:
    """A column and index pair a backend adds to an ORM table outside the ORM models.

    Attributes
    ----------
    table_name : str
        Table carrying the sidecar.
    column_name : str
        Column the sidecar adds.
    index_name : str
        Index the sidecar adds.
    feature : str
        Name of the feature the sidecar provides, used in reports.
    setup_hint : str
        Command that installs the sidecar.
    """

    table_name: str
    column_name: str
    index_name: str
    feature: str
    setup_hint: str


@dataclass(frozen=True)
class IndexUsage:
    """Storage and use of one live index.

    Attributes
    ----------
    size_bytes : int or None
        On-disk size of the index, when the backend reports it.
    scans : int or None
        Number of scans since statistics were last reset, when the backend reports it.
    """

    size_bytes: int | None = None
    scans: int | None = None


class FullTextError(RuntimeError):
    """Raised when a full-text search maintenance operation fails."""


# ── Backend errors ────────────────────────────────────────────────────────────


class BackendNotSupportedError(RuntimeError):
    """Raised when no backend exists for a dialect, or a backend does not implement a required operation."""


class FeatureNotSupportedError(BackendNotSupportedError):
    """Raised when a backend exists but doesn't implement a specific feature."""

    def __init__(self, feature: str, backend: Backend) -> None:
        super().__init__(f"'{feature}' is not supported by the {backend.name} backend.")
        self.feature = feature
        self.backend_name = backend.name


def backend_supports(backend: Backend, method_name: str) -> bool:
    """True if this backend class overrides *method_name* from the base Backend class."""
    return getattr(type(backend), method_name) is not getattr(Backend, method_name)


def require_backend_support(backend: Backend, method_name: str, feature: str) -> None:
    """Raise FeatureNotSupportedError if this backend does not override *method_name*."""
    if not backend_supports(backend, method_name):
        raise FeatureNotSupportedError(feature, backend)


def backend_support_note(*method_names: str) -> str:
    """Return a help-text note listing which known backends support any of method_name*.

    Several method names cover a feature implemented differently per
    backend (e.g. a subprocess-based method for one, an in-process method
    for another).
    """
    from .resolve import _DIALECT_TO_BACKEND_MAP

    supported = sorted(
        b.name
        for b in _DIALECT_TO_BACKEND_MAP.values()
        if any(backend_supports(b, method_name) for method_name in method_names)
    )
    return (
        f"Supported backends: {', '.join(supported)}."
        if supported
        else "Not supported by any backend."
    )


class Backend(ABC):
    @property
    @abstractmethod
    def name(self) -> str: ...

    @property
    @abstractmethod
    def dialect(self) -> str: ...

    # ── FK trigger management ────────────────────────────────────────────────

    def toggle_fk_triggers(
        self,
        conn: sa.Connection,
        table_name: str,
        *,
        enable: bool,
        schema_tag: str = Role.PRIMARY.value,
    ) -> None:
        raise FeatureNotSupportedError("FK trigger management", self)

    def get_fk_trigger_counts(
        self,
        conn: sa.Connection,
        table_name: str,
        *,
        schema_tag: str = Role.PRIMARY.value,
    ) -> tuple[int, int]:
        """Return (disabled_count, enabled_count) for RI triggers on the table."""
        raise FeatureNotSupportedError("FK trigger status inspection", self)

    def count_fk_violations(
        self,
        conn: sa.Connection,
        source_table: str,
        referred_table: str,
        constrained_cols: list[str],
        referred_cols: list[str],
        *,
        source_schema_tag: str = Role.PRIMARY.value,
        referred_schema_tag: str = Role.PRIMARY.value,
    ) -> int:
        raise FeatureNotSupportedError("FK constraint violation counting", self)

    # ── Clustering ───────────────────────────────────────────────────────────

    def cluster_table(
        self,
        conn: sa.Connection,
        table_name: str,
        index_name: str,
        *,
        schema_tag: str = Role.PRIMARY.value,
    ) -> None:
        raise FeatureNotSupportedError("Table clustering", self)

    def get_clustered_index_name(
        self,
        conn: sa.Connection,
        table_name: str,
        *,
        schema_tag: str = Role.PRIMARY.value,
    ) -> str | None:
        raise FeatureNotSupportedError("Cluster index inspection", self)

    # ── Schema reconciliation ────────────────────────────────────────────────

    def normalize_index_expression(self, sql_text: str) -> str:
        """Canonicalize a reflected functional-index expression for comparison
        against the ORM's own compiled expression text.

        A backend's own catalog reflection can introduce dialect-specific
        canonicalization noise (implicit casts, identifier case) that the
        ORM's compiled text never has. Only called when a backend actually
        reflects expression-based indexes back with real expression text to
        normalize; a backend that can't (e.g. SQLite never reflects them at
        all) never reaches this call.
        """
        raise FeatureNotSupportedError("Functional-index expression normalization", self)

    def normalize_index_predicate(self, sql_text: str) -> str:
        """Canonicalize a partial-index WHERE predicate for comparison.

        Whitespace, parentheses and case are ignored outside string literals, since a
        database may print a predicate back with parentheses the ORM text does not have.
        """
        parts: list[str] = []
        last_end = 0
        for match in _STRING_LITERAL.finditer(sql_text):
            parts.append(
                _IGNORED_PREDICATE_TEXT.sub("", sql_text[last_end : match.start()]).lower()
            )
            parts.append(match.group(0))
            last_end = match.end()
        parts.append(_IGNORED_PREDICATE_TEXT.sub("", sql_text[last_end:]).lower())
        return "".join(parts)

    # ── Table operations ─────────────────────────────────────────────────────

    def analyze_table(
        self,
        conn: sa.Connection,
        table_name: str,
        *,
        vacuum: bool = False,
        schema_tag: str = Role.PRIMARY.value,
    ) -> None:
        raise FeatureNotSupportedError("Table statistics refresh", self)

    def index_exists(
        self,
        conn: sa.Connection,
        index_name: str,
        *,
        schema_tag: str = Role.PRIMARY.value,
    ) -> bool:
        """Return True when the named index currently exists on the database.

        Backends should implement this with native catalog queries rather than
        SQLAlchemy reflection so expression-based indexes are handled correctly.
        """
        raise FeatureNotSupportedError("Index existence check", self)

    def index_usage(
        self,
        conn: sa.Connection,
        index_name: str,
        *,
        schema_tag: str = Role.PRIMARY.value,
    ) -> IndexUsage:
        """Return the size and scan count of a live index. Empty when the backend reports neither."""
        return IndexUsage()

    def extension_installed(self, conn: sa.Connection, extension_name: str) -> bool:
        """Return True when the named database extension is installed. False by default."""
        return False

    def drop_index_if_exists(
        self,
        conn: sa.Connection,
        index_name: str,
        *,
        schema_tag: str = Role.PRIMARY.value,
    ) -> None:
        """Drop an index by name without relying on SQLAlchemy's reflection-based checkfirst.

        Some backends (e.g. SQLite) can't reflect expression-based indexes, so
        Index.drop(checkfirst=True) would silently no-op on them. IF EXISTS is
        evaluated by the database itself, not by reflection. schema_tag is
        accepted for interface parity with the schema-aware override
        (PostgresBackend); this default implementation is unqualified,
        matching SQLite having no schema concept to route through.
        """
        conn.exec_driver_sql(f'DROP INDEX IF EXISTS "{index_name}"')

    def truncate_table_batch(
        self,
        conn: sa.Connection,
        tables: list[tuple[str, str]],
        *,
        restart_identities: bool,
        cascade: bool,
    ) -> None:
        """Truncate every (schema_tag, table_name) pair in one statement."""
        raise FeatureNotSupportedError("TRUNCATE with RESTART IDENTITY / CASCADE", self)

    # ── Sequence management ──────────────────────────────────────────────────

    def find_sequence_name(
        self,
        conn: sa.Connection,
        table_name: str,
        column_name: str,
        *,
        schema_tag: str = Role.PRIMARY.value,
    ) -> str | None:
        raise FeatureNotSupportedError("Owned sequence lookup", self)

    def set_sequence_value(
        self,
        conn: sa.Connection,
        sequence_name: str,
        value: int,
        *,
        table_name: str,
        column_name: str,
    ) -> None:
        """Reset sequence_name so its next value is value.

        Notes
        -----
        - DuckDB has no ALTER SEQUENCE ... RESTART WITH, so this method is required to
          repoint a column's DEFAULT at a freshly recreated sequence to change its starting value.
        - Postgres setval() can reset a sequence without repointing a column's DEFAULT
        """
        raise FeatureNotSupportedError("Sequence value reset", self)

    # ── Full-text search ─────────────────────────────────────────────────────

    @property
    def fulltext_targets(self) -> tuple[FullTextTargetConfig, ...]:
        """Return the fulltext target configs managed by this backend. Empty by default."""
        return ()

    def owned_sidecars(self, table_name: str) -> tuple[SidecarConfig, ...]:
        """Return the sidecars this backend may add to *table_name*. Empty by default."""
        return ()

    def fulltext_vector_column(
        self, bindable: sa.Engine | sa.Connection, table: sa.Table
    ) -> sa.ColumnClause:
        """Return *table*'s stored tsvector column, bound to *table* without being attached to it.

        Parameters
        ----------
        bindable : sqlalchemy.Engine or sqlalchemy.Connection
            Carries the schema_translate_map the column's presence is checked under.
        table : sqlalchemy.Table
            A fulltext target table, e.g. ``Concept.__table__``.

        Returns
        -------
        sqlalchemy.ColumnClause

        Raises
        ------
        FullTextError
            If *table* is no fulltext target or the column is missing in the database.
        """
        raise FeatureNotSupportedError("Full-text search", self)

    def install_fulltext_on_table(
        self,
        conn: sa.Connection,
        *,
        table_name: str,
        vector_column_name: str,
        index_name: str,
        create_indexes: bool,
        fastupdate: bool,
        schema_tag: str = Role.PRIMARY.value,
    ) -> None:
        raise FeatureNotSupportedError("Full-text search", self)

    def populate_fulltext_on_table(
        self,
        conn: sa.Connection,
        *,
        table_name: str,
        vector_column_name: str,
        source_column_name: str,
        regconfig: str,
        schema_tag: str = Role.PRIMARY.value,
    ) -> int | None:
        raise FeatureNotSupportedError("Full-text search", self)

    def drop_fulltext_on_table(
        self,
        conn: sa.Connection,
        *,
        table_name: str,
        vector_column_name: str,
        index_name: str,
        drop_indexes: bool,
        schema_tag: str = Role.PRIMARY.value,
    ) -> None:
        raise FeatureNotSupportedError("Full-text search", self)

    # ── Backup / restore ─────────────────────────────────────────────────────

    def prepare_backup(
        self,
        engine: sa.Engine,
        output_path: str,
        backup_format: str,
        *,
        schemas: Sequence[str],
    ) -> tuple[str, list[str], dict[str, str], str]:
        """Return (tool_path, command, env, database_name). subprocess.run stays in CLI."""
        raise FeatureNotSupportedError("Database backup", self)

    def prepare_restore(
        self,
        engine: sa.Engine,
        input_path: str,
        backup_format: str,
        *,
        schemas: Sequence[str],
    ) -> tuple[str, list[str], dict[str, str], str]:
        """Return (tool_path, command, env, database_name). subprocess.run stays in CLI."""
        raise FeatureNotSupportedError("Database restore", self)

    def backup_tables(
        self,
        engine: sa.Engine,
        output_path: str,
        *,
        schemas: Sequence[str],
    ) -> None:
        """Write every table in schemas to output_path, one artifact per table.

        For backends with no external dump tool: runs in-process over
        engine's own connection instead of a subprocess.
        """
        raise FeatureNotSupportedError("Database backup", self)

    def restore_tables(
        self,
        engine: sa.Engine,
        input_path: str,
        *,
        schemas: Sequence[str],
    ) -> None:
        """Load every table in schemas from input_path's artifacts, written by backup_tables."""
        raise FeatureNotSupportedError("Database restore", self)

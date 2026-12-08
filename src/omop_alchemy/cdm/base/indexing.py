from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from hashlib import sha1
from typing import Any, TypedDict

import sqlalchemy as sa
from sqlalchemy import Column
from sqlalchemy.sql.ddl import BaseDDLElement
from sqlalchemy.sql.elements import ColumnElement
from sqlalchemy.sql.schema import SchemaItem

type TableArg = (
    SchemaItem  # Index, Constraint, etc.
    | Mapping[str, object]  # __table_args__ dict
    | tuple[TableArg, ...]  # nested tuples
)


class OmopInfoDict(TypedDict, total=False):
    omop_cluster: bool | str
    omop_tier: str
    omop_purpose: str
    omop_dialects: tuple[str, ...]
    omop_extension: str


type ColumnLike = str | Column[object] | ColumnElement[object]


class IndexTier(StrEnum):
    """Whether an ORM index is created by default or only on request."""

    DEFAULT = "default"
    OPTIONAL = "optional"


@dataclass(frozen=True)
class IndexRequirements:
    """What a database must provide before an optional index can be created.

    Attributes
    ----------
    dialects : tuple of str
        Dialect names the index can be created on. Empty means any dialect.
    extension : str or None
        PostgreSQL extension the index needs, such as ``pg_trgm``.
    """

    dialects: tuple[str, ...] = ()
    extension: str | None = None


OMOP_CLUSTER_INDEX_INFO_KEY = "omop_cluster"
OMOP_INDEX_TIER_INFO_KEY = "omop_tier"
OMOP_INDEX_PURPOSE_INFO_KEY = "omop_purpose"
OMOP_INDEX_DIALECTS_INFO_KEY = "omop_dialects"
OMOP_INDEX_EXTENSION_INFO_KEY = "omop_extension"
INCLUDE_OPTIONAL_INDEXES_OPTION = "omop_include_optional_indexes"
OMOP_IDENTIFIER_MAX_LENGTH = 63

"""
Helper functions for defining indexes and table options in OMOP CDM ORM models.

Thin abstraction over SQLAlchemy `__table_args__` to support optional metadata 
(e.g. clustering, index tiers) that may only be applied in certain database backends.

Clustering directives are stored in the SQLAlchemy `info` dictionary and are
intended to be interpreted by external maintenance tooling rather than enforced
at table definition time.

Use maintenance cli to apply indices and clustering to existing tables.
"""


def _truncate_identifier(name: str, *, max_length: int = OMOP_IDENTIFIER_MAX_LENGTH) -> str:
    if len(name) <= max_length:
        return name

    digest = sha1(name.encode("utf-8")).hexdigest()[:8]
    return f"{name[: max_length - len(digest) - 1]}_{digest}"


def _index_column_name(column: ColumnLike) -> str:
    if isinstance(column, str):
        return column

    for attr_name in ("name", "key"):
        value = getattr(column, attr_name, None)
        if isinstance(value, str) and value:
            return value

    raise TypeError(f"Cannot derive index column name from {column!r}")


def omop_index_name(
    table_name: str,
    *columns: ColumnLike,
    unique: bool = False,
) -> str:
    prefix = "uq" if unique else "ix"
    parts = [prefix, table_name, *(_index_column_name(column) for column in columns)]
    return _truncate_identifier("_".join(parts))


def _creates_optional_index(
    ddl: BaseDDLElement,
    target: SchemaItem | str,
    bind: sa.Connection | None,
    tables: list[sa.Table] | None = None,
    state: object = None,
    **kw: object,
) -> bool:
    """``ddl_if`` condition: an optional index is created only on a connection that asks for it."""
    return bind is not None and bool(
        bind.get_execution_options().get(INCLUDE_OPTIONAL_INDEXES_OPTION)
    )


def include_optional_indexes(connection: sa.Connection) -> sa.Connection:
    """Mark *connection* so that creating or dropping an index includes optional indexes.

    Parameters
    ----------
    connection : sqlalchemy.Connection
        Connection that runs the DDL. The option is set on it in place.

    Returns
    -------
    sqlalchemy.Connection
        The same connection.
    """
    return connection.execution_options(**{INCLUDE_OPTIONAL_INDEXES_OPTION: True})


def index_tier(index: sa.Index) -> IndexTier:
    """Tier of an ORM index. Indexes built without :func:`omop_index` are default."""
    return IndexTier(index.info.get(OMOP_INDEX_TIER_INFO_KEY, IndexTier.DEFAULT))


def index_purpose(index: sa.Index) -> str | None:
    """Purpose text of an optional ORM index, or None."""
    return index.info.get(OMOP_INDEX_PURPOSE_INFO_KEY)


def index_requirements(index: sa.Index) -> IndexRequirements:
    """Dialect and extension requirements declared on an ORM index."""
    return IndexRequirements(
        dialects=tuple(index.info.get(OMOP_INDEX_DIALECTS_INFO_KEY, ())),
        extension=index.info.get(OMOP_INDEX_EXTENSION_INFO_KEY),
    )


def omop_index(
    table_or_name: str,
    *columns: ColumnLike,
    unique: bool = False,
    cluster: bool = False,
    name: str | None = None,
    tier: IndexTier = IndexTier.DEFAULT,
    purpose: str | None = None,
    dialects: tuple[str, ...] = (),
    extension: str | None = None,
    **index_kwargs: Any,
) -> sa.Index:
    """
    Construct a SQLAlchemy Index with optional OMOP-specific metadata.

    Parameters
    ----------
    table_or_name:
        Preferred usage: table name used to generate a standard index name.
        Legacy usage: explicit index name such as ``ix_person_gender_concept_id``.
    columns:
        Column names or SQLAlchemy column expressions.
    unique:
        Whether the index enforces uniqueness.
    cluster:
        If True, annotate the index as the preferred clustering index via
        the `info` dictionary. This does not apply clustering directly.
    name:
        Optional explicit index name override.
    tier:
        ``IndexTier.DEFAULT`` indexes are created with the table. ``IndexTier.OPTIONAL``
        indexes are skipped by ``create_all`` and built with ``indexes enable``.
    purpose:
        Short text saying what an optional index is for. Required for optional indexes.
    dialects:
        Dialect names an optional index can be created on. Empty means any dialect.
    extension:
        PostgreSQL extension an optional index needs.
    index_kwargs:
        Passed to ``sqlalchemy.Index``, for dialect options such as ``postgresql_using``.

    Returns
    -------
    sa.Index
        Configured SQLAlchemy Index object.

    Raises
    ------
    ValueError
        If an optional index has no purpose or is the cluster index, or if a default
        index declares a purpose, dialects or an extension.

    Notes
    -----
    Clustering is not applied automatically. The `info` flag is intended for
    downstream maintenance processes (e.g. PostgreSQL CLUSTER).
    """
    optional = tier is IndexTier.OPTIONAL
    if optional and not purpose:
        raise ValueError(f"Optional index on {table_or_name!r} needs a purpose.")
    if optional and cluster:
        raise ValueError(f"Optional index on {table_or_name!r} cannot be the cluster index.")
    if not optional and (purpose or dialects or extension):
        raise ValueError(
            f"Purpose, dialects and extension apply to optional indexes only: {table_or_name!r}."
        )
    if name is not None:
        index_name = name
    elif table_or_name.startswith(("ix_", "idx_", "uq_", "pk_")) and columns:
        index_name = table_or_name
    else:
        index_name = omop_index_name(
            table_or_name,
            *columns,
            unique=unique,
        )

    info: OmopInfoDict = {}
    if cluster:
        info[OMOP_CLUSTER_INDEX_INFO_KEY] = True
    if optional:
        info[OMOP_INDEX_TIER_INFO_KEY] = tier.value
        if purpose:
            info[OMOP_INDEX_PURPOSE_INFO_KEY] = purpose
        if dialects:
            info[OMOP_INDEX_DIALECTS_INFO_KEY] = dialects
        if extension:
            info[OMOP_INDEX_EXTENSION_INFO_KEY] = extension
    index = sa.Index(
        index_name,
        *columns,
        unique=unique,
        info=dict(info) or None,
        **index_kwargs,
    )
    if optional:
        index.ddl_if(callable_=_creates_optional_index)
    return index


def omop_primary_key_index_name(table_name: str) -> str:
    """
    Generate a conventional primary key index name.

    Parameters
    ----------
    table_name:
        Name of the table.

    Returns
    -------
    str
        Index name in the form ``pk_<table_name>``.
    """
    return _truncate_identifier(f"pk_{table_name}")


def omop_table_options(
    *,
    cluster_on: str | None = None,
) -> dict[str, object]:
    """
    Construct a `__table_args__` options dictionary with optional clustering metadata.

    Parameters
    ----------
    cluster_on:
        Name of the index to use for clustering. If None, no clustering metadata
        is included.

    Returns
    -------
    dict[str, object]
        Table options dictionary suitable for inclusion in `__table_args__`.

    Notes
    -----
    The clustering directive is stored in the `info` dictionary and must be
    applied by external tooling.
    """
    if cluster_on is None:
        return {}
    return {
        "info": {
            OMOP_CLUSTER_INDEX_INFO_KEY: cluster_on,
        }
    }


def _normalize_mapping(m: Mapping[Any, Any]) -> dict[str, object]:
    return {str(k): v for k, v in m.items()}


def merge_table_args(*parts: TableArg) -> tuple[TableArg, ...]:
    """
    Merge and normalize SQLAlchemy `__table_args__` components.

    This function accepts a mixture of:
    - Schema items (e.g. Index, Constraint)
    - Option dictionaries
    - Nested tuples of the above

    It performs the following transformations:
    - Flattens nested tuples
    - Merges multiple option dictionaries into a single dictionary
    - Merges `info` dictionaries separately to avoid overwriting
    - Preserves ordering of schema items
    - Appends the merged options dictionary (if any) as the final element

    Parameters
    ----------
    parts:
        Components of `__table_args__`, possibly nested.

    Returns
    -------
    tuple[TableArg, ...]
        Normalized tuple suitable for assignment to `__table_args__`.

    Notes
    -----
    - Only a single options dictionary is emitted in the result.
    - Later option values override earlier ones.
    - `info` dictionaries are merged shallowly.
    """
    items: list[TableArg] = []
    merged_options: dict[str, object] = {}
    merged_info: dict[str, object] = {}

    def consume(part: TableArg) -> None:
        # A Constraint/Index built from unresolved string column names
        # (e.g. PrimaryKeyConstraint("col_a")) has an empty .columns
        # collection and is falsy until it's attached to a Table,
        #  which would silently drop it from __table_args__.
        if part is None:
            return

        if isinstance(part, Mapping):
            options = _normalize_mapping(part)
            info = options.pop("info", None)
            if isinstance(info, Mapping):
                merged_info.update(_normalize_mapping(info))
            merged_options.update(_normalize_mapping(options))
            return

        if isinstance(part, tuple):
            for item in part:
                consume(item)
            return

        items.append(part)

    for part in parts:
        consume(part)

    if merged_info:
        merged_options["info"] = merged_info
    if merged_options:
        items.append(merged_options)

    return tuple(items)

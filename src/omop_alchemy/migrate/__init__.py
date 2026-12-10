"""Schema revisions of a CDM database and the checks that compare a database with the installed code.

Each database records its revision in a version table in the omop-alchemy
maintenance schema. A colocated deployment has one database and a split one
has two, each versioned on its own. Revisions are ``versions/NNNN_slug.py``
and use :mod:`omop_alchemy.migrate.steps`.
"""

from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path

from oa_configurator import (
    Bindable,
    ResolvedDatabase,
    create_db,
    open_connection,
    physical_schema_of,
)
from oa_configurator.migrations import MigrationSpec, ensure_revision
from orm_loader.helpers import Base

from ..config import MAINTENANCE_SCHEMA, maintenance_schema_claims
from ..errors import SchemaVersionError
from .steps import HOSTED_TAGS_EXTRA

__all__ = [
    "MIGRATE_COMMAND",
    "SPEC",
    "UPGRADE_HINT",
    "VERSION_TABLE",
    "check_schema_revision",
    "create_cdm_database",
    "database_is_new",
    "migration_extras",
]

MIGRATE_COMMAND = "omop-alchemy migrate"
UPGRADE_HINT = f"Run `{MIGRATE_COMMAND} upgrade`."
VERSION_TABLE = "omop_alchemy_alembic_version"


def _version_table_schema(bind: Bindable) -> str | None:
    return physical_schema_of(bind, schema_tag=MAINTENANCE_SCHEMA)


SPEC = MigrationSpec(
    name="CDM database",
    versions=Path(__file__).parent / "versions",
    version_table=VERSION_TABLE,
    version_table_schema=_version_table_schema,
)


def migration_extras(hosted_tags: Iterable[str]) -> dict[str, frozenset[str]]:
    """Extras for a migration run on a database that hosts *hosted_tags*."""
    return {HOSTED_TAGS_EXTRA: frozenset(hosted_tags)}


def database_is_new(bind: Bindable) -> bool:
    """Whether none of the ORM-managed tables exist yet on *bind*'s database.

    Only schemas the bind claims are looked at, so a table of a role another
    database hosts does not count.
    """
    import omop_alchemy.cdm.model  # noqa: F401

    from ..maintenance.tables import all_table_names

    names_by_tag: dict[str, set[str]] = {}
    for table in Base.metadata.tables.values():
        if table.schema is not None:
            names_by_tag.setdefault(table.schema, set()).add(table.name)
    with open_connection(bind) as connection:
        return not any(
            names
            & all_table_names(connection, schema=physical_schema_of(connection, schema_tag=tag))
            for tag, names in names_by_tag.items()
        )


def check_schema_revision(bind: Bindable, *, writable: bool) -> None:
    """Refuse a database whose revision is not the head of the installed omop-alchemy.

    A database with no tables yet is stamped with head when it is opened for writing.

    Parameters
    ----------
    bind : Engine, Connection or Session
        One database of a CDM deployment.
    writable : bool
        Whether the caller may write. Only a writer stamps a new database.

    Raises
    ------
    SchemaVersionError
        If the database is unversioned but holds tables, behind head, or ahead of it.
    """
    ensure_revision(
        SPEC,
        bind,
        is_new=database_is_new,
        hint=UPGRADE_HINT,
        writable=writable,
        error=SchemaVersionError,
    )


def create_cdm_database(resolved: ResolvedDatabase, *, bindable: Bindable | None = None) -> None:
    """Create every ORM-managed table and record the current schema revision on each database.

    Parameters
    ----------
    resolved : ResolvedDatabase
        The CDM database to create. A split deployment creates and records both databases.
    bindable : Engine, Connection or Session, optional
        The caller's own bind, required for an ephemeral database. It must come
        from ``create_cdm_engines()`` so it claims the maintenance schema.
    """
    import omop_alchemy.cdm.model  # noqa: F401

    create_db(
        resolved,
        Base.metadata,
        bindable=bindable,
        schema_claims=maintenance_schema_claims(),
        migrations=[SPEC],
    )

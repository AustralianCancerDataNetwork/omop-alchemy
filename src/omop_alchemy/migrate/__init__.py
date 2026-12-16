"""Schema revisions of a CDM database and the checks that compare a database with the installed code.

Each schema that hosts a CDM role records its revision in a version table of
its own. A colocated deployment usually has one such schema. A split one has
the vocabulary in another schema, on another database or on the same one, and
each schema is versioned on its own. Revisions are ``versions/NNNN_slug.py``
and use :mod:`omop_alchemy.migrate.steps`.
"""

from __future__ import annotations

from pathlib import Path

from oa_configurator import (
    Bindable,
    ResolvedDatabase,
    Role,
    create_db,
    open_connection,
)
from oa_configurator.migrations import MigrationSpec, SpecAtSchema, ensure_revision
from orm_loader.helpers import Base

from ..config import maintenance_schema_claims
from ..errors import SchemaVersionError

__all__ = [
    "MIGRATE_COMMAND",
    "SPEC",
    "UPGRADE_HINT",
    "check_schema_revision",
    "create_cdm_database",
    "database_is_new",
]

MIGRATE_COMMAND = "omop-alchemy migrate"
UPGRADE_HINT = f"Run `{MIGRATE_COMMAND} upgrade`."

SPEC = MigrationSpec(
    name="CDM database",
    versions=Path(__file__).parent / "versions",
    version_table="omop_alchemy_alembic_version",
    schema_tags=frozenset(Role),
)


def database_is_new(bind: Bindable, spec_at_schema: SpecAtSchema) -> bool:
    """Whether none of the ORM-managed tables of the roles one schema hosts exist yet.

    Parameters
    ----------
    bind : Engine, Connection or Session
        One database of a CDM deployment.
    spec_at_schema : SpecAtSchema
        The spec at the schema to look at, with the roles it hosts.
    """
    import omop_alchemy.cdm.model  # noqa: F401

    from ..maintenance.tables import all_table_names

    names = {
        table.name for table in Base.metadata.tables.values() if table.schema in spec_at_schema.tags
    }
    with open_connection(bind) as connection:
        return not names & all_table_names(connection, schema=spec_at_schema.schema)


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

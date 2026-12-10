"""Building blocks for revisions on a CDM database.

A revision runs once per database, and a split deployment has two. Each step
acts only on tables whose schema tag the running database hosts, resolves the
tag to a physical schema, and skips a change the database already has, so a
database created at a later layout can still replay every revision.
"""

from __future__ import annotations

import sqlalchemy as sa
from oa_configurator.migrations import (
    add_column_if_missing as _add_column_if_missing,
)
from oa_configurator.migrations import (
    create_table_if_missing as _create_table_if_missing,
)
from oa_configurator.migrations import (
    revision_extra,
    revision_schema,
)

__all__ = [
    "HOSTED_TAGS_EXTRA",
    "add_column_if_missing",
    "create_table_if_missing",
    "hosts",
]

HOSTED_TAGS_EXTRA = "hosted_tags"


def hosts(schema_tag: str) -> bool:
    """Whether the database being migrated hosts the tables of *schema_tag*."""
    return schema_tag in revision_extra(HOSTED_TAGS_EXTRA)


def create_table_if_missing(
    table_name: str, *columns: sa.schema.SchemaItem, schema_tag: str
) -> None:
    """Create *table_name* under *schema_tag* unless it exists or another database hosts the tag."""
    if hosts(schema_tag):
        _create_table_if_missing(table_name, *columns, schema=revision_schema(schema_tag))


def add_column_if_missing(table_name: str, column: sa.Column, *, schema_tag: str) -> None:
    """Add *column* to *table_name* under *schema_tag* unless it has it or another database hosts the tag."""
    if hosts(schema_tag):
        _add_column_if_missing(table_name, column, schema=revision_schema(schema_tag))

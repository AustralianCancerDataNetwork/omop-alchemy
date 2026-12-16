"""Building blocks for revisions on a CDM database.

A revision runs once in each schema that hosts a CDM role, and a split
deployment has several. Each step acts only on tables whose schema tag the
running schema hosts, resolves the tag to a physical schema, and skips a change
the database already has, so a database created at a later layout can still
replay every revision.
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
    hosts,
    revision_schema,
)

__all__ = [
    "add_column_if_missing",
    "create_table_if_missing",
]


def create_table_if_missing(
    table_name: str, *columns: sa.schema.SchemaItem, schema_tag: str
) -> None:
    """Create ``table_name`` under ``schema_tag`` unless it exists or another schema hosts the tag."""
    if hosts(schema_tag):
        _create_table_if_missing(table_name, *columns, schema=revision_schema(schema_tag))


def add_column_if_missing(table_name: str, column: sa.Column, *, schema_tag: str) -> None:
    """Add ``column`` to ``table_name`` under ``schema_tag`` unless it has it or another schema hosts the tag."""
    if hosts(schema_tag):
        _add_column_if_missing(table_name, column, schema=revision_schema(schema_tag))

"""Remove the columns source_to_concept_map has beyond the CDM specification."""

import sqlalchemy as sa
from alembic import op
from oa_configurator import Role
from oa_configurator.migrations import (
    MigrationError,
    drop_column_if_exists,
    has_column,
    has_table,
    hosts,
    revision_schema,
)

revision = "0002"
down_revision = "0001"


def upgrade() -> None:
    """Drop ``start_date``, ``start_datetime``, ``end_date`` and ``end_datetime``.

    The drop is refused while ``start_datetime``, ``end_date`` or ``end_datetime``
    holds a value, because nothing in omop-alchemy writes them. ``start_date`` is
    required by the old layout, so it is not checked.
    """
    tag = Role.VOCAB.value
    table_name = "source_to_concept_map"
    if not hosts(tag) or not has_table(table_name, schema_tag=tag):
        return
    optional = [
        name
        for name in ("start_datetime", "end_date", "end_datetime")
        if has_column(table_name, name, schema_tag=tag)
    ]
    if optional:
        table = sa.table(table_name, *map(sa.column, optional), schema=revision_schema(tag))
        used = op.get_bind().scalar(
            sa.select(sa.func.count())
            .select_from(table)
            .where(sa.or_(*(table.c[name].is_not(None) for name in optional)))
        )
        if used:
            raise MigrationError(
                f"{used} rows of {table_name} have a value in {', '.join(optional)}. "
                "Back them up and clear them before upgrading, or the values are lost."
            )
    for name in ("start_date", *optional):
        drop_column_if_exists(table_name, name, schema_tag=tag)

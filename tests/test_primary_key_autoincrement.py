"""CDM keys are supplied by the ETL or vocabulary files, so no table numbers its own rows."""

from __future__ import annotations

import pytest
import sqlalchemy as sa
from orm_loader.helpers import Base
from sqlalchemy.dialects import postgresql
from sqlalchemy.schema import CreateTable

import omop_alchemy.cdm.model  # noqa: F401

TABLES = sorted(Base.metadata.tables.values(), key=lambda table: table.fullname)


def test_cdm_tables_are_registered():
    assert {"person", "concept", "episode"} <= {table.name for table in TABLES}


@pytest.mark.parametrize("table", TABLES, ids=lambda table: table.fullname)
def test_no_table_has_an_autoincrement_key(table: sa.Table):
    assert table.autoincrement_column is None


def test_postgres_ddl_has_no_serial_key():
    ddl = "".join(str(CreateTable(table).compile(dialect=postgresql.dialect())) for table in TABLES)

    assert "SERIAL" not in ddl.upper()

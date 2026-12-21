import csv
from collections import defaultdict
from typing import cast

import pytest
import sqlalchemy as sa
from orm_loader.helpers import Base

import omop_alchemy.cdm.model  # noqa: F401
from omop_alchemy.cdm.base import CDMTableBase
from omop_alchemy.cdm.specification import FIELD_LEVEL_CSV


def _specified_columns() -> dict[str, set[str]]:
    """Columns of every table in the bundled field-level specification."""
    columns: defaultdict[str, set[str]] = defaultdict(set)
    with FIELD_LEVEL_CSV.open("r", encoding="utf-8-sig") as handle:
        for row in csv.DictReader(handle):
            columns[row["cdmTableName"].lower()].add(row["cdmFieldName"].lower())
    return dict(columns)


def _modelled_columns() -> dict[str, set[str]]:
    """Columns of every ORM table that is a CDM table."""
    tables = (
        cast(sa.Table, mapper.local_table)
        for mapper in Base.registry.mappers
        if issubclass(mapper.class_, CDMTableBase)
    )
    return {table.name: {column.name for column in table.columns} for table in tables}


def test_every_cdm_table_is_specified_and_modelled() -> None:
    assert set(_modelled_columns()) == set(_specified_columns())


@pytest.mark.parametrize("table_name", sorted(_specified_columns()))
def test_model_columns_match_the_specification(table_name: str) -> None:
    assert _modelled_columns()[table_name] == _specified_columns()[table_name]

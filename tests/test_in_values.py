"""in_values sends a value list as one bind parameter on every dialect."""

from __future__ import annotations

from typing import Any

import pytest
import sqlalchemy as sa
from sqlalchemy import event
from sqlalchemy.dialects import mysql, postgresql, sqlite
from sqlalchemy.exc import CompileError

from omop_alchemy.cdm.model.vocabulary import Concept
from omop_alchemy.cross_database import cdm_sessionmaker, filter_by_keys
from omop_alchemy.statements import in_values

from .conftest import SplitSQLite

# Above PostgreSQL's 65,535 bind-parameter cap and SQLite's default 32,766.
MANY = 70_000

probe = sa.Table(
    "in_values_probe",
    sa.MetaData(),
    sa.Column("concept_id", sa.Integer, primary_key=True),
    sa.Column("domain_id", sa.String),
)


def _count(connection: sa.Connection, condition: Any) -> int:
    return connection.execute(
        sa.select(sa.func.count()).select_from(probe).where(condition)
    ).scalar_one()


def _check_membership(connection: sa.Connection) -> None:
    probe.create(connection)
    connection.execute(
        sa.insert(probe),
        [{"concept_id": i, "domain_id": "Drug" if i % 2 else "Condition"} for i in range(1000)],
    )
    statements: list[Any] = []

    def capture(_connection, _cursor, _statement, parameters, _context, _many):
        statements.append(parameters)

    event.listen(connection, "before_cursor_execute", capture)
    try:
        assert _count(connection, in_values(probe.c.concept_id, range(MANY))) == 1000
    finally:
        event.remove(connection, "before_cursor_execute", capture)
    assert len(statements[-1]) == 1

    assert _count(connection, in_values(probe.c.concept_id, [1, 1, 2])) == 2
    assert _count(connection, in_values(probe.c.domain_id, ["Drug"])) == 500
    assert _count(connection, in_values(probe.c.concept_id, [])) == 0
    assert _count(connection, ~in_values(probe.c.concept_id, [1, 2])) == 998


def test_sqlite_sends_one_parameter_past_the_bind_limit(fresh_engine: sa.Engine):
    with fresh_engine.connect() as connection:
        _check_membership(connection)


@pytest.mark.postgresql
@pytest.mark.db_dialect
def test_postgres_sends_one_parameter_past_the_bind_limit(pg_db):
    _check_membership(pg_db.connection)


@pytest.mark.duckdb
@pytest.mark.db_dialect
def test_duckdb_sends_one_parameter_past_the_bind_limit(fresh_duckdb_engine: sa.Engine):
    with fresh_duckdb_engine.connect() as connection:
        _check_membership(connection)


@pytest.mark.parametrize("dialect", [postgresql.dialect(), sqlite.dialect()], ids=["pg", "sqlite"])
def test_statement_text_does_not_depend_on_the_list_length(dialect: sa.Dialect):
    def text(values: list[int]) -> str:
        return str(
            sa.select(probe).where(in_values(probe.c.concept_id, values)).compile(dialect=dialect)
        )

    assert text([1]) == text(list(range(500)))


def test_default_dialect_renders_an_in_list():
    assert "IN" in str(in_values(probe.c.concept_id, [1, 2]))


def test_unsupported_dialect_is_rejected():
    statement = sa.select(probe).where(in_values(probe.c.concept_id, [1]))
    with pytest.raises(CompileError, match="mysql"):
        statement.compile(dialect=mysql.dialect())


def test_compiled_statement_is_cached_and_values_are_not(fresh_engine: sa.Engine):
    probe.create(fresh_engine)
    with fresh_engine.begin() as connection:
        connection.execute(sa.insert(probe), [{"concept_id": i} for i in range(10)])
        counts = [
            _count(connection, in_values(probe.c.concept_id, values))
            for values in ([1, 2, 3], [], list(range(10)), [4])
        ]
    assert counts == [3, 0, 10, 1]
    first = sa.select(probe).where(in_values(probe.c.concept_id, [1]))
    second = sa.select(probe).where(in_values(probe.c.concept_id, [1, 2, 3]))
    assert first._generate_cache_key() == second._generate_cache_key()


def test_orm_attribute_keeps_its_entity():
    query = sa.select(Concept).where(in_values(Concept.concept_id, [1]))
    assert query.column_descriptions[0]["entity"] is Concept


def test_filter_by_keys_inlines_more_keys_than_the_bind_limit(sqlite_split: SplitSQLite):
    metadata = sa.MetaData()
    keys = sa.Table("keys", metadata, sa.Column("id", sa.Integer), schema="vocab")
    rows = sa.Table("rows", metadata, sa.Column("id", sa.Integer), schema="primary")
    keys.create(sqlite_split.vocab)
    rows.create(sqlite_split.primary)
    with sqlite_split.vocab.begin() as connection:
        connection.execute(sa.insert(keys), [{"id": i} for i in range(MANY)])
    with sqlite_split.primary.begin() as connection:
        connection.execute(sa.insert(rows), [{"id": i} for i in range(MANY + 5)])
    sessions = cdm_sessionmaker(
        sqlite_split.resolved, primary=sqlite_split.primary, vocab=sqlite_split.vocab
    )
    with sessions() as session:
        predicate = filter_by_keys(rows.c.id, keys_select=sa.select(keys.c.id), session=session)
        assert session.scalar(sa.select(sa.func.count()).select_from(rows).where(predicate)) == MANY

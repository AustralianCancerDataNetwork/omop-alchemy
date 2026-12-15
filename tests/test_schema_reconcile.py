from collections.abc import Iterator
from datetime import date
from typing import NamedTuple

import pytest
import sqlalchemy as sa
import sqlalchemy.orm as so
from oa_configurator import (
    UNRECOGNIZED_TYPE,
    ResolvedCDMDatabase,
    Role,
    physical_schema_of,
    qualified,
)
from oa_configurator.testing import DIALECT_PARAMS, isolated_test_schema, scoped_test_schema
from sqlalchemy.exc import SAWarning

from omop_alchemy.backends.sqlite import SQLiteBackend
from omop_alchemy.cdm.base.indexing import omop_index_name
from omop_alchemy.cdm.model.clinical import Person
from omop_alchemy.cdm.model.structural.episode import Episode
from omop_alchemy.cdm.model.vocabulary import Concept, Concept_Class, Domain, Vocabulary
from omop_alchemy.maintenance._cli_utils import Status
from omop_alchemy.maintenance.cli_indexes import _manage_indexes
from omop_alchemy.maintenance.cli_schema import _create_missing_tables
from omop_alchemy.maintenance.cli_schema_reconcile import is_blocking_issue, reconcile_schema
from omop_alchemy.maintenance.context import MaintenanceContext
from tests.conftest import require_cdm

PERSON_GENDER_INDEX = omop_index_name("person", "gender_concept_id")
EPISODE_PERSON_INDEX = omop_index_name("episode", "person_id")


class _ReconcileEngine(NamedTuple):
    engine: sa.Engine
    resolved: ResolvedCDMDatabase


@pytest.fixture(params=DIALECT_PARAMS)
def reconcile_engine(request) -> Iterator[_ReconcileEngine]:
    """Every OMOP table created, indexed, and clustered, on Postgres, SQLite,
    and DuckDB.

    _manage_indexes(enable=True) is required on Postgres: _create_missing_tables()
    alone creates indexes but never physically CLUSTERs them, so a fresh
    database would otherwise report false cluster drift. It's a harmless
    no-op for clustering on SQLite/DuckDB.

    Notes
    -----
    DIALECT_PARAMS marks each param directly, since the postgresql param's
    dynamic request.getfixturevalue("pg_db") call is invisible
    to pytest's usual fixturenames-based auto-detection.
    """
    if request.param == "postgresql":
        pg_db = request.getfixturevalue("pg_db")
        with scoped_test_schema(pg_db.resolved, prefix="reconcile") as scoped:
            _create_missing_tables(
                MaintenanceContext(
                    resolved=require_cdm(scoped.resolved),
                    engine=scoped.engine,
                    vocab_engine=scoped.engine,
                )
            )
            _manage_indexes(
                MaintenanceContext(
                    resolved=require_cdm(scoped.resolved),
                    engine=scoped.engine,
                    vocab_engine=scoped.engine,
                ),
                enable=True,
            )
            yield _ReconcileEngine(scoped.engine, require_cdm(scoped.resolved))
            return
    if request.param == "duckdb":
        engine = request.getfixturevalue("fresh_duckdb_engine")
        resolved = request.getfixturevalue("fresh_duckdb_resolved")
    else:
        engine = request.getfixturevalue("fresh_engine")
        resolved = request.getfixturevalue("fresh_resolved")
    _create_missing_tables(
        MaintenanceContext(resolved=resolved, engine=engine, vocab_engine=engine)
    )
    _manage_indexes(
        MaintenanceContext(resolved=resolved, engine=engine, vocab_engine=engine), enable=True
    )
    yield _ReconcileEngine(engine, resolved)


@pytest.fixture
def fresh_reconcile_engine(fresh_engine, fresh_resolved) -> _ReconcileEngine:
    """fresh_engine with every OMOP table already created.

    SQLite-only, unlike reconcile_engine above: the tests using this
    fixture monkeypatch SQLiteBackend.get_clustered_index_name directly to
    simulate a physical CLUSTER state, since SQLite has no real clustering
    to test against at all (CLUSTER is a genuine Postgres-only physical
    operation). Parametrizing these onto Postgres would need a real CLUSTER
    call, not a mock swap, so they stay a separate, SQLite-specific fixture.
    """
    _create_missing_tables(
        MaintenanceContext(resolved=fresh_resolved, engine=fresh_engine, vocab_engine=fresh_engine)
    )
    return _ReconcileEngine(fresh_engine, fresh_resolved)


def _person_gender_issues(report):
    return [
        issue
        for issue in report.issues
        if issue.table_name == "person"
        and issue.component == "index"
        and (issue.object_name == PERSON_GENDER_INDEX or issue.actual == "idx_gender")
    ]


def test_reconcile_schema_reports_no_drift_on_fresh_database(reconcile_engine):
    """Checks the whole schema to catch a dialect-specific type reflection mismatch."""
    engine, resolved = reconcile_engine
    report = reconcile_schema(
        MaintenanceContext(resolved=resolved, engine=engine, vocab_engine=engine)
    )

    person_result = next(r for r in report.table_results if r.table_name == "person")
    assert person_result.status == "matched"
    assert person_result.issue_count == 0

    blocking = [issue for issue in report.issues if is_blocking_issue(issue)]
    assert blocking == []


def test_reconcile_schema_reports_renamed_for_foreign_named_equivalent_index(reconcile_engine):
    engine, resolved = reconcile_engine
    with engine.begin() as connection:
        connection.exec_driver_sql(
            f"DROP INDEX {qualified(connection, PERSON_GENDER_INDEX, physical_schema=physical_schema_of(connection, schema_tag=Role.PRIMARY))}"
        )
        connection.exec_driver_sql(
            f"CREATE INDEX idx_gender ON {qualified(connection, 'person', physical_schema=physical_schema_of(connection, schema_tag=Role.PRIMARY))} (gender_concept_id)"
        )

    report = reconcile_schema(
        MaintenanceContext(resolved=resolved, engine=engine, vocab_engine=engine)
    )
    issues = _person_gender_issues(report)

    assert len(issues) == 1
    issue = issues[0]
    assert issue.status == "renamed"
    assert issue.expected == PERSON_GENDER_INDEX
    assert issue.actual == "idx_gender"


def test_reconcile_schema_renamed_index_does_not_flip_table_to_drifted(reconcile_engine):
    engine, resolved = reconcile_engine
    with engine.begin() as connection:
        connection.exec_driver_sql(
            f"DROP INDEX {qualified(connection, PERSON_GENDER_INDEX, physical_schema=physical_schema_of(connection, schema_tag=Role.PRIMARY))}"
        )
        connection.exec_driver_sql(
            f"CREATE INDEX idx_gender ON {qualified(connection, 'person', physical_schema=physical_schema_of(connection, schema_tag=Role.PRIMARY))} (gender_concept_id)"
        )

    report = reconcile_schema(
        MaintenanceContext(resolved=resolved, engine=engine, vocab_engine=engine)
    )
    person_result = next(r for r in report.table_results if r.table_name == "person")

    assert person_result.status == "matched"
    assert person_result.issue_count == 0
    assert person_result.detail == "No differences detected."


@pytest.mark.duckdb
@pytest.mark.db_dialect
def test_reconcile_schema_catches_deferred_fk_violation_on_duckdb(
    fresh_duckdb_engine, fresh_duckdb_resolved
):
    """Deferred FK for self-referential episode.episode_parent_id."""
    engine, resolved = fresh_duckdb_engine, fresh_duckdb_resolved
    _create_missing_tables(
        MaintenanceContext(resolved=resolved, engine=engine, vocab_engine=engine),
        vocabulary_included=True,
    )

    with so.Session(engine) as session:
        session.add(Domain(domain_id="Episode", domain_name="Episode", domain_concept_id=0))
        session.add(
            Vocabulary(vocabulary_id="Episode", vocabulary_name="Episode", vocabulary_concept_id=0)
        )
        session.add(
            Concept_Class(
                concept_class_id="Episode", concept_class_name="Episode", concept_class_concept_id=0
            )
        )
        session.commit()
        session.add(
            Concept(
                concept_id=0,
                concept_name="test",
                domain_id="Episode",
                vocabulary_id="Episode",
                concept_class_id="Episode",
                concept_code="x",
                valid_start_date=date(2000, 1, 1),
                valid_end_date=date(2000, 1, 1),
            )
        )
        session.commit()
        session.add(
            Person(
                person_id=1,
                gender_concept_id=0,
                year_of_birth=2000,
                race_concept_id=0,
                ethnicity_concept_id=0,
            )
        )
        session.commit()
        session.add(
            Episode(
                episode_id=1,
                person_id=1,
                episode_start_date=date(2020, 1, 1),
                episode_concept_id=0,
                episode_object_concept_id=0,
                episode_type_concept_id=0,
                episode_parent_id=999,
            )
        )
        session.commit()

    report = reconcile_schema(
        MaintenanceContext(resolved=resolved, engine=engine, vocab_engine=engine),
        vocabulary_included=True,
    )
    episode_fk_issues = [
        issue
        for issue in report.issues
        if issue.table_name == "episode" and issue.component == "foreign_key"
    ]

    assert len(episode_fk_issues) == 1
    issue = episode_fk_issues[0]
    assert issue.status == "mismatch"
    assert issue.actual is not None
    assert "orphaned" in issue.actual


@pytest.mark.postgresql
@pytest.mark.db_dialect
def test_reconcile_schema_reports_relocated_when_table_found_in_another_schema(pg_db, pg_engine):
    """A table missing from its expected schema but physically present under
    a different one reports RELOCATED, not a plain MISSING.
    """
    with (
        scoped_test_schema(pg_db.resolved, prefix="reconcile_relocated_a") as scoped,
        isolated_test_schema(pg_engine, prefix="reconcile_relocated_b") as schema_b,
    ):
        engine, resolved = scoped.engine, scoped.resolved
        # vocabulary_included defaults to True: person's gender_concept_id FK
        # targets a vocab table, so excluding vocab here would leave that FK
        # unresolved and person itself blocked from creation.
        _create_missing_tables(
            MaintenanceContext(resolved=require_cdm(resolved), engine=engine, vocab_engine=engine)
        )
        with engine.begin() as connection:
            connection.exec_driver_sql(
                f'ALTER TABLE "{scoped.schemas[Role.PRIMARY]}".person SET SCHEMA "{schema_b}"'
            )

        report = reconcile_schema(
            MaintenanceContext(resolved=require_cdm(resolved), engine=engine, vocab_engine=engine)
        )

        person_result = next(r for r in report.table_results if r.table_name == "person")
        assert person_result.status == "relocated"
        person_issue = next(
            i for i in report.issues if i.table_name == "person" and i.component == "table"
        )
        assert person_issue.status == "relocated"
        # public may also legitimately carry a person table from an
        # unrelated database/test, so assert schema_b is among the
        # relocated schemas rather than the only one reported.
        assert person_issue.actual is not None
        assert schema_b in person_issue.actual.split(", ")
        assert is_blocking_issue(person_issue)


@pytest.mark.postgresql
@pytest.mark.db_dialect
def test_reconcile_schema_with_resolved_qualifies_each_table_to_its_own_role_schema(pg_db):
    """A clinical table, a vocab table, and a results table each live in a
    genuinely different physical schema. Passing resolved must compare each
    against its own schema, not one blanket db_schema value, or the vocab
    and results tables report false drift here.
    """
    with scoped_test_schema(
        pg_db.resolved, prefix="reconcile_three", split_roles=[Role.VOCAB, Role.RESULTS]
    ) as scoped:
        engine, resolved = scoped.engine, scoped.resolved
        _create_missing_tables(
            MaintenanceContext(resolved=require_cdm(resolved), engine=engine, vocab_engine=engine)
        )
        _manage_indexes(
            MaintenanceContext(resolved=require_cdm(resolved), engine=engine, vocab_engine=engine),
            enable=True,
            vocabulary_included=True,
        )

        report = reconcile_schema(
            MaintenanceContext(resolved=require_cdm(resolved), engine=engine, vocab_engine=engine),
            vocabulary_included=True,
        )

        checked_components = {"table", "column", "primary_key", "foreign_key", "cluster", "index"}
        for table_name in ("person", "concept", "observation_period"):
            issues = [
                issue
                for issue in report.issues
                if issue.table_name == table_name and issue.component in checked_components
            ]
            assert issues == [], (table_name, issues)


@pytest.mark.postgresql
@pytest.mark.db_dialect
def test_reconcile_schema_catches_genuine_drift_in_a_functional_index(pg_db):
    """concept's ix_concept_concept_name_lower (a functional index,
    lower(concept_name)) reports no drift when unchanged, and a real
    MISMATCH when its live expression is deliberately altered. Proves the
    normalization process compares signatures rather than just silencing the check.
    """
    with scoped_test_schema(pg_db.resolved, prefix="reconcile_functional_index") as scoped:
        engine, resolved = scoped.engine, scoped.resolved
        _create_missing_tables(
            MaintenanceContext(resolved=require_cdm(resolved), engine=engine, vocab_engine=engine)
        )

        def _index_issues(report):
            return [
                issue
                for issue in report.issues
                if issue.table_name == "concept"
                and issue.object_name == "ix_concept_concept_name_lower"
            ]

        report = reconcile_schema(
            MaintenanceContext(resolved=require_cdm(resolved), engine=engine, vocab_engine=engine),
            vocabulary_included=True,
        )
        assert _index_issues(report) == []

        with engine.begin() as connection:
            connection.exec_driver_sql(
                f"DROP INDEX {qualified(connection, 'ix_concept_concept_name_lower', physical_schema=physical_schema_of(connection, schema_tag=Role.PRIMARY))}"
            )
            connection.exec_driver_sql(
                f"CREATE INDEX ix_concept_concept_name_lower ON {qualified(connection, 'concept', physical_schema=physical_schema_of(connection, schema_tag=Role.PRIMARY))} (upper(concept_name))"
            )

        report = reconcile_schema(
            MaintenanceContext(resolved=require_cdm(resolved), engine=engine, vocab_engine=engine),
            vocabulary_included=True,
        )
        issues = _index_issues(report)
        assert len(issues) == 1
        assert issues[0].status == "mismatch"


@pytest.mark.postgresql
@pytest.mark.db_dialect
def test_reconcile_schema_warns_that_an_unrecognized_column_type_was_not_compared(pg_db):
    """A column whose database type SQLAlchemy does not know reflects as NullType.
    Its type cannot be compared, so it is reported as a nonblocking warning, not
    as a crash or a mismatch.
    """
    with scoped_test_schema(pg_db.resolved, prefix="reconcile_unrecognized_type") as scoped:
        engine, resolved = scoped.engine, scoped.resolved
        context = MaintenanceContext(
            resolved=require_cdm(resolved), engine=engine, vocab_engine=engine
        )
        _create_missing_tables(context)
        with engine.begin() as connection:
            person = qualified(
                connection,
                "person",
                physical_schema=physical_schema_of(connection, schema_tag=Role.PRIMARY),
            )
            connection.exec_driver_sql(f"ALTER TABLE {person} DROP COLUMN person_source_value")
            connection.exec_driver_sql(f"ALTER TABLE {person} ADD COLUMN person_source_value point")

        with pytest.warns(SAWarning, match="Did not recognize type"):
            report = reconcile_schema(context)

        issues = [
            issue
            for issue in report.issues
            if issue.table_name == "person"
            and issue.component == "column"
            and issue.object_name == "person_source_value"
        ]
        assert len(issues) == 1
        assert issues[0].status == Status.WARNING
        assert issues[0].expected == "varchar(50)"
        assert issues[0].actual == UNRECOGNIZED_TYPE
        assert "not compared" in issues[0].detail
        assert not is_blocking_issue(issues[0])


def test_is_blocking_issue_excludes_renamed_only():
    from omop_alchemy.maintenance._cli_utils import Status
    from omop_alchemy.maintenance.cli_schema_reconcile import ReconciliationIssue
    from omop_alchemy.maintenance.tables import TableCategory

    renamed = ReconciliationIssue(
        table_name="person",
        category=TableCategory.CLINICAL,
        component="index",
        object_name=PERSON_GENDER_INDEX,
        status=Status.RENAMED,
        expected=PERSON_GENDER_INDEX,
        actual="idx_gender",
        detail="...",
    )
    missing = ReconciliationIssue(
        table_name="person",
        category=TableCategory.CLINICAL,
        component="index",
        object_name=PERSON_GENDER_INDEX,
        status=Status.MISSING,
        expected=PERSON_GENDER_INDEX,
        actual=None,
        detail="...",
    )
    assert is_blocking_issue(renamed) is False
    assert is_blocking_issue(missing) is True


def test_reconcile_schema_cluster_check_reports_renamed_for_foreign_cluster_index(
    fresh_reconcile_engine, monkeypatch
):
    """A table physically clustered on a foreign-named equivalent of the ORM's
    cluster index (e.g. captured/restored under its original name by
    _manage_indexes()) must report a 'renamed' cluster issue, not 'mismatch'."""
    engine, resolved = fresh_reconcile_engine
    with engine.begin() as connection:
        connection.exec_driver_sql(f"DROP INDEX {EPISODE_PERSON_INDEX}")
        connection.exec_driver_sql("CREATE INDEX idx_episode_person ON episode (person_id)")

    monkeypatch.setattr(
        SQLiteBackend,
        "get_clustered_index_name",
        lambda self, conn, table_name, schema_tag=None: (
            "idx_episode_person" if table_name == "episode" else None
        ),
    )

    report = reconcile_schema(
        MaintenanceContext(resolved=resolved, engine=engine, vocab_engine=engine)
    )
    episode_result = next(r for r in report.table_results if r.table_name == "episode")
    cluster_issues = [
        issue
        for issue in report.issues
        if issue.table_name == "episode" and issue.component == "cluster"
    ]

    assert len(cluster_issues) == 1
    assert cluster_issues[0].status == "renamed"
    assert cluster_issues[0].expected == EPISODE_PERSON_INDEX
    assert cluster_issues[0].actual == "idx_episode_person"
    assert episode_result.status == "matched"


def test_reconcile_schema_cluster_check_still_reports_real_mismatch(
    fresh_reconcile_engine, monkeypatch
):
    """A genuinely different physical cluster state (not just a foreign-named
    equivalent) must still be reported as drift."""
    engine, resolved = fresh_reconcile_engine

    monkeypatch.setattr(
        SQLiteBackend,
        "get_clustered_index_name",
        lambda self, conn, table_name, schema_tag=None: (
            "some_unrelated_index" if table_name == "episode" else None
        ),
    )

    report = reconcile_schema(
        MaintenanceContext(resolved=resolved, engine=engine, vocab_engine=engine)
    )
    episode_result = next(r for r in report.table_results if r.table_name == "episode")
    cluster_issues = [
        issue
        for issue in report.issues
        if issue.table_name == "episode" and issue.component == "cluster"
    ]

    assert len(cluster_issues) == 1
    assert cluster_issues[0].status == "mismatch"
    assert episode_result.status == "drifted"


def test_reconcile_schema_cluster_check_reports_renamed_for_pk_based_cluster_target(
    fresh_reconcile_engine, monkeypatch
):
    """person's cluster target is the primary key's own index ("pk_person"),
    not a declared secondary index, unlike episode. The official OHDSI CDM
    DDL always clusters such tables on a separate, non-unique index instead
    (e.g. "idx_person_id"). This must still report 'renamed', not
    'mismatch', and the same physical index must not also be flagged as an
    unexpected plain index. Both are the same latent bug: the cluster
    target's equivalence check assumes the PK's own uniqueness applies to
    whatever physically serves as the cluster index, and isn't shared with
    the general index-diffing pass."""
    engine, resolved = fresh_reconcile_engine
    with engine.begin() as connection:
        connection.exec_driver_sql("CREATE INDEX idx_person_id ON person (person_id)")

    monkeypatch.setattr(
        SQLiteBackend,
        "get_clustered_index_name",
        lambda self, conn, table_name, schema_tag=None: (
            "idx_person_id" if table_name == "person" else None
        ),
    )

    report = reconcile_schema(
        MaintenanceContext(resolved=resolved, engine=engine, vocab_engine=engine)
    )
    person_result = next(r for r in report.table_results if r.table_name == "person")
    person_issues = [issue for issue in report.issues if issue.table_name == "person"]
    cluster_issues = [issue for issue in person_issues if issue.component == "cluster"]
    unexpected_index_issues = [
        issue
        for issue in person_issues
        if issue.component == "index" and issue.object_name == "idx_person_id"
    ]

    assert len(cluster_issues) == 1
    assert cluster_issues[0].status == "renamed"
    assert cluster_issues[0].expected == "pk_person"
    assert cluster_issues[0].actual == "idx_person_id"
    assert unexpected_index_issues == []
    assert person_result.status == "matched"


@pytest.mark.parametrize(
    ("a", "b", "should_match"),
    [
        pytest.param("lower(x)", "lower(x::text)", True, id="cosmetic-textlike-cast-ignored"),
        pytest.param("LOWER(x)", "lower(x::text)", True, id="function-name-case-ignored"),
        pytest.param("lower( x )", "lower(x::text)", True, id="incidental-whitespace-ignored"),
        pytest.param(
            "sum(x::numeric)", "sum(x::integer)", False, id="meaningful-cast-still-caught"
        ),
        pytest.param(
            "coalesce(x, 'Unknown')",
            "coalesce(x, 'unknown')",
            False,
            id="literal-case-still-caught",
        ),
        pytest.param(
            "concat_ws(' - ', a, b)",
            "concat_ws('-', a, b)",
            False,
            id="literal-whitespace-still-caught",
        ),
    ],
)
def test_normalize_index_expression_ignores_cosmetic_noise_but_not_real_drift(a, b, should_match):
    from omop_alchemy.backends.postgres import PostgresBackend

    backend = PostgresBackend()
    assert (
        backend.normalize_index_expression(a) == backend.normalize_index_expression(b)
    ) is should_match


@pytest.mark.duckdb
@pytest.mark.db_dialect
@pytest.mark.parametrize("declared_type", [sa.Double(), sa.DOUBLE_PRECISION()])
def test_duckdb_double_types_match_their_reflected_spelling(fresh_duckdb_engine, declared_type):
    from oa_configurator import normalized_type

    metadata = sa.MetaData()
    table = sa.Table("double_type_probe", metadata, sa.Column("value", declared_type))
    metadata.create_all(fresh_duckdb_engine)
    reflected = sa.inspect(fresh_duckdb_engine).get_columns(table.name)[0]["type"]
    assert normalized_type(declared_type, fresh_duckdb_engine.dialect) == normalized_type(
        reflected,
        fresh_duckdb_engine.dialect,
    )


@pytest.mark.duckdb
@pytest.mark.db_dialect
def test_fresh_duckdb_reports_every_deferred_key_as_nonblocking(
    fresh_duckdb_engine,
    fresh_duckdb_resolved,
):
    from orm_loader.backends import resolve_backend

    from omop_alchemy.maintenance.tables import select_maintenance_tables

    context = MaintenanceContext(
        resolved=fresh_duckdb_resolved,
        engine=fresh_duckdb_engine,
        vocab_engine=fresh_duckdb_engine,
    )
    _create_missing_tables(context, vocabulary_included=True)
    loader = resolve_backend(fresh_duckdb_engine, resolved=fresh_duckdb_resolved)
    expected = {
        (table.table_name, constraint.name)
        for table in select_maintenance_tables()
        for constraint in loader.deferred_fk_constraints(table.model_cls)
    }
    assert len(expected) == 8
    report = reconcile_schema(context, vocabulary_included=True)
    limited = [issue for issue in report.issues if issue.component == "foreign_key_enforcement"]
    assert {(issue.table_name, issue.object_name) for issue in limited} == expected
    assert all(issue.status == "limited" and not is_blocking_issue(issue) for issue in limited)
    assert all(
        issue.actual == "not enforced by the database; no orphans found" for issue in limited
    )
    assert not any(is_blocking_issue(issue) for issue in report.issues)
    assert all(result.issue_count == 0 for result in report.table_results)
    assert all(result.detail == "No differences detected." for result in report.table_results)

    from io import StringIO

    from rich.console import Console

    from omop_alchemy.maintenance.ui import render_reconciliation_issues

    output = StringIO()
    console = Console(file=output, width=240, color_system=None)
    console.print(render_reconciliation_issues(report.issues))
    rendered = output.getvalue()
    assert "No Drift" in rendered
    assert "Differences" not in rendered
    assert "Schema notices" in rendered
    assert rendered.count("foreign_key_enforcement") == 8

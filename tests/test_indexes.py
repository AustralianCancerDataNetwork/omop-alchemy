from typing import cast

import pytest
import sqlalchemy as sa
from oa_configurator import (
    CDMDatabaseConfig,
    ConnectionConfig,
    Resolver,
    Role,
    SchemaOwnershipError,
    StackConfig,
    physical_schema_of,
    qualified,
)
from oa_configurator.testing import (
    DIALECT_PARAMS,
    reset_schema_registry_rows,
    resolve_with_role_schemas,
    scoped_test_schema,
)
from rich.console import Console
from typer.testing import CliRunner

from omop_alchemy.backends.sqlite import SQLiteBackend
from omop_alchemy.cdm.base.indexing import (
    OMOP_CLUSTER_INDEX_INFO_KEY,
    IndexRequirements,
    IndexTier,
    index_purpose,
    index_requirements,
    index_tier,
    omop_index,
    omop_index_name,
)
from omop_alchemy.cdm.model.clinical.person import Person
from omop_alchemy.config import MAINTENANCE_SCHEMA, create_cdm_engines
from omop_alchemy.maintenance._cli_utils import Status
from omop_alchemy.maintenance.cli import app
from omop_alchemy.maintenance.cli_indexes import (
    _DROPPED_INDEXES_TABLE_NAME,
    IndexManagementResult,
    IndexSelection,
    UnknownIndexError,
    _cluster_target_name,
    _describe_shape_conflict,
    _find_equivalent_index,
    _find_shape_conflict,
    _is_plain_index,
    _manage_indexes,
    _record_captured_index,
    _resolve_physical_cluster_name,
    _schema_metadata_indexes,
    collect_index_listing,
    collect_index_targets,
    get_bookkeeping_schema,
)
from omop_alchemy.maintenance.cli_schema import _create_missing_tables
from omop_alchemy.maintenance.cli_schema_reconcile import is_blocking_issue, reconcile_schema
from omop_alchemy.maintenance.context import MaintenanceContext
from omop_alchemy.maintenance.tables import (
    TableCategory,
    collect_maintenance_tables,
    select_omop_tables,
)
from omop_alchemy.maintenance.ui import render_index_listing, render_index_summary
from tests.conftest import require_cdm

runner = CliRunner()
PERSON_GENDER_INDEX = omop_index_name("person", "gender_concept_id")
CONCEPT_DOMAIN_INDEX = omop_index_name("concept", "domain_id")
EPISODE_PERSON_INDEX = omop_index_name("episode", "person_id")
CONCEPT_NAME_LOWER_INDEX = "ix_concept_concept_name_lower"
CONCEPT_SYNONYM_NAME_LOWER_INDEX = "ix_concept_synonym_concept_synonym_name_lower"


@pytest.fixture(params=DIALECT_PARAMS)
def indexed_engine(request):
    """Every OMOP table, with its full ORM-declared index set, created on
    a real dialect-specific engine.

    Postgres gets its own fresh, dropped-after-test schema via
    scoped_test_schema rather than pg_session's shared public schema, since
    some tests here rename an ORM-declared index and a shared schema would
    carry that rename into later tests.

    MAINTENANCE_SCHEMA (the dropped-index bookkeeping table's fixed
    schema) isn't reset by scoped_test_schema, so it's dropped explicitly
    both before running and via cleanup_after_test.
    """
    if request.param == "postgresql":
        pg_engine = request.getfixturevalue("pg_engine")
        bookkeeping_schema = get_bookkeeping_schema(pg_engine)
        cleanup_after_test = request.getfixturevalue("cleanup_after_test")
        table_ref = qualified(
            pg_engine, _DROPPED_INDEXES_TABLE_NAME, physical_schema=bookkeeping_schema
        )

        def _drop_bookkeeping_table() -> None:
            with pg_engine.begin() as connection:
                connection.exec_driver_sql(f"DROP TABLE IF EXISTS {table_ref}")

        _drop_bookkeeping_table()
        cleanup_after_test(_drop_bookkeeping_table)

        pg_db = request.getfixturevalue("pg_db")
        with scoped_test_schema(pg_db.resolved, prefix="indexed_engine") as scoped:
            _create_missing_tables(
                MaintenanceContext(
                    resolved=require_cdm(scoped.resolved),
                    engine=scoped.engine,
                    vocab_engine=scoped.engine,
                )
            )
            yield scoped.engine
    elif request.param == "duckdb":
        engine = request.getfixturevalue("fresh_duckdb_engine")
        resolved = request.getfixturevalue("fresh_duckdb_resolved")
        _create_missing_tables(
            MaintenanceContext(resolved=resolved, engine=engine, vocab_engine=engine)
        )
        yield engine
    else:
        engine = request.getfixturevalue("fresh_engine")
        _create_missing_tables(
            MaintenanceContext(
                resolved=request.getfixturevalue("fresh_resolved"),
                engine=engine,
                vocab_engine=engine,
            )
        )
        yield engine


@pytest.fixture
def indexed_resolved(indexed_engine, request):
    """ResolvedCDMDatabase paired with indexed_engine, matching whatever
    schema indexed_engine actually built.

    On Postgres this is pg_db's test-only entry, so the provenance guard
    skips this disposable, per-test schema.
    """
    if indexed_engine.dialect.name == "postgresql":
        pg_db = request.getfixturevalue("pg_db")
        schema = physical_schema_of(indexed_engine, schema_tag=Role.PRIMARY)
        return resolve_with_role_schemas(pg_db.resolved, {Role.PRIMARY: schema})
    if indexed_engine.dialect.name == "duckdb":
        return request.getfixturevalue("fresh_duckdb_resolved")
    return request.getfixturevalue("fresh_resolved")


@pytest.fixture
def sqlite_indexed_engine(fresh_engine, fresh_resolved):
    """fresh_engine with every OMOP table already created.

    For the handful of tests that monkeypatch SQLiteBackend's own methods,
    or assert SQLite-specific reflection limitations directly, since those
    are dialect-specific by construction, not candidates for indexed_engine.
    """
    _create_missing_tables(
        MaintenanceContext(resolved=fresh_resolved, engine=fresh_engine, vocab_engine=fresh_engine)
    )
    return fresh_engine


def test_collect_index_targets_excludes_vocabulary_by_default(indexed_engine, indexed_resolved):
    """Test collect index targets excludes vocabulary by default."""
    engine = indexed_engine
    targets = {
        (target.table_name, target.index_name)
        for target in collect_index_targets(
            MaintenanceContext(resolved=indexed_resolved, engine=engine, vocab_engine=engine)
        )
    }

    assert ("person", PERSON_GENDER_INDEX) in targets
    assert ("concept", CONCEPT_DOMAIN_INDEX) not in targets


@pytest.mark.filterwarnings(
    "ignore:Skipped unsupported reflection of expression-based index:sqlalchemy.exc.SAWarning"
)
def test_collect_index_targets_can_include_vocabulary(indexed_engine, indexed_resolved):
    """Test collect index targets can include vocabulary.

    Notes
    -----
    collect_index_targets relies on SQLAlchemy's reflection, which cannot describe
    expression-based indexes on SQLite (e.g. concept.py ix_concept_concept_name_lower).
    The lower(concept_name) index is invisible to collect_index_targets even though it exists.
    See test_manage_indexes_enable_is_idempotent_for_expression_indexes
    for coverage of the indexes themselves.

    """
    engine = indexed_engine
    targets = {
        (target.table_name, target.index_name)
        for target in collect_index_targets(
            MaintenanceContext(resolved=indexed_resolved, engine=engine, vocab_engine=engine),
            vocabulary_included=True,
        )
    }

    assert ("concept", CONCEPT_DOMAIN_INDEX) in targets


def test_orm_index_metadata_carries_cluster_configuration():
    """Test orm index metadata carries cluster configuration."""
    tables = {table.table_name: table for table in collect_maintenance_tables()}

    person = tables["person"]
    assert person.table.info[OMOP_CLUSTER_INDEX_INFO_KEY] == "pk_person"

    episode = tables["episode"]
    episode_indexes: dict[str, sa.Index] = {
        index.name: index for index in episode.table.indexes if index.name
    }
    assert episode_indexes[EPISODE_PERSON_INDEX].info[OMOP_CLUSTER_INDEX_INFO_KEY] is True


def test_schema_metadata_indexes_keys_match_unadjusted_indexes():
    """Every table/index pair from ORM metadata is present in the result."""
    tables = select_omop_tables(vocabulary_included=True)
    indexes = _schema_metadata_indexes(tables)

    for table in tables:
        for index in table.table.indexes:
            assert (table.table_name, str(index.name)) in indexes


def test_manage_indexes_disable_and_enable_on_sqlite(sqlite_indexed_engine, fresh_resolved):
    """Test manage indexes disable and enable on sqlite."""
    engine = sqlite_indexed_engine

    inspector = sa.inspect(engine)
    before = {index["name"] for index in inspector.get_indexes("person")}
    assert PERSON_GENDER_INDEX in before

    disabled = _manage_indexes(
        MaintenanceContext(resolved=fresh_resolved, engine=engine, vocab_engine=engine),
        enable=False,
    )
    assert disabled

    inspector = sa.inspect(engine)
    after_disable = {index["name"] for index in inspector.get_indexes("person")}
    assert PERSON_GENDER_INDEX not in after_disable

    enabled = _manage_indexes(
        MaintenanceContext(resolved=fresh_resolved, engine=engine, vocab_engine=engine),
        enable=True,
    )
    assert enabled
    assert any(result.operation == "cluster" and result.status == "skipped" for result in enabled)
    assert any(
        "unsupported on SQLite" in result.detail
        for result in enabled
        if result.operation == "cluster"
    )

    inspector = sa.inspect(engine)
    after_enable = {index["name"] for index in inspector.get_indexes("person")}
    assert PERSON_GENDER_INDEX in after_enable


def test_manage_indexes_enable_analyzes_tables_with_new_indexes(
    sqlite_indexed_engine, fresh_resolved, monkeypatch
):
    """Test manage indexes enable analyzes tables with new indexes."""
    engine = sqlite_indexed_engine
    _manage_indexes(
        MaintenanceContext(resolved=fresh_resolved, engine=engine, vocab_engine=engine),
        enable=False,
    )

    analyzed_tables: list[str] = []
    original_analyze = SQLiteBackend.analyze_table

    def recording_analyze(self, conn, table_name, *, vacuum=False, schema_tag=Role.PRIMARY.value):
        analyzed_tables.append(table_name)
        return original_analyze(self, conn, table_name, vacuum=vacuum, schema_tag=schema_tag)

    monkeypatch.setattr(SQLiteBackend, "analyze_table", recording_analyze)

    _manage_indexes(
        MaintenanceContext(resolved=fresh_resolved, engine=engine, vocab_engine=engine), enable=True
    )

    assert "person" in analyzed_tables


def test_manage_indexes_enable_skips_analyze_when_nothing_created(
    sqlite_indexed_engine, fresh_resolved, monkeypatch
):
    """Test manage indexes enable skips analyze when nothing created."""
    engine = sqlite_indexed_engine

    analyzed_tables: list[str] = []
    monkeypatch.setattr(
        SQLiteBackend,
        "analyze_table",
        lambda self, conn, table_name, *, vacuum=False: analyzed_tables.append(table_name),
    )

    # All ORM-defined indexes already exist on a freshly created schema, so
    # enabling again should be a no-op and must not trigger any ANALYZE calls.
    _manage_indexes(
        MaintenanceContext(resolved=fresh_resolved, engine=engine, vocab_engine=engine), enable=True
    )

    assert analyzed_tables == []


@pytest.mark.filterwarnings(
    "ignore:Skipped unsupported reflection of expression-based index:sqlalchemy.exc.SAWarning"
)
def test_manage_indexes_enable_is_idempotent_for_expression_indexes(
    sqlite_indexed_engine, fresh_resolved
):
    """Test manage indexes enable is idempotent for expression indexes.

    SQLite cannot reflect expression-based indexes (e.g. lower(concept_name)),
    so _manage_indexes can never see them as already existing via
    inspector.get_indexes(). Re-running 'enable' must not crash on the
    resulting duplicate-create attempt and must report it as skipped rather
    than falsely claiming the index was (re)created.
    """
    engine = sqlite_indexed_engine

    for _ in range(2):
        results = _manage_indexes(
            MaintenanceContext(resolved=fresh_resolved, engine=engine, vocab_engine=engine),
            enable=True,
            vocabulary_included=True,
        )
        lower_index_results = {
            result.index_name: result
            for result in results
            if result.index_name in (CONCEPT_NAME_LOWER_INDEX, CONCEPT_SYNONYM_NAME_LOWER_INDEX)
        }
        assert set(lower_index_results) == {
            CONCEPT_NAME_LOWER_INDEX,
            CONCEPT_SYNONYM_NAME_LOWER_INDEX,
        }
        for result in lower_index_results.values():
            assert result.status == "skipped"
            assert "already exists" in result.detail


@pytest.mark.filterwarnings(
    "ignore:Skipped unsupported reflection of expression-based index:sqlalchemy.exc.SAWarning"
)
def test_manage_indexes_disable_drops_expression_indexes_on_sqlite(
    sqlite_indexed_engine, fresh_resolved
):
    """Test manage indexes disable drops expression indexes on sqlite.

    SQLite can't reflect expression-based indexes, so `disable` must not gate
    the drop on inspector.get_indexes() (`exists` would always be False) and
    must not rely on Index.drop(checkfirst=True) either, since checkfirst
    does its own reflection-based check internally and would silently no-op
    the same way. The index must actually be removed, and a result row must
    always be reported.
    """
    engine = sqlite_indexed_engine

    def _index_exists(name: str) -> bool:
        with engine.connect() as connection:
            row = connection.exec_driver_sql(
                "SELECT name FROM sqlite_master WHERE type='index' AND name=?",
                (name,),
            ).fetchone()
        return row is not None

    assert _index_exists(CONCEPT_NAME_LOWER_INDEX)
    assert _index_exists(CONCEPT_SYNONYM_NAME_LOWER_INDEX)

    results = _manage_indexes(
        MaintenanceContext(resolved=fresh_resolved, engine=engine, vocab_engine=engine),
        enable=False,
        vocabulary_included=True,
    )
    lower_index_results = {
        result.index_name: result
        for result in results
        if result.index_name in (CONCEPT_NAME_LOWER_INDEX, CONCEPT_SYNONYM_NAME_LOWER_INDEX)
    }
    assert set(lower_index_results) == {
        CONCEPT_NAME_LOWER_INDEX,
        CONCEPT_SYNONYM_NAME_LOWER_INDEX,
    }
    for result in lower_index_results.values():
        assert result.status == "applied"

    assert not _index_exists(CONCEPT_NAME_LOWER_INDEX)
    assert not _index_exists(CONCEPT_SYNONYM_NAME_LOWER_INDEX)


@pytest.mark.filterwarnings(
    "ignore:Skipped unsupported reflection of expression-based index:sqlalchemy.exc.SAWarning"
)
def test_manage_indexes_disable_is_idempotent_on_sqlite(indexed_engine, indexed_resolved):
    """A second disable run should report already-absent indexes as skipped."""
    engine = indexed_engine

    first_results = _manage_indexes(
        MaintenanceContext(resolved=indexed_resolved, engine=engine, vocab_engine=engine),
        enable=False,
        vocabulary_included=True,
    )
    second_results = _manage_indexes(
        MaintenanceContext(resolved=indexed_resolved, engine=engine, vocab_engine=engine),
        enable=False,
        vocabulary_included=True,
    )

    first_lower = {
        result.index_name: result
        for result in first_results
        if result.index_name in (CONCEPT_NAME_LOWER_INDEX, CONCEPT_SYNONYM_NAME_LOWER_INDEX)
    }
    second_lower = {
        result.index_name: result
        for result in second_results
        if result.index_name in (CONCEPT_NAME_LOWER_INDEX, CONCEPT_SYNONYM_NAME_LOWER_INDEX)
    }

    for result in first_lower.values():
        assert result.status == "applied"

    for result in second_lower.values():
        assert result.status == "skipped"
        assert "already absent" in result.detail


def test_manage_indexes_enable_clusters_then_analyzes(
    sqlite_indexed_engine, fresh_resolved, monkeypatch
):
    """Test manage indexes enable clusters then analyzes, even with nothing created.

    `indexes enable --cluster` must ANALYZE a table whenever it was clustered,
    not only when a new index was created (a table can be selected for
    clustering with all its indexes already in place), and must do so *after*
    clustering so planner stats reflect the final physical layout -- matching
    the standalone `indexes cluster` command's order.
    """
    engine = sqlite_indexed_engine

    calls: list[str] = []

    def fake_cluster_table(self, conn, table_name, index_name, *, schema_tag=Role.PRIMARY.value):
        calls.append(f"cluster:{table_name}")

    def fake_analyze_table(self, conn, table_name, *, vacuum=False, schema_tag=Role.PRIMARY.value):
        calls.append(f"analyze:{table_name}")

    monkeypatch.setattr(SQLiteBackend, "cluster_table", fake_cluster_table)
    monkeypatch.setattr(SQLiteBackend, "analyze_table", fake_analyze_table)

    # All ORM-defined indexes already exist on a freshly created schema, so
    # `created_any` stays False -- only the cluster step causes any change.
    _manage_indexes(
        MaintenanceContext(resolved=fresh_resolved, engine=engine, vocab_engine=engine),
        enable=True,
        cluster=True,
    )

    assert "cluster:person" in calls
    assert "analyze:person" in calls
    assert calls.index("cluster:person") < calls.index("analyze:person")


def test_disable_indexes_cli_invokes_management(monkeypatch):
    """Test disable indexes cli invokes management."""

    calls: dict[str, object] = {}

    cfg = StackConfig.for_session(
        connections={"db": ConnectionConfig(dialect="sqlite", database_name=":memory:")},
        databases={"cdm_db": CDMDatabaseConfig(connection="db")},
    )
    monkeypatch.setattr(
        "omop_alchemy.config.load_stack_config",
        lambda: cfg,
    )

    def fake_manage_indexes(
        engine: object,
        *,
        vocab_engine: object = None,
        enable: bool,
        db_schema: str | None = None,
        vocabulary_included: bool = False,
        dry_run: bool = False,
        selection: IndexSelection | None = None,
        resolved: object = None,
    ) -> list[IndexManagementResult]:
        calls["engine"] = engine
        calls["selection"] = selection
        calls["enable"] = enable
        calls["db_schema"] = db_schema
        calls["vocabulary_included"] = vocabulary_included
        calls["dry_run"] = dry_run
        return [
            IndexManagementResult(
                operation="index",
                table_name="person",
                category=TableCategory.CLINICAL,
                schema_tag=Role.PRIMARY.value,
                index_name=PERSON_GENDER_INDEX,
                column_names=("gender_concept_id",),
                unique=False,
                clustered=False,
                enable=enable,
                status=Status.PLANNED,
                detail="metadata-defined index would be dropped",
            )
        ]

    monkeypatch.setattr(
        "omop_alchemy.maintenance.cli_indexes._manage_indexes",
        fake_manage_indexes,
    )

    result = runner.invoke(
        app,
        [
            "indexes",
            "disable",
            "--dry-run",
        ],
    )

    assert result.exit_code == 0
    assert "indexes disable" in result.stdout
    assert "person" in result.stdout
    assert "disable" in result.stdout
    assert "PLANNED" in result.stdout
    assert "Planned disable on 1 metadata operation(s)." in result.stdout
    assert calls["selection"] == IndexSelection()


def test_enable_indexes_cli_no_cluster_flag_passes_through(monkeypatch):
    """Test enable indexes cli no cluster flag passes through."""

    calls: dict[str, object] = {}

    cfg = StackConfig.for_session(
        connections={"db": ConnectionConfig(dialect="sqlite", database_name=":memory:")},
        databases={"cdm_db": CDMDatabaseConfig(connection="db")},
    )
    monkeypatch.setattr(
        "omop_alchemy.config.load_stack_config",
        lambda: cfg,
    )

    def fake_manage_indexes(
        engine: object,
        *,
        vocab_engine: object = None,
        enable: bool,
        db_schema: str | None = None,
        vocabulary_included: bool = False,
        dry_run: bool = False,
        cluster: bool = True,
        selection: IndexSelection | None = None,
        replace: bool = False,
        resolved: object = None,
    ) -> list[IndexManagementResult]:
        calls["selection"] = selection
        calls["replace"] = replace
        calls["enable"] = enable
        calls["vocabulary_included"] = vocabulary_included
        calls["dry_run"] = dry_run
        calls["cluster"] = cluster
        return [
            IndexManagementResult(
                operation="index",
                table_name="person",
                category=TableCategory.CLINICAL,
                schema_tag=Role.PRIMARY.value,
                index_name=PERSON_GENDER_INDEX,
                column_names=("gender_concept_id",),
                unique=False,
                clustered=False,
                enable=enable,
                status=Status.PLANNED,
                detail="metadata-defined index would be created",
            )
        ]

    monkeypatch.setattr(
        "omop_alchemy.maintenance.cli_indexes._manage_indexes",
        fake_manage_indexes,
    )

    result = runner.invoke(
        app,
        [
            "indexes",
            "enable",
            "--no-cluster",
            "--tier",
            "optional",
            "--name",
            "ix_person_example",
            "--replace",
            "--dry-run",
        ],
    )

    assert result.exit_code == 0
    assert calls["selection"] == IndexSelection(
        tiers=frozenset({IndexTier.OPTIONAL}), names=frozenset({"ix_person_example"})
    )
    assert calls["replace"] is True
    assert calls["cluster"] is False
    assert calls["enable"] is True
    assert calls["dry_run"] is True


# ── Column-set equivalence helpers ──────────────────────────────────────────────

_PLAIN = {"name": "idx_person_id", "column_names": ["person_id"], "unique": False}
_EXPRESSION = {
    "name": "idx_lower",
    "column_names": [None],
    "expressions": ["lower(x)"],
    "unique": False,
}
_PARTIAL = {
    "name": "idx_partial",
    "column_names": ["gender_concept_id"],
    "unique": False,
    "dialect_options": {"postgresql_where": "gender_concept_id IS NOT NULL"},
}
_NON_BTREE = {
    "name": "idx_gin",
    "column_names": ["x"],
    "unique": False,
    "dialect_options": {"postgresql_using": "gin"},
}
_UNIQUE_PLAIN = {"name": "uq_person_id", "column_names": ["person_id"], "unique": True}


def test_is_plain_index_true_for_ordinary_reflected_index():
    assert _is_plain_index(_PLAIN) is True


def test_is_plain_index_false_for_expression_index():
    assert _is_plain_index(_EXPRESSION) is False


def test_is_plain_index_false_for_partial_index():
    assert _is_plain_index(_PARTIAL) is False


def test_is_plain_index_false_for_non_btree_index():
    assert _is_plain_index(_NON_BTREE) is False


def test_is_plain_index_false_for_sqlite_partial_index():
    """A SQLite partial index, reflected with a sqlite_where dialect
    option, must not be classified as plain. Treating it as plain would
    make it look safe to drop and recreate from a bare column list, which
    would silently lose its WHERE predicate."""
    sqlite_partial = {
        "name": "idx_partial_sqlite",
        "column_names": ["gender_concept_id"],
        "unique": False,
        "dialect_options": {"sqlite_where": "gender_concept_id IS NOT NULL"},
    }
    assert _is_plain_index(sqlite_partial) is False


def test_find_equivalent_index_is_order_sensitive():
    existing = [{"name": "idx_ab", "column_names": ["b", "a"], "unique": False}]
    assert _find_equivalent_index(existing, ("a", "b"), False) is None
    existing = [{"name": "idx_ab", "column_names": ["a", "b"], "unique": False}]
    assert _find_equivalent_index(existing, ("a", "b"), False) == "idx_ab"


def test_find_equivalent_index_respects_unique_flag():
    existing = [_UNIQUE_PLAIN]
    assert _find_equivalent_index(existing, ("person_id",), False) is None
    assert _find_equivalent_index(existing, ("person_id",), True) == "uq_person_id"


def test_find_equivalent_index_ignores_non_plain_matches():
    existing = [_PARTIAL]
    assert _find_equivalent_index(existing, ("gender_concept_id",), False) is None


def test_find_shape_conflict_detects_partial_and_non_btree_but_not_plain():
    existing = [_PLAIN, _PARTIAL, _NON_BTREE]
    assert _find_shape_conflict(existing, ("person_id",), False) is None
    assert _find_shape_conflict(existing, ("gender_concept_id",), False) is _PARTIAL
    assert _find_shape_conflict(existing, ("x",), False) is _NON_BTREE


def test_describe_shape_conflict_mentions_reason():
    assert "partial WHERE predicate" in _describe_shape_conflict(_PARTIAL)
    assert "non-btree access method 'gin'" in _describe_shape_conflict(_NON_BTREE)


def test_describe_shape_conflict_mentions_reason_for_sqlite_dialect_options():
    """The conflict reason for a SQLite index must name the actual cause
    (a WHERE predicate or a non-btree access method), read from its
    sqlite_where/sqlite_using dialect options, not just Postgres's."""
    sqlite_partial = {
        "dialect_options": {"sqlite_where": "gender_concept_id IS NOT NULL"},
    }
    sqlite_non_btree = {
        "dialect_options": {"sqlite_using": "gin"},
    }
    assert "partial WHERE predicate" in _describe_shape_conflict(sqlite_partial)
    assert "non-btree access method 'gin'" in _describe_shape_conflict(sqlite_non_btree)


# ── Reserved schema guard ────────────────────────────────────────────────────────
# Confirms create_cdm_engines() reserves MAINTENANCE_SCHEMA and oa-configurator
# enforces that reservation against an unrelated, colliding database on the
# same connection. The check itself lives in oa_configurator.


def test_resolving_cdm_database_with_maintenance_schema_name_raises(
    pg_db, pg_unscoped_resolved, cleanup_after_test
):
    """
    Notes
    -----
    Overrides pg_db's own CDM entry in place since two CDM
    entries sharing one physical connection is itself unconfigurable (see
    StackConfig's entry-exclusivity checks)"""
    reset_schema_registry_rows(cleanup_after_test, pg_db.committing_engine, [MAINTENANCE_SCHEMA])
    create_cdm_engines(pg_unscoped_resolved)[0].dispose()

    colliding_resolved = require_cdm(
        Resolver.from_active_config()
        .with_overrides(
            databases={
                pg_db.resolved.name: CDMDatabaseConfig(
                    connection=pg_db.resolved.connection.name, cdm_schema=MAINTENANCE_SCHEMA
                )
            },
        )
        .resolve_database(pg_db.resolved.name)
    )
    with pytest.raises(SchemaOwnershipError, match=f"{MAINTENANCE_SCHEMA!r}.*omop_alchemy"):
        colliding_resolved.create_engines()


# ── Foreign-named equivalent index reconciliation ────────────────────────────────


def _replace_with_foreign_index(engine: sa.Engine, *, foreign_name: str) -> None:
    """Simulate a prepopulated database indexed by the official OHDSI CDM DDL
    script: drop OMOP_Alchemy's own person.gender_concept_id index and create a
    plain, differently-named index covering the same column instead.

    Schema-qualified explicitly: schema_translate_map only rewrites
    SQLAlchemy Core/ORM-compiled statements, never exec_driver_sql's raw
    text, so this can't rely on the connection's own default search_path
    matching wherever indexed_engine's tables actually live.
    """
    physical_schema = physical_schema_of(engine, schema_tag=Role.PRIMARY)
    person_ref = qualified(engine, "person", physical_schema=physical_schema)
    index_ref = qualified(engine, PERSON_GENDER_INDEX, physical_schema=physical_schema)
    with engine.begin() as connection:
        connection.exec_driver_sql(f"DROP INDEX {index_ref}")
        connection.exec_driver_sql(
            f"CREATE INDEX {foreign_name} ON {person_ref} (gender_concept_id)"
        )


def _person_gender_result(results: list[IndexManagementResult]) -> IndexManagementResult:
    matches = [
        result
        for result in results
        if result.table_name == "person"
        and result.operation == "index"
        and result.column_names == ("gender_concept_id",)
    ]
    assert len(matches) == 1
    return matches[0]


def test_collect_index_targets_reports_foreign_named_equivalent_index(
    indexed_engine, indexed_resolved
):
    engine = indexed_engine
    _replace_with_foreign_index(engine, foreign_name="idx_gender")

    targets = {
        (target.table_name, target.index_name)
        for target in collect_index_targets(
            MaintenanceContext(resolved=indexed_resolved, engine=engine, vocab_engine=engine)
        )
    }

    assert ("person", "idx_gender") in targets
    assert ("person", PERSON_GENDER_INDEX) not in targets


def test_manage_indexes_enable_skips_creation_when_foreign_equivalent_exists(
    indexed_engine, indexed_resolved
):
    engine = indexed_engine
    _replace_with_foreign_index(engine, foreign_name="idx_gender")

    results = _manage_indexes(
        MaintenanceContext(resolved=indexed_resolved, engine=engine, vocab_engine=engine),
        enable=True,
        cluster=False,
    )
    result = _person_gender_result(results)

    assert result.status == "skipped"
    assert "idx_gender" in result.detail
    assert result.index_name == "idx_gender"

    inspector = sa.inspect(engine)
    index_names = {
        index["name"]
        for index in inspector.get_indexes(
            "person", schema=physical_schema_of(engine, schema_tag=Role.PRIMARY)
        )
    }
    assert "idx_gender" in index_names
    assert PERSON_GENDER_INDEX not in index_names


def test_manage_indexes_disable_captures_and_drops_foreign_equivalent_index(
    indexed_engine, indexed_resolved
):
    engine = indexed_engine
    _replace_with_foreign_index(engine, foreign_name="idx_gender")

    results = _manage_indexes(
        MaintenanceContext(resolved=indexed_resolved, engine=engine, vocab_engine=engine),
        enable=False,
    )
    result = _person_gender_result(results)

    assert result.status == "captured"
    assert result.index_name == "idx_gender"

    inspector = sa.inspect(engine)
    index_names = {
        index["name"]
        for index in inspector.get_indexes(
            "person", schema=physical_schema_of(engine, schema_tag=Role.PRIMARY)
        )
    }
    assert "idx_gender" not in index_names

    bookkeeping = _dropped_indexes_rows(engine)
    assert len(bookkeeping) == 1
    assert bookkeeping[0]["table_name"] == "person"
    assert bookkeeping[0]["index_name"] == "idx_gender"


def test_manage_indexes_enable_restores_captured_foreign_index(indexed_engine, indexed_resolved):
    engine = indexed_engine
    _replace_with_foreign_index(engine, foreign_name="idx_gender")

    _manage_indexes(
        MaintenanceContext(resolved=indexed_resolved, engine=engine, vocab_engine=engine),
        enable=False,
    )

    # A second, independent _manage_indexes() call -- simulating a fresh CLI
    # process -- must still be able to restore, since the capture lives in the
    # database rather than in process memory.
    results = _manage_indexes(
        MaintenanceContext(resolved=indexed_resolved, engine=engine, vocab_engine=engine),
        enable=True,
        cluster=False,
    )
    result = _person_gender_result(results)

    assert result.status == "restored"
    assert result.index_name == "idx_gender"

    inspector = sa.inspect(engine)
    index_names = {
        index["name"]
        for index in inspector.get_indexes(
            "person", schema=physical_schema_of(engine, schema_tag=Role.PRIMARY)
        )
    }
    assert "idx_gender" in index_names
    assert PERSON_GENDER_INDEX not in index_names

    assert _dropped_indexes_rows(engine) == []


def test_manage_indexes_disable_enable_round_trip_is_idempotent_with_capture(
    indexed_engine, indexed_resolved
):
    engine = indexed_engine
    _replace_with_foreign_index(engine, foreign_name="idx_gender")

    for _ in range(2):
        _manage_indexes(
            MaintenanceContext(resolved=indexed_resolved, engine=engine, vocab_engine=engine),
            enable=False,
        )
        _manage_indexes(
            MaintenanceContext(resolved=indexed_resolved, engine=engine, vocab_engine=engine),
            enable=True,
            cluster=False,
        )

    inspector = sa.inspect(engine)
    index_names = [
        index["name"]
        for index in inspector.get_indexes(
            "person", schema=physical_schema_of(engine, schema_tag=Role.PRIMARY)
        )
    ]
    assert index_names.count("idx_gender") == 1
    assert _dropped_indexes_rows(engine) == []


def test_manage_indexes_dry_run_previews_foreign_equivalent_without_mutating(
    indexed_engine, indexed_resolved
):
    engine = indexed_engine
    _replace_with_foreign_index(engine, foreign_name="idx_gender")

    results = _manage_indexes(
        MaintenanceContext(resolved=indexed_resolved, engine=engine, vocab_engine=engine),
        enable=True,
        dry_run=True,
        cluster=False,
    )
    result = _person_gender_result(results)

    assert result.status == "skipped"
    assert "idx_gender" in result.detail

    inspector = sa.inspect(engine)
    assert not inspector.has_table(
        _DROPPED_INDEXES_TABLE_NAME, schema=get_bookkeeping_schema(engine)
    )


def test_bookkeeping_table_not_created_when_nothing_to_capture(indexed_engine, indexed_resolved):
    engine = indexed_engine

    _manage_indexes(
        MaintenanceContext(resolved=indexed_resolved, engine=engine, vocab_engine=engine),
        enable=False,
    )
    _manage_indexes(
        MaintenanceContext(resolved=indexed_resolved, engine=engine, vocab_engine=engine),
        enable=True,
        cluster=False,
    )

    inspector = sa.inspect(engine)
    assert not inspector.has_table(
        _DROPPED_INDEXES_TABLE_NAME, schema=get_bookkeeping_schema(engine)
    )


def test_manage_indexes_enable_cluster_uses_restored_physical_name(
    sqlite_indexed_engine, fresh_resolved, monkeypatch
):
    engine = sqlite_indexed_engine

    with engine.begin() as connection:
        connection.exec_driver_sql(f"DROP INDEX {EPISODE_PERSON_INDEX}")
        connection.exec_driver_sql("CREATE INDEX idx_episode_person_id_1 ON episode (person_id)")

    _manage_indexes(
        MaintenanceContext(resolved=fresh_resolved, engine=engine, vocab_engine=engine),
        enable=False,
    )

    calls: list[tuple[str, str]] = []

    def fake_cluster_table(self, conn, table_name, index_name, *, schema_tag=Role.PRIMARY.value):
        calls.append((table_name, index_name))

    monkeypatch.setattr(SQLiteBackend, "cluster_table", fake_cluster_table)
    monkeypatch.setattr(
        SQLiteBackend,
        "analyze_table",
        lambda self, conn, table_name, *, vacuum=False, schema_tag=Role.PRIMARY.value: None,
    )

    _manage_indexes(
        MaintenanceContext(resolved=fresh_resolved, engine=engine, vocab_engine=engine),
        enable=True,
        cluster=True,
    )

    assert ("episode", "idx_episode_person_id_1") in calls


def test_manage_indexes_disable_warns_and_leaves_unsupported_foreign_index_in_place(
    indexed_engine, indexed_resolved, monkeypatch
):
    engine = indexed_engine

    physical_schema = physical_schema_of(engine, schema_tag=Role.PRIMARY)
    person_ref = qualified(engine, "person", physical_schema=physical_schema)
    index_ref = qualified(engine, PERSON_GENDER_INDEX, physical_schema=physical_schema)
    with engine.begin() as connection:
        connection.exec_driver_sql(f"DROP INDEX {index_ref}")
        connection.exec_driver_sql(
            f"CREATE INDEX idx_gender_partial ON {person_ref} (gender_concept_id)"
        )

    original_get_indexes = sa.Inspector.get_indexes

    def fake_get_indexes(self, table_name, schema=None, **kw):
        reflected = list(original_get_indexes(self, table_name, schema=schema, **kw))
        if table_name == "person":
            for index in reflected:
                if index["name"] == "idx_gender_partial":
                    index["dialect_options"] = {"postgresql_where": "gender_concept_id IS NOT NULL"}
        return reflected

    monkeypatch.setattr(sa.Inspector, "get_indexes", fake_get_indexes)

    results = _manage_indexes(
        MaintenanceContext(resolved=indexed_resolved, engine=engine, vocab_engine=engine),
        enable=False,
    )
    result = _person_gender_result(results)

    assert result.status == "warning"
    assert "idx_gender_partial" in result.detail
    assert "partial WHERE predicate" in result.detail

    inspector = sa.inspect(engine)
    index_names = {
        index["name"]
        for index in inspector.get_indexes(
            "person", schema=physical_schema_of(engine, schema_tag=Role.PRIMARY)
        )
    }
    assert "idx_gender_partial" in index_names
    assert _dropped_indexes_rows(engine) == []

    # The rest of the run must complete normally -- other tables' results are unaffected.
    other_results = [r for r in results if r.table_name != "person"]
    assert other_results


def _dropped_indexes_rows(engine: sa.Engine) -> list[dict[str, object]]:
    bookkeeping_schema = get_bookkeeping_schema(engine)
    inspector = sa.inspect(engine)
    if not inspector.has_table(_DROPPED_INDEXES_TABLE_NAME, schema=bookkeeping_schema):
        return []
    table_ref = qualified(engine, _DROPPED_INDEXES_TABLE_NAME, physical_schema=bookkeeping_schema)
    with engine.connect() as connection:
        rows = (
            connection.exec_driver_sql(f"SELECT table_name, index_name FROM {table_ref}")
            .mappings()
            .all()
        )
    return [dict(row) for row in rows]


def _render_to_text(renderable) -> str:
    import io

    from rich.console import Console

    buffer = io.StringIO()
    Console(file=buffer, width=200).print(renderable)
    return buffer.getvalue()


def _warning_result() -> IndexManagementResult:
    return IndexManagementResult(
        operation="index",
        table_name="person",
        category=TableCategory.CLINICAL,
        schema_tag=Role.PRIMARY.value,
        index_name="idx_gender_partial",
        column_names=("gender_concept_id",),
        unique=False,
        clustered=False,
        enable=False,
        status=Status.WARNING,
        detail="foreign index 'idx_gender_partial' has a partial WHERE predicate; left in place",
    )


def test_render_index_summary_reports_warning_count():
    text = _render_to_text(render_index_summary([_warning_result()], dry_run=False))
    assert "Warnings" in text
    assert "1" in text


def test_render_index_summary_omits_warnings_row_when_none():
    ok_result = IndexManagementResult(
        operation="index",
        table_name="person",
        category=TableCategory.CLINICAL,
        schema_tag=Role.PRIMARY.value,
        index_name=PERSON_GENDER_INDEX,
        column_names=("gender_concept_id",),
        unique=False,
        clustered=False,
        enable=True,
        status=Status.APPLIED,
        detail="metadata-defined index created",
    )
    text = _render_to_text(render_index_summary([ok_result], dry_run=False))
    assert "Warnings" not in text


# ── Review-round-2 regression tests ──────────────────────────────────────────────


def test_is_plain_index_false_for_constraint_backed_index():
    """A foreign index reflecting with duplicates_constraint set backs a UNIQUE/
    PRIMARY KEY constraint. PostgreSQL refuses DROP INDEX on those, so it must
    never be treated as a safe capture-and-drop equivalent."""
    constraint_backed = {
        "name": "person_pkey",
        "column_names": ["person_id"],
        "unique": True,
        "duplicates_constraint": "person_pkey",
    }
    assert _is_plain_index(constraint_backed) is False
    assert _find_equivalent_index([constraint_backed], ("person_id",), True) is None
    assert _find_shape_conflict([constraint_backed], ("person_id",), True) is constraint_backed
    assert "constraint" in _describe_shape_conflict(constraint_backed)


def test_manage_indexes_disable_second_run_without_enable_degrades_to_warning(
    indexed_engine, indexed_resolved
):
    """A second disable run, without an intervening enable, that finds a
    different foreign index than the one already captured must not crash.
    It must leave the second index in place and report a warning, since the
    bookkeeping table can only track one pending capture per table/column-set."""
    engine = indexed_engine
    _replace_with_foreign_index(engine, foreign_name="idx_gender_v1")

    first = _manage_indexes(
        MaintenanceContext(resolved=indexed_resolved, engine=engine, vocab_engine=engine),
        enable=False,
    )
    assert _person_gender_result(first).status == "captured"

    person_ref = qualified(
        engine, "person", physical_schema=physical_schema_of(engine, schema_tag=Role.PRIMARY)
    )
    with engine.begin() as connection:
        connection.exec_driver_sql(
            f"CREATE INDEX idx_gender_v2 ON {person_ref} (gender_concept_id)"
        )

    second = _manage_indexes(
        MaintenanceContext(resolved=indexed_resolved, engine=engine, vocab_engine=engine),
        enable=False,
    )
    result = _person_gender_result(second)
    assert result.status == "warning"
    assert "idx_gender_v2" in result.detail

    inspector = sa.inspect(engine)
    index_names = {
        index["name"]
        for index in inspector.get_indexes(
            "person", schema=physical_schema_of(engine, schema_tag=Role.PRIMARY)
        )
    }
    assert "idx_gender_v2" in index_names, (
        "the untrackable second foreign index must be left in place"
    )

    # The originally captured index (idx_gender_v1) must still be restorable.
    third = _manage_indexes(
        MaintenanceContext(resolved=indexed_resolved, engine=engine, vocab_engine=engine),
        enable=True,
        cluster=False,
    )
    restored = _person_gender_result(third)
    assert restored.status == "restored"
    assert restored.index_name == "idx_gender_v1"


def test_record_captured_index_scopes_by_db_schema(indexed_engine):
    """Two different schemas capturing an equivalent foreign index for a
    same-named table/column-set must not collide. Each capture is independent
    and neither should be rejected by the other's bookkeeping row."""
    engine = indexed_engine

    with engine.begin() as connection:
        captured_a = _record_captured_index(
            connection,
            table_name="person",
            db_schema="site_a",
            index_name="idx_a",
            column_names=("gender_concept_id",),
            unique=False,
        )
        captured_b = _record_captured_index(
            connection,
            table_name="person",
            db_schema="site_b",
            index_name="idx_b",
            column_names=("gender_concept_id",),
            unique=False,
        )

    assert captured_a is True
    assert captured_b is True

    # Capturing again for the *same* schema, with a different foreign name, must
    # still be rejected.
    with engine.begin() as connection:
        captured_a_again = _record_captured_index(
            connection,
            table_name="person",
            db_schema="site_a",
            index_name="idx_a_v2",
            column_names=("gender_concept_id",),
            unique=False,
        )
    assert captured_a_again is False


def test_resolve_physical_cluster_name_prefers_own_name():
    existing = [
        {
            "name": "ix_person_gender_concept_id",
            "column_names": ["gender_concept_id"],
            "unique": False,
        }
    ]
    assert (
        _resolve_physical_cluster_name(
            existing, "ix_person_gender_concept_id", ("gender_concept_id",)
        )
        == "ix_person_gender_concept_id"
    )


def test_resolve_physical_cluster_name_falls_back_to_equivalent():
    existing = [{"name": "idx_gender", "column_names": ["gender_concept_id"], "unique": False}]
    assert (
        _resolve_physical_cluster_name(
            existing, "ix_person_gender_concept_id", ("gender_concept_id",)
        )
        == "idx_gender"
    )


def test_resolve_physical_cluster_name_falls_back_to_own_name_when_nothing_matches():
    assert _resolve_physical_cluster_name(
        [], "ix_person_gender_concept_id", ("gender_concept_id",)
    ) == ("ix_person_gender_concept_id")


def test_resolve_physical_cluster_name_ignores_uniqueness_for_pk_based_target():
    """A primary-key-based cluster target (e.g. "pk_person") is always unique,
    but the official OHDSI CDM DDL always clusters such tables on a separate,
    non-unique index instead (e.g. "idx_person_id"). Equivalence must not
    require a uniqueness match, or exactly this real-world case is missed."""
    existing = [{"name": "idx_person_id", "column_names": ["person_id"], "unique": False}]
    assert _resolve_physical_cluster_name(existing, "pk_person", ("person_id",)) == "idx_person_id"


def test_vocabulary_domain_concept_class_relationship_cluster_on_primary_key():
    """vocabulary/domain/concept_class/relationship must cluster directly on
    their own primary key's index, the same as person/location/care_site/
    provider/concept do, not on a separate, redundant same-column index."""
    tables = {table.table_name: table for table in collect_maintenance_tables()}
    for table_name, pk_column in (
        ("vocabulary", "vocabulary_id"),
        ("domain", "domain_id"),
        ("concept_class", "concept_class_id"),
        ("relationship", "relationship_id"),
    ):
        table = tables[table_name]
        cluster_name = _cluster_target_name(table)
        assert cluster_name == f"pk_{table_name}"
        assert not any(set(index.columns.keys()) == {pk_column} for index in table.table.indexes)


def test_render_reconciliation_summary_treats_renamed_only_as_matched():
    from omop_alchemy.maintenance._cli_utils import Status
    from omop_alchemy.maintenance.cli_schema_reconcile import (
        ReconciliationIssue,
        SchemaReconciliationReport,
        TableReconciliationResult,
    )
    from omop_alchemy.maintenance.ui import render_reconciliation_summary

    report = SchemaReconciliationReport(
        backend="sqlite",
        table_results=(
            TableReconciliationResult(
                table_name="person",
                category=TableCategory.CLINICAL,
                status=Status.MATCHED,
                issue_count=1,
                detail="1 difference(s) detected.",
            ),
        ),
        issues=(
            ReconciliationIssue(
                table_name="person",
                category=TableCategory.CLINICAL,
                component="index",
                object_name=PERSON_GENDER_INDEX,
                status=Status.RENAMED,
                expected=PERSON_GENDER_INDEX,
                actual="idx_gender",
                detail="Index is present under a different name.",
            ),
        ),
    )

    text = _render_to_text(render_reconciliation_summary(report))
    assert "matches ORM metadata" in text
    assert "drift detected" not in text.lower()
    assert "Renamed" in text


# ── Index tiers ────────────────────────────────────────────────────────────────

OPTIONAL_PERSON_INDEX = "ix_person_year_of_birth_optional"


@pytest.fixture
def add_optional_index():
    """Factory attaching an optional index to the person table for one test.

    Request it before the engine fixture so the index exists when the tables are created.
    """
    table = cast(sa.Table, Person.__table__)
    added: list[sa.Index] = []

    def add(*columns: str, name: str = OPTIONAL_PERSON_INDEX, **kwargs) -> sa.Index:
        kwargs.setdefault("purpose", "Test index.")
        index = omop_index(
            "person",
            *(table.c[column] for column in columns),
            name=name,
            tier=IndexTier.OPTIONAL,
            **kwargs,
        )
        added.append(index)
        return index

    yield add
    for index in added:
        table.indexes.discard(index)


def _index_context(engine, resolved) -> MaintenanceContext:
    return MaintenanceContext(resolved=resolved, engine=engine, vocab_engine=engine)


def _live_person_indexes(engine) -> set[str]:
    schema = physical_schema_of(engine, schema_tag=Role.PRIMARY)
    return {index["name"] for index in sa.inspect(engine).get_indexes("person", schema=schema)}


def _redefine_live_person_index(engine, index_name: str, columns: str) -> None:
    """Replace a live person index with one of the same name over *columns*."""
    with engine.begin() as connection:
        schema = physical_schema_of(connection, schema_tag=Role.PRIMARY)
        connection.exec_driver_sql(
            f"DROP INDEX {qualified(connection, index_name, physical_schema=schema)}"
        )
        connection.exec_driver_sql(
            f"CREATE INDEX {index_name} ON "
            f"{qualified(connection, 'person', physical_schema=schema)} ({columns})"
        )


def test_omop_index_defaults_to_the_default_tier():
    index = omop_index("person", "gender_concept_id")

    assert index_tier(index) is IndexTier.DEFAULT
    assert index_purpose(index) is None
    assert index_requirements(index) == IndexRequirements()


def test_omop_index_stores_optional_metadata():
    index = omop_index(
        "concept",
        "concept_name",
        tier=IndexTier.OPTIONAL,
        purpose="Substring search.",
        dialects=("postgresql",),
        extension="pg_trgm",
    )

    assert index_tier(index) is IndexTier.OPTIONAL
    assert index_purpose(index) == "Substring search."
    assert index_requirements(index) == IndexRequirements(("postgresql",), "pg_trgm")


@pytest.mark.parametrize(
    "kwargs",
    [
        {"tier": IndexTier.OPTIONAL},
        {"tier": IndexTier.OPTIONAL, "purpose": "x", "cluster": True},
        {"purpose": "x"},
        {"dialects": ("postgresql",)},
        {"extension": "pg_trgm"},
    ],
)
def test_omop_index_rejects_inconsistent_tier_arguments(kwargs):
    with pytest.raises(ValueError):
        omop_index("person", "gender_concept_id", **kwargs)


def test_create_all_skips_optional_indexes(add_optional_index, indexed_engine):
    add_optional_index("year_of_birth")

    live = _live_person_indexes(indexed_engine)

    assert PERSON_GENDER_INDEX in live
    assert OPTIONAL_PERSON_INDEX not in live


def test_enable_creates_only_the_default_tier_by_default(
    add_optional_index, indexed_engine, indexed_resolved
):
    add_optional_index("year_of_birth")
    context = _index_context(indexed_engine, indexed_resolved)

    results = _manage_indexes(context, enable=True)

    assert OPTIONAL_PERSON_INDEX not in {result.index_name for result in results}
    assert OPTIONAL_PERSON_INDEX not in _live_person_indexes(indexed_engine)


def test_enable_creates_optional_index_by_tier_and_name(
    add_optional_index, indexed_engine, indexed_resolved
):
    add_optional_index("year_of_birth")
    add_optional_index("month_of_birth", name="ix_person_month_optional")
    context = _index_context(indexed_engine, indexed_resolved)

    by_tier = _manage_indexes(
        context, enable=True, selection=IndexSelection(tiers=frozenset({IndexTier.OPTIONAL}))
    )
    assert {result.index_name for result in by_tier} == {
        OPTIONAL_PERSON_INDEX,
        "ix_person_month_optional",
    }
    assert {result.tier for result in by_tier} == {IndexTier.OPTIONAL}
    assert {result.status for result in by_tier} == {Status.APPLIED}
    assert {OPTIONAL_PERSON_INDEX, "ix_person_month_optional"} <= _live_person_indexes(
        indexed_engine
    )

    again = _manage_indexes(
        context, enable=True, selection=IndexSelection(tiers=frozenset({IndexTier.OPTIONAL}))
    )
    assert again == []

    _manage_indexes(
        context,
        enable=False,
        selection=IndexSelection(names=frozenset({"ix_person_month_optional"})),
    )
    live = _live_person_indexes(indexed_engine)
    assert "ix_person_month_optional" not in live
    assert OPTIONAL_PERSON_INDEX in live


def test_enable_by_name_does_not_cluster(add_optional_index, indexed_engine, indexed_resolved):
    add_optional_index("year_of_birth")

    results = _manage_indexes(
        _index_context(indexed_engine, indexed_resolved),
        enable=True,
        selection=IndexSelection(names=frozenset({OPTIONAL_PERSON_INDEX})),
    )

    assert [result.operation for result in results] == ["index"]


def test_disable_leaves_optional_indexes_by_default(
    add_optional_index, indexed_engine, indexed_resolved
):
    add_optional_index("year_of_birth")
    context = _index_context(indexed_engine, indexed_resolved)
    _manage_indexes(
        context, enable=True, selection=IndexSelection(names=frozenset({OPTIONAL_PERSON_INDEX}))
    )

    _manage_indexes(context, enable=False)

    live = _live_person_indexes(indexed_engine)
    assert OPTIONAL_PERSON_INDEX in live
    assert PERSON_GENDER_INDEX not in live


def test_unknown_index_name_raises(indexed_engine, indexed_resolved):
    with pytest.raises(UnknownIndexError, match="ix_nothing"):
        _manage_indexes(
            _index_context(indexed_engine, indexed_resolved),
            enable=True,
            selection=IndexSelection(names=frozenset({"ix_nothing"})),
        )


@pytest.mark.parametrize(
    ("kwargs", "expected"),
    [
        ({"dialects": ("no-such-dialect",)}, "dialect no-such-dialect"),
        ({"extension": "omop_no_such_extension"}, "extension omop_no_such_extension"),
    ],
)
def test_enable_blocks_an_optional_index_with_unmet_requirements(
    add_optional_index, indexed_engine, indexed_resolved, kwargs, expected
):
    add_optional_index("year_of_birth", **kwargs)

    results = _manage_indexes(
        _index_context(indexed_engine, indexed_resolved),
        enable=True,
        selection=IndexSelection(names=frozenset({OPTIONAL_PERSON_INDEX})),
    )

    (result,) = results
    assert result.status == Status.BLOCKED
    assert expected in result.detail
    assert OPTIONAL_PERSON_INDEX not in _live_person_indexes(indexed_engine)


def test_reconcile_reports_an_absent_optional_index_as_optional(
    add_optional_index, indexed_engine, indexed_resolved
):
    add_optional_index("year_of_birth")
    context = _index_context(indexed_engine, indexed_resolved)

    def optional_issues():
        return [
            issue
            for issue in reconcile_schema(context).issues
            if issue.object_name == OPTIONAL_PERSON_INDEX
        ]

    (absent,) = optional_issues()
    assert absent.status == Status.OPTIONAL
    assert not is_blocking_issue(absent)
    assert f"indexes enable --name {OPTIONAL_PERSON_INDEX}" in absent.detail

    _manage_indexes(
        context, enable=True, selection=IndexSelection(names=frozenset({OPTIONAL_PERSON_INDEX}))
    )

    assert optional_issues() == []


def test_replace_rebuilds_an_index_whose_definition_differs(
    add_optional_index, indexed_engine, indexed_resolved
):
    add_optional_index("year_of_birth")
    context = _index_context(indexed_engine, indexed_resolved)
    selection = IndexSelection(names=frozenset({OPTIONAL_PERSON_INDEX}))
    _manage_indexes(context, enable=True, selection=selection)
    _redefine_live_person_index(indexed_engine, OPTIONAL_PERSON_INDEX, "month_of_birth")

    drift = [
        issue
        for issue in reconcile_schema(context).issues
        if issue.object_name == OPTIONAL_PERSON_INDEX
    ]
    assert [issue.status for issue in drift] == [Status.MISMATCH]
    assert "indexes enable --replace" in drift[0].detail

    assert _manage_indexes(context, enable=True, selection=selection) == []

    (planned,) = _manage_indexes(
        context, enable=True, selection=selection, replace=True, dry_run=True
    )
    assert planned.status == Status.PLANNED
    assert "rebuilt: columns differ" in planned.detail
    still_drifted = [
        issue
        for issue in reconcile_schema(context).issues
        if issue.object_name == OPTIONAL_PERSON_INDEX
    ]
    assert len(still_drifted) == 1

    (rebuilt,) = _manage_indexes(context, enable=True, selection=selection, replace=True)
    assert rebuilt.status == Status.APPLIED
    assert [
        issue
        for issue in reconcile_schema(context).issues
        if issue.object_name == OPTIONAL_PERSON_INDEX
    ] == []

    assert _manage_indexes(context, enable=True, selection=selection, replace=True) == []


def test_replace_rebuilds_a_default_index_too(indexed_engine, indexed_resolved):
    context = _index_context(indexed_engine, indexed_resolved)
    _redefine_live_person_index(indexed_engine, PERSON_GENDER_INDEX, "year_of_birth")

    results = _manage_indexes(
        context,
        enable=True,
        replace=True,
        cluster=False,
        selection=IndexSelection(names=frozenset({PERSON_GENDER_INDEX})),
    )

    assert [result.index_name for result in results] == [PERSON_GENDER_INDEX]
    assert not [
        issue
        for issue in reconcile_schema(context).issues
        if issue.object_name == PERSON_GENDER_INDEX
    ]


def test_replace_compares_the_partial_predicate(
    add_optional_index, indexed_engine, indexed_resolved
):
    if indexed_engine.dialect.name == "duckdb":
        pytest.skip("DuckDB has no partial indexes.")
    add_optional_index(
        "year_of_birth",
        postgresql_where=sa.text("year_of_birth > 1900"),
        sqlite_where=sa.text("year_of_birth > 1900"),
    )
    context = _index_context(indexed_engine, indexed_resolved)
    selection = IndexSelection(names=frozenset({OPTIONAL_PERSON_INDEX}))

    _manage_indexes(context, enable=True, selection=selection)

    assert _manage_indexes(context, enable=True, selection=selection, replace=True) == []

    _redefine_live_person_index(indexed_engine, OPTIONAL_PERSON_INDEX, "year_of_birth")
    (rebuilt,) = _manage_indexes(context, enable=True, selection=selection, replace=True)
    assert "WHERE predicate differs" in rebuilt.detail
    assert _manage_indexes(context, enable=True, selection=selection, replace=True) == []


def test_index_listing_reports_tier_state_and_requirements(
    add_optional_index, indexed_engine, indexed_resolved
):
    add_optional_index("year_of_birth", extension="omop_no_such_extension")
    context = _index_context(indexed_engine, indexed_resolved)

    def listing(index_name: str):
        (entry,) = [
            item for item in collect_index_listing(context) if item.index_name == index_name
        ]
        return entry

    default = listing(PERSON_GENDER_INDEX)
    assert (default.tier, default.status) == (IndexTier.DEFAULT, Status.MATCHED)
    assert default.requirements == "-"

    optional = listing(OPTIONAL_PERSON_INDEX)
    assert (optional.tier, optional.status) == (IndexTier.OPTIONAL, Status.OPTIONAL)
    assert optional.physical_name is None
    assert optional.purpose == "Test index."
    assert optional.requirements == "extension omop_no_such_extension (unavailable)"

    only_optional = collect_index_listing(
        context, selection=IndexSelection(tiers=frozenset({IndexTier.OPTIONAL}))
    )
    assert {item.index_name for item in only_optional} == {OPTIONAL_PERSON_INDEX}


def test_index_listing_reports_size_and_scans_on_postgres_only(indexed_engine, indexed_resolved):
    context = _index_context(indexed_engine, indexed_resolved)

    (entry,) = [
        item for item in collect_index_listing(context) if item.index_name == PERSON_GENDER_INDEX
    ]

    if indexed_engine.dialect.name == "postgresql":
        assert entry.usage.size_bytes is not None and entry.usage.size_bytes > 0
        assert entry.usage.scans is not None
    else:
        assert entry.usage.size_bytes is None
        assert entry.usage.scans is None


def test_index_listing_marks_a_foreign_equivalent_index_as_renamed(
    indexed_engine, indexed_resolved
):
    with indexed_engine.begin() as connection:
        schema = physical_schema_of(connection, schema_tag=Role.PRIMARY)
        connection.exec_driver_sql(
            f"DROP INDEX {qualified(connection, PERSON_GENDER_INDEX, physical_schema=schema)}"
        )
        connection.exec_driver_sql(
            f"CREATE INDEX idx_gender ON "
            f"{qualified(connection, 'person', physical_schema=schema)} (gender_concept_id)"
        )

    (entry,) = [
        item
        for item in collect_index_listing(_index_context(indexed_engine, indexed_resolved))
        if item.index_name == PERSON_GENDER_INDEX
    ]

    assert entry.status == Status.RENAMED
    assert entry.physical_name == "idx_gender"


def test_render_index_listing_shows_size_and_purpose(
    add_optional_index, indexed_engine, indexed_resolved
):
    add_optional_index("year_of_birth")
    listings = collect_index_listing(
        _index_context(indexed_engine, indexed_resolved),
        selection=IndexSelection(tiers=frozenset({IndexTier.OPTIONAL})),
    )

    output = Console(width=200, record=True)
    output.print(render_index_listing(listings))
    text = output.export_text()

    assert OPTIONAL_PERSON_INDEX in text
    assert "Test index." in text
    assert "optional" in text


def test_render_index_listing_without_indexes():
    output = Console(width=200, record=True)
    output.print(render_index_listing([]))

    assert "No metadata-defined indexes" in output.export_text()


def _index_result(tier: IndexTier) -> IndexManagementResult:
    return IndexManagementResult(
        operation="index",
        table_name="person",
        category=TableCategory.CLINICAL,
        schema_tag=Role.PRIMARY.value,
        index_name=PERSON_GENDER_INDEX,
        column_names=("gender_concept_id",),
        unique=False,
        clustered=False,
        tier=tier,
        enable=True,
        status=Status.PLANNED,
        detail="metadata-defined index would be created",
    )


def test_render_index_results_shows_the_tier_only_for_optional_indexes():
    from omop_alchemy.maintenance.ui import render_index_results

    def header(results: list[IndexManagementResult]) -> str:
        output = Console(width=200, record=True)
        output.print(render_index_results(results))
        return output.export_text().splitlines()[1]

    assert "Tier" not in header([_index_result(IndexTier.DEFAULT)])
    assert "Tier" in header([_index_result(IndexTier.DEFAULT), _index_result(IndexTier.OPTIONAL)])


def test_render_index_results_keeps_the_status_whole_at_80_columns():
    from omop_alchemy.maintenance.ui import render_index_results

    output = Console(width=80, record=True)
    output.print(render_index_results([_index_result(IndexTier.OPTIONAL)]))

    assert "PLANNED" in output.export_text()


# ── Vocabulary composite indexes ───────────────────────────────────────────────

ANCESTOR_LEVEL_INDEX = omop_index_name(
    "concept_ancestor", "ancestor_concept_id", "min_levels_of_separation"
)
DESCENDANT_LEVEL_INDEX = omop_index_name(
    "concept_ancestor", "descendant_concept_id", "min_levels_of_separation"
)
RELATIONSHIP_SOURCE_INDEX = omop_index_name(
    "concept_relationship", "concept_id_1", "relationship_id"
)
RELATIONSHIP_TARGET_INDEX = omop_index_name(
    "concept_relationship", "concept_id_2", "relationship_id"
)


_COMPOSITE_INDEXES = {
    ANCESTOR_LEVEL_INDEX,
    DESCENDANT_LEVEL_INDEX,
    RELATIONSHIP_SOURCE_INDEX,
    RELATIONSHIP_TARGET_INDEX,
}


def _live_indexes(engine, table_name: str) -> set[str]:
    schema = physical_schema_of(engine, schema_tag=Role.VOCAB)
    return {index["name"] for index in sa.inspect(engine).get_indexes(table_name, schema=schema)}


def test_concept_ancestor_composites_are_default_and_relationship_composites_optional(
    indexed_engine,
):
    ancestor = _live_indexes(indexed_engine, "concept_ancestor")
    relationship = _live_indexes(indexed_engine, "concept_relationship")

    assert {ANCESTOR_LEVEL_INDEX, DESCENDANT_LEVEL_INDEX} <= ancestor
    assert {RELATIONSHIP_SOURCE_INDEX, RELATIONSHIP_TARGET_INDEX}.isdisjoint(relationship)


@pytest.mark.filterwarnings(
    "ignore:Skipped unsupported reflection of expression-based index:sqlalchemy.exc.SAWarning"
)
def test_reconcile_reports_the_relationship_composites_as_optional(
    indexed_engine, indexed_resolved
):
    report = reconcile_schema(
        _index_context(indexed_engine, indexed_resolved), vocabulary_included=True
    )

    index_issues = {
        issue.object_name: issue.status
        for issue in report.issues
        if issue.object_name in _COMPOSITE_INDEXES
    }
    assert index_issues == {
        RELATIONSHIP_SOURCE_INDEX: Status.OPTIONAL,
        RELATIONSHIP_TARGET_INDEX: Status.OPTIONAL,
    }


@pytest.mark.filterwarnings(
    "ignore:Skipped unsupported reflection of expression-based index:sqlalchemy.exc.SAWarning"
)
def test_enabling_the_relationship_composites_creates_them(indexed_engine, indexed_resolved):
    context = _index_context(indexed_engine, indexed_resolved)

    results = _manage_indexes(
        context,
        enable=True,
        vocabulary_only=True,
        selection=IndexSelection(
            names=frozenset({RELATIONSHIP_SOURCE_INDEX, RELATIONSHIP_TARGET_INDEX})
        ),
    )

    assert {result.index_name for result in results} == {
        RELATIONSHIP_SOURCE_INDEX,
        RELATIONSHIP_TARGET_INDEX,
    }
    assert {RELATIONSHIP_SOURCE_INDEX, RELATIONSHIP_TARGET_INDEX} <= _live_indexes(
        indexed_engine, "concept_relationship"
    )
    assert not [
        issue
        for issue in reconcile_schema(context, vocabulary_included=True).issues
        if issue.object_name in _COMPOSITE_INDEXES
    ]


# ── Substring search indexes ───────────────────────────────────────────────────

CONCEPT_SUBSTRING_INDEX = "ix_concept_concept_name_substring"
SYNONYM_SUBSTRING_INDEX = "ix_concept_synonym_concept_synonym_name_substring"
_SUBSTRING_INDEXES = frozenset({CONCEPT_SUBSTRING_INDEX, SYNONYM_SUBSTRING_INDEX})
_SUBSTRING_SELECTION = IndexSelection(names=_SUBSTRING_INDEXES)


def test_substring_indexes_are_optional_and_not_created_with_the_tables(indexed_engine):
    live = _live_indexes(indexed_engine, "concept") | _live_indexes(
        indexed_engine, "concept_synonym"
    )

    assert _SUBSTRING_INDEXES.isdisjoint(live)


@pytest.mark.filterwarnings(
    "ignore:Skipped unsupported reflection of expression-based index:sqlalchemy.exc.SAWarning"
)
def test_substring_indexes_are_declared_for_postgresql_with_pg_trgm(
    indexed_engine, indexed_resolved
):
    listing = {
        item.index_name: item
        for item in collect_index_listing(
            _index_context(indexed_engine, indexed_resolved),
            vocabulary_included=True,
            selection=_SUBSTRING_SELECTION,
        )
    }

    assert set(listing) == _SUBSTRING_INDEXES
    for item in listing.values():
        assert (item.tier, item.status) == (IndexTier.OPTIONAL, Status.OPTIONAL)
        assert item.requirements.startswith("postgresql, extension pg_trgm")
        assert item.purpose


@pytest.mark.filterwarnings(
    "ignore:Skipped unsupported reflection of expression-based index:sqlalchemy.exc.SAWarning"
)
def test_substring_indexes_are_reported_as_optional_by_reconcile(indexed_engine, indexed_resolved):
    report = reconcile_schema(
        _index_context(indexed_engine, indexed_resolved), vocabulary_included=True
    )

    statuses = {
        issue.object_name: issue.status
        for issue in report.issues
        if issue.object_name in _SUBSTRING_INDEXES
    }
    assert statuses == dict.fromkeys(_SUBSTRING_INDEXES, Status.OPTIONAL)


@pytest.mark.filterwarnings(
    "ignore:Skipped unsupported reflection of expression-based index:sqlalchemy.exc.SAWarning"
)
@pytest.mark.parametrize("dialect", ["sqlite", "duckdb"])
def test_enabling_the_substring_indexes_is_blocked_outside_postgresql(
    dialect, request, indexed_engine, indexed_resolved
):
    if indexed_engine.dialect.name != dialect:
        pytest.skip(f"Needs {dialect}.")

    results = _manage_indexes(
        _index_context(indexed_engine, indexed_resolved),
        enable=True,
        vocabulary_only=True,
        selection=_SUBSTRING_SELECTION,
    )

    assert {result.status for result in results} == {Status.BLOCKED}
    assert all("dialect postgresql" in result.detail for result in results)


@pytest.mark.filterwarnings(
    "ignore:Skipped unsupported reflection of expression-based index:sqlalchemy.exc.SAWarning"
)
def test_a_plain_btree_index_is_not_taken_for_the_substring_index(indexed_engine, indexed_resolved):
    with indexed_engine.begin() as connection:
        schema = physical_schema_of(connection, schema_tag=Role.VOCAB)
        connection.exec_driver_sql(
            f"CREATE INDEX idx_concept_name_btree ON "
            f"{qualified(connection, 'concept', physical_schema=schema)} (concept_name)"
        )
    context = _index_context(indexed_engine, indexed_resolved)

    listing = {
        item.index_name: item
        for item in collect_index_listing(
            context, vocabulary_included=True, selection=_SUBSTRING_SELECTION
        )
    }
    assert listing[CONCEPT_SUBSTRING_INDEX].status == Status.OPTIONAL
    assert listing[CONCEPT_SUBSTRING_INDEX].physical_name is None

    results = _manage_indexes(
        context, enable=False, vocabulary_only=True, selection=_SUBSTRING_SELECTION
    )

    assert Status.CAPTURED not in {result.status for result in results}
    assert "idx_concept_name_btree" in _live_indexes(indexed_engine, "concept")


@pytest.mark.filterwarnings(
    "ignore:Skipped unsupported reflection of expression-based index:sqlalchemy.exc.SAWarning"
)
def test_substring_indexes_are_created_and_used_on_postgresql(indexed_engine, indexed_resolved):
    if indexed_engine.dialect.name != "postgresql":
        pytest.skip("Needs PostgreSQL.")
    with indexed_engine.begin() as connection:
        connection.exec_driver_sql("CREATE EXTENSION IF NOT EXISTS pg_trgm SCHEMA public")
    context = _index_context(indexed_engine, indexed_resolved)

    results = _manage_indexes(
        context, enable=True, vocabulary_only=True, selection=_SUBSTRING_SELECTION
    )

    assert {result.index_name for result in results} == _SUBSTRING_INDEXES
    assert {result.status for result in results} == {Status.APPLIED}
    assert _live_indexes(indexed_engine, "concept") >= {CONCEPT_SUBSTRING_INDEX}
    assert _live_indexes(indexed_engine, "concept_synonym") >= {SYNONYM_SUBSTRING_INDEX}
    assert not [
        issue
        for issue in reconcile_schema(context, vocabulary_included=True).issues
        if issue.object_name in _SUBSTRING_INDEXES
    ]
    assert (
        _manage_indexes(
            context,
            enable=True,
            replace=True,
            vocabulary_only=True,
            selection=_SUBSTRING_SELECTION,
        )
        == []
    )

    schema = physical_schema_of(indexed_engine, schema_tag=Role.VOCAB)
    with indexed_engine.begin() as connection:
        connection.exec_driver_sql("SET LOCAL enable_seqscan = off")
        plan = "\n".join(
            row[0]
            for row in connection.exec_driver_sql(
                f"EXPLAIN SELECT concept_name FROM {qualified(connection, 'concept', physical_schema=schema)} "
                "WHERE concept_name ILIKE '%%diabetes%%'"
            )
        )
    assert CONCEPT_SUBSTRING_INDEX in plan

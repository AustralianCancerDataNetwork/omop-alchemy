import pytest
import sqlalchemy as sa
from oa_configurator import (
    SCHEMA_TRANSLATE_MAP_KEY,
    CDMDatabaseConfig,
    ConnectionConfig,
    ResolvedCDMDatabase,
    Resolver,
    StackConfig,
)
from oa_configurator import Role as SchemaRole
from oa_configurator.migrations import HEAD, stamp
from sqlalchemy.dialects import postgresql
from typer.testing import CliRunner

from omop_alchemy.backends import (
    CONCEPT_NAME_TSVECTOR_COLUMN,
    CONCEPT_SYNONYM_NAME_TSVECTOR_COLUMN,
)
from omop_alchemy.cdm.model.vocabulary.concept import Concept
from omop_alchemy.cdm.model.vocabulary.concept_synonym import Concept_Synonym
from omop_alchemy.config import create_cdm_engines
from omop_alchemy.maintenance._cli_utils import Status
from omop_alchemy.maintenance.cli import app
from omop_alchemy.maintenance.cli_fulltext import (
    FullTextAction,
    FullTextResult,
    _install_fulltext_columns,
    drop_fulltext_columns,
    populate_fulltext_columns,
)
from omop_alchemy.maintenance.context import MaintenanceContext
from omop_alchemy.migrate import SPEC
from tests.conftest import fake_maintenance_context

runner = CliRunner()


class _FakeDialect:
    name = "postgresql"


class _FakeResult:
    def __init__(self, rowcount: int | None = None):
        self.rowcount = rowcount


class _FakeConnection:
    def __init__(self, *, rowcount: int = 7, db_schema: str | None = "public"):
        self.calls: list[tuple[str, str, dict[str, object] | None]] = []
        self.rowcount = rowcount
        self.dialect = postgresql.dialect()
        self._db_schema = db_schema

    def get_execution_options(self) -> dict[str, object]:
        return {
            SCHEMA_TRANSLATE_MAP_KEY: {
                SchemaRole.PRIMARY.value: self._db_schema,
                SchemaRole.VOCAB.value: self._db_schema,
                SchemaRole.RESULTS.value: self._db_schema,
            }
        }

    def exec_driver_sql(
        self,
        statement: str,
        parameters: dict[str, object] | None = None,
    ) -> _FakeResult:
        self.calls.append(("driver", " ".join(statement.split()), parameters))
        return _FakeResult()

    def execute(
        self,
        statement: sa.Executable,
        parameters: dict[str, object] | None = None,
    ) -> _FakeResult:
        self.calls.append(("execute", " ".join(str(statement).split()), parameters))
        return _FakeResult(self.rowcount)


class _FakeBegin:
    def __init__(self, connection: _FakeConnection):
        self.connection = connection

    def __enter__(self) -> _FakeConnection:
        return self.connection

    def __exit__(self, exc_type, exc, tb) -> bool:
        return False


class _FakeEngine:
    dialect = _FakeDialect()

    def __init__(self, *, rowcount: int = 7, db_schema: str | None = "public"):
        self.connection = _FakeConnection(rowcount=rowcount, db_schema=db_schema)

    def begin(self) -> _FakeBegin:
        return _FakeBegin(self.connection)


def test_install_fulltext_columns_builds_postgresql_ddl_without_touching_orm_metadata():
    """Install emits expected PostgreSQL DDL and leaves the ORM tables unchanged."""
    engine = _FakeEngine()

    results = _install_fulltext_columns(
        fake_maintenance_context(engine),
        create_indexes=True,
        fastupdate=True,
    )

    assert [result.action for result in results] == [FullTextAction.INSTALL, FullTextAction.INSTALL]
    assert all(result.status == "applied" for result in results)
    statements = [call[1] for call in engine.connection.calls]
    assert any(
        "ALTER TABLE public.concept ADD COLUMN IF NOT EXISTS concept_name_tsvector tsvector"
        in statement
        for statement in statements
    )
    assert any(
        "CREATE INDEX IF NOT EXISTS idx_gin_concept_name_tsvector" in statement
        for statement in statements
    )
    assert CONCEPT_NAME_TSVECTOR_COLUMN not in Concept.__table__.c
    assert CONCEPT_SYNONYM_NAME_TSVECTOR_COLUMN not in Concept_Synonym.__table__.c


def test_populate_fulltext_columns_issues_update_with_regconfig_and_row_counts():
    """Populate issues parameterized UPDATE statements and reports row counts."""
    engine = _FakeEngine(rowcount=11)

    results = populate_fulltext_columns(
        fake_maintenance_context(engine),
        regconfig="simple",
    )

    assert all(result.status == "applied" for result in results)
    assert [result.row_count for result in results] == [11, 11]
    execute_calls = [call for call in engine.connection.calls if call[0] == "execute"]
    assert any("UPDATE public.concept" in call[1] for call in execute_calls)
    assert any("CAST(:regconfig AS REGCONFIG)" in call[1] for call in execute_calls)
    assert all(call[2] == {"regconfig": "simple"} for call in execute_calls)


def test_drop_fulltext_columns_drops_schema_objects():
    """Drop removes fulltext schema objects."""
    engine = _FakeEngine()

    results = drop_fulltext_columns(
        fake_maintenance_context(engine),
        drop_indexes=True,
    )

    assert [result.action for result in results] == [FullTextAction.DROP, FullTextAction.DROP]
    assert all(result.status == "applied" for result in results)
    statements = [call[1] for call in engine.connection.calls]
    assert any(
        "DROP INDEX IF EXISTS public.idx_gin_concept_name_tsvector" in statement
        for statement in statements
    )
    assert any(
        "ALTER TABLE public.concept DROP COLUMN IF EXISTS concept_name_tsvector" in statement
        for statement in statements
    )
    assert CONCEPT_NAME_TSVECTOR_COLUMN not in Concept.__table__.c


@pytest.mark.parametrize(
    "fn_name",
    [
        "_install_fulltext_columns",
        "populate_fulltext_columns",
        "drop_fulltext_columns",
    ],
)
def test_fulltext_management_requires_postgresql(fresh_engine, fresh_resolved, fn_name):
    """Fulltext management APIs reject non-PostgreSQL engines."""
    engine = fresh_engine
    fn = {
        "_install_fulltext_columns": _install_fulltext_columns,
        "populate_fulltext_columns": populate_fulltext_columns,
        "drop_fulltext_columns": drop_fulltext_columns,
    }[fn_name]
    with pytest.raises(RuntimeError) as exc_info:
        fn(MaintenanceContext(resolved=fresh_resolved, engine=engine, vocab_engine=engine))

    assert "not supported by the SQLite backend" in str(exc_info.value)


@pytest.mark.postgresql
@pytest.mark.db_dialect
def test_fulltext_install_cli_passes_options(monkeypatch, pg_db, cleanup_after_test):
    """CLI forwards install options to the fulltext handler implementation.

    Needs a genuinely reachable connection: create_cdm_engine() registers/
    checks schema claims against the real connection as it builds its
    engine, so a fake "localhost" one fails there before this test's
    mocked-out _install_fulltext_columns is ever reached.

    test_only=False: OmopAlchemyConfig.cdm_db requires is_test=False, and
    Resolver.resolve_package_config() enforces that it matches the
    connection's own test_only.
    """

    calls: dict[str, object] = {}

    url = sa.engine.make_url(pg_db.connection.engine.url)
    cfg = StackConfig.for_session(
        connections={
            "db": ConnectionConfig(
                dialect=url.drivername,
                host=url.host,
                port=url.port,
                user=url.username,
                password=url.password,
                database_name=url.database,
                test_only=False,
            )
        },
        databases={"cdm_db": CDMDatabaseConfig(connection="db", cdm_schema="public")},
    )
    monkeypatch.setattr(
        "omop_alchemy.config.load_stack_config",
        lambda: cfg,
    )
    resolved = Resolver(cfg).resolve_database("cdm_db")
    assert isinstance(resolved, ResolvedCDMDatabase)
    engines = create_cdm_engines(resolved, register_claims=False, enforce_revision=False)
    try:
        # The shared test database already holds tables, so only the revision is missing.
        for spec_at_schema in SPEC.at_each_schema(engines[0]):
            stamp(spec_at_schema, engines[0], HEAD)
    finally:
        for engine in dict.fromkeys(engines):
            engine.dispose()

    def drop_version_table() -> None:
        with pg_db.connection.engine.begin() as connection:
            connection.execute(sa.text(f"DROP TABLE IF EXISTS public.{SPEC.version_table}"))

    cleanup_after_test(drop_version_table)

    def fake_install_fulltext_columns(
        engine: object,
        *,
        create_indexes: bool = True,
        fastupdate: bool = False,
        dry_run: bool = False,
        resolved: object = None,
    ):
        calls["engine"] = engine
        calls["create_indexes"] = create_indexes
        calls["fastupdate"] = fastupdate
        calls["dry_run"] = dry_run
        return (
            FullTextResult(
                target_name="concept",
                table_name="concept",
                source_column_name="concept_name",
                vector_column_name=CONCEPT_NAME_TSVECTOR_COLUMN,
                index_name="idx_gin_concept_name_tsvector",
                action=FullTextAction.INSTALL,
                status=Status.PLANNED,
                detail="tsvector column and GIN index would be installed",
            ),
        )

    monkeypatch.setattr(
        "omop_alchemy.maintenance.cli_fulltext._install_fulltext_columns",
        fake_install_fulltext_columns,
    )

    result = runner.invoke(
        app,
        [
            "fulltext",
            "install",
            "--dry-run",
            "--fastupdate",
        ],
    )

    assert result.exit_code == 0
    assert calls["fastupdate"] is True
    assert calls["dry_run"] is True
    assert "fulltext install" in result.stdout

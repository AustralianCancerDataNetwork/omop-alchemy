"""Schema revisions: version scope per database, the engine gate, the migrate commands and revision steps."""

from __future__ import annotations

from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path

import pytest
import sqlalchemy as sa
import typer.testing
from oa_configurator import (
    CDMDatabaseConfig,
    ConnectionConfig,
    ResolvedCDMDatabase,
    Resolver,
    Role,
    StackConfig,
    create_db,
    physical_schema_of,
)
from oa_configurator.domains.resources.schema import ResolvedConnection
from oa_configurator.migrations import (
    HEAD,
    current_revision,
    head_revision,
    upgrade,
    validate_chain,
    version_table_name,
)
from orm_loader.helpers import Base

from omop_alchemy.config import MAINTENANCE_SCHEMA, create_cdm_engines
from omop_alchemy.errors import SchemaVersionError
from omop_alchemy.maintenance.cli import app
from omop_alchemy.maintenance.cli_migrate import collect_revision_status
from omop_alchemy.maintenance.cli_schema_doctor import collect_doctor_report
from omop_alchemy.maintenance.context import MaintenanceContext
from omop_alchemy.migrate import (
    SPEC,
    VERSION_TABLE_PREFIX,
    _entry_version_tables,
    check_schema_revision,
    create_cdm_database,
    database_is_new,
    migration_extras,
    orphaned_version_tables,
)

runner = typer.testing.CliRunner()


@contextmanager
def cdm_engines(
    resolved: ResolvedCDMDatabase, **kwargs: bool
) -> Generator[tuple[sa.Engine, sa.Engine]]:
    primary, vocab = create_cdm_engines(resolved, **kwargs)
    try:
        yield primary, vocab
    finally:
        for engine in dict.fromkeys((primary, vocab)):
            engine.dispose()


def split_resolved(directory: Path) -> ResolvedCDMDatabase:
    return ResolvedCDMDatabase(
        name="split",
        connection=ConnectionConfig(
            dialect="sqlite", database_name=str(directory / "primary.db")
        ).resolve("primary"),
        schema_name=None,
        vocab_connection=ConnectionConfig(
            dialect="sqlite", database_name=str(directory / "vocab.db")
        ).resolve("vocab"),
        vocab_schema=None,
        results_schema=None,
    )


def version_table(engine: sa.Engine) -> str:
    """The qualified name of the table recording *engine*'s revision."""
    schema = physical_schema_of(engine, schema_tag=MAINTENANCE_SCHEMA)
    name = SPEC.table_name(engine)
    return f"{schema}.{name}" if schema else name


def set_revision(engine: sa.Engine, revision: str) -> None:
    with engine.begin() as connection:
        connection.execute(
            sa.text(f"UPDATE {version_table(engine)} SET version_num = :revision"),
            {"revision": revision},
        )


def drop_version_table(engine: sa.Engine) -> None:
    with engine.begin() as connection:
        connection.execute(sa.text(f"DROP TABLE {version_table(engine)}"))


@pytest.fixture
def cli_database(fresh_resolved: ResolvedCDMDatabase, monkeypatch: pytest.MonkeyPatch):
    """The SQLite test database as the one the migrate commands address."""
    monkeypatch.setattr(
        "omop_alchemy.config.get_cdm_context",
        lambda database=None: (
            type("Config", (), {"cdm_db": "cdm", "athena_source_path": None})(),
            fresh_resolved,
        ),
    )
    return fresh_resolved


def test_revisions_form_one_sequential_chain():
    validate_chain(SPEC)
    assert head_revision(SPEC) == "0001"


def test_reader_leaves_a_new_database_unversioned(fresh_resolved):
    with cdm_engines(fresh_resolved, register_claims=False) as (primary, _):
        assert current_revision(SPEC, primary) is None
        assert database_is_new(primary)


def test_writer_stamps_a_new_database_at_head(fresh_resolved):
    with cdm_engines(fresh_resolved) as (primary, _):
        assert current_revision(SPEC, primary) == head_revision(SPEC)


def test_database_with_tables_is_not_new(fresh_resolved):
    create_db(fresh_resolved, Base.metadata)
    with cdm_engines(fresh_resolved, enforce_revision=False) as (primary, _):
        assert not database_is_new(primary)


def test_database_with_tables_and_no_revision_is_refused(fresh_resolved):
    create_db(fresh_resolved, Base.metadata)
    with pytest.raises(SchemaVersionError, match="migrate upgrade") as raised:
        create_cdm_engines(fresh_resolved)
    assert raised.value.current is None
    assert raised.value.expected == head_revision(SPEC)


def test_refusal_leaves_the_database_unversioned(fresh_resolved):
    create_db(fresh_resolved, Base.metadata)
    with pytest.raises(SchemaVersionError):
        create_cdm_engines(fresh_resolved, register_claims=False)
    with cdm_engines(fresh_resolved, enforce_revision=False) as (primary, _):
        assert current_revision(SPEC, primary) is None


def test_database_recorded_by_a_newer_version_is_refused(fresh_resolved):
    with cdm_engines(fresh_resolved) as (primary, _):
        set_revision(primary, "9999")
    with pytest.raises(SchemaVersionError, match="Upgrade the package"):
        create_cdm_engines(fresh_resolved)


def test_gate_can_be_skipped(fresh_resolved):
    create_db(fresh_resolved, Base.metadata)
    with cdm_engines(fresh_resolved, enforce_revision=False) as (primary, _):
        assert current_revision(SPEC, primary) is None


def test_check_schema_revision_accepts_a_database_at_head(fresh_resolved):
    with cdm_engines(fresh_resolved) as (primary, _):
        check_schema_revision(primary, writable=False)


def test_each_database_of_a_split_deployment_is_versioned_on_its_own(tmp_path):
    resolved = split_resolved(tmp_path)
    with cdm_engines(resolved) as (primary, vocab):
        assert primary is not vocab
        assert current_revision(SPEC, primary) == head_revision(SPEC)
        assert current_revision(SPEC, vocab) == head_revision(SPEC)
        set_revision(vocab, "9999")
    with pytest.raises(SchemaVersionError):
        create_cdm_engines(resolved)


def test_hosted_roles_follow_the_database(tmp_path, fresh_resolved, fresh_engine):
    colocated = MaintenanceContext(
        resolved=fresh_resolved, engine=fresh_engine, vocab_engine=fresh_engine
    )
    assert colocated.hosted_roles(fresh_engine) == tuple(role.value for role in Role)

    resolved = split_resolved(tmp_path)
    with cdm_engines(resolved) as (primary, vocab):
        split = MaintenanceContext(resolved=resolved, engine=primary, vocab_engine=vocab)
        assert split.hosted_roles(primary) == (Role.PRIMARY.value, Role.RESULTS.value)
        assert split.hosted_roles(vocab) == (Role.VOCAB.value,)


def test_each_database_entry_records_its_revision_in_a_table_of_its_own(fresh_resolved):
    with cdm_engines(fresh_resolved) as (primary, _):
        assert SPEC.table_name(primary) == version_table_name(
            VERSION_TABLE_PREFIX, fresh_resolved.name
        )


def test_a_bind_not_built_for_an_entry_cannot_be_versioned():
    engine = sa.create_engine("sqlite://")
    with pytest.raises(ValueError, match="create_cdm_engines"):
        SPEC.table_name(engine)


def postgres_stack_for_users(primary_user: str, vocab_user: str) -> StackConfig:
    """One Postgres database addressed by two connection entries under different users."""

    def entry(user: str) -> ConnectionConfig:
        return ConnectionConfig(
            dialect="postgresql+psycopg",
            host="db.example",
            port=5432,
            database_name="cdm",
            user=user,
        )

    return StackConfig.for_session(
        connections={"primary": entry(primary_user), "vocab": entry(vocab_user)},
        databases={"cdm": CDMDatabaseConfig(connection="primary", vocab_connection="vocab")},
    )


@pytest.fixture
def one_file_two_engines(tmp_path, monkeypatch):
    """A CDM entry whose primary and vocab engines address one SQLite file, as two logins would one database."""
    monkeypatch.setattr(ResolvedConnection, "uses_same_engine_as", lambda self, other: False)
    path = str(tmp_path / "shared.db")
    stack = StackConfig.for_session(
        connections={
            name: ConnectionConfig(dialect="sqlite", database_name=path, test_only=True)
            for name in ("primary", "vocab")
        },
        databases={"cdm": CDMDatabaseConfig(connection="primary", vocab_connection="vocab")},
    )
    return stack, resolve_cdm(stack, "cdm")


def test_two_engines_on_one_database_each_record_their_own_revision(one_file_two_engines):
    _, resolved = one_file_two_engines
    with cdm_engines(resolved) as (primary, vocab):
        assert primary is not vocab
        assert SPEC.table_name(vocab) == version_table_name(
            VERSION_TABLE_PREFIX, resolved.name, Role.VOCAB
        )
        assert SPEC.table_name(primary) != SPEC.table_name(vocab)
        assert current_revision(SPEC, primary) == current_revision(SPEC, vocab) == "0001"
        set_revision(vocab, "9999")
    with pytest.raises(SchemaVersionError):
        create_cdm_engines(resolved)


def test_two_engines_on_one_database_serve_their_own_roles(one_file_two_engines):
    _, resolved = one_file_two_engines
    with cdm_engines(resolved) as (primary, vocab):
        context = MaintenanceContext(resolved=resolved, engine=primary, vocab_engine=vocab)
        assert context.engines == (primary, vocab)
        assert context.hosted_roles(primary) == (Role.PRIMARY.value, Role.RESULTS.value)
        assert context.hosted_roles(vocab) == (Role.VOCAB.value,)


def test_both_version_tables_of_two_logins_on_one_database_are_accounted_for():
    stack = postgres_stack_for_users("reader", "writer")
    entry = CDMDatabaseConfig(connection="primary", vocab_connection="vocab")
    here = stack.connections["primary"].physical_key()
    assert _entry_version_tables(stack, "cdm", entry, here) == {
        version_table_name(VERSION_TABLE_PREFIX, "cdm"),
        version_table_name(VERSION_TABLE_PREFIX, "cdm", Role.VOCAB),
    }


def duckdb_stack(path: Path, *names: str) -> StackConfig:
    """One DuckDB file holding one CDM entry per name, each in a schema of its own."""
    return StackConfig.for_session(
        connections={"file": ConnectionConfig(dialect="duckdb", database_name=str(path))},
        databases={name: CDMDatabaseConfig(connection="file", cdm_schema=name) for name in names},
    )


def resolve_cdm(stack: StackConfig, name: str) -> ResolvedCDMDatabase:
    resolved = Resolver(stack).resolve_database(name)
    assert isinstance(resolved, ResolvedCDMDatabase)
    return resolved


@pytest.mark.duckdb
@pytest.mark.db_dialect
def test_entries_on_one_database_are_versioned_and_gated_independently(tmp_path):
    stack = duckdb_stack(tmp_path / "shared.duckdb", "cdm_a", "cdm_b")
    resolved_a, resolved_b = resolve_cdm(stack, "cdm_a"), resolve_cdm(stack, "cdm_b")

    with cdm_engines(resolved_a) as (engine_a, _), cdm_engines(resolved_b) as (engine_b, _):
        assert SPEC.table_name(engine_a) != SPEC.table_name(engine_b)
        inspector = sa.inspect(engine_a)
        maintenance = physical_schema_of(engine_a, schema_tag=MAINTENANCE_SCHEMA)
        assert {
            SPEC.table_name(engine_a),
            SPEC.table_name(engine_b),
        } <= set(inspector.get_table_names(schema=maintenance))
        set_revision(engine_b, "9999")

    with cdm_engines(resolved_a):
        pass
    with pytest.raises(SchemaVersionError):
        create_cdm_engines(resolved_b)


def test_a_renamed_entry_leaves_an_orphaned_version_table(tmp_path):
    path = tmp_path / "renamed.db"
    stack = StackConfig.for_session(
        connections={"file": ConnectionConfig(dialect="sqlite", database_name=str(path))},
        databases={"before": CDMDatabaseConfig(connection="file")},
    )
    with cdm_engines(resolve_cdm(stack, "before")) as (primary, _):
        assert orphaned_version_tables(stack, primary) == ()

        renamed = StackConfig.for_session(
            connections=stack.connections, databases={"after": CDMDatabaseConfig(connection="file")}
        )
        assert orphaned_version_tables(renamed, primary) == (
            version_table_name(VERSION_TABLE_PREFIX, "before"),
        )


def test_status_lists_orphaned_version_tables(tmp_path, monkeypatch):
    before = StackConfig.for_session(
        connections={
            "file": ConnectionConfig(dialect="sqlite", database_name=str(tmp_path / "cli.db"))
        },
        databases={"before": CDMDatabaseConfig(connection="file")},
    )
    renamed = StackConfig.for_session(
        connections=before.connections, databases={"after": CDMDatabaseConfig(connection="file")}
    )
    monkeypatch.setattr(
        "omop_alchemy.config.get_cdm_context",
        lambda database=None: (
            type("Config", (), {"cdm_db": "before", "athena_source_path": None})(),
            resolve_cdm(before, "before"),
        ),
    )
    monkeypatch.setattr("omop_alchemy.maintenance.cli_migrate.load_stack_config", lambda: renamed)
    runner.invoke(app, ["migrate", "upgrade"])

    result = runner.invoke(app, ["migrate", "status"])

    assert "Orphaned version tables" in result.output
    assert version_table_name(VERSION_TABLE_PREFIX, "before") in result.output


def write_toy_revisions(directory: Path) -> None:
    directory.mkdir()
    (directory / "0001_create.py").write_text(
        '"""create"""\n'
        "revision = '0001'\n"
        "down_revision = None\n"
        "def upgrade():\n"
        "    import sqlalchemy as sa\n"
        "    from omop_alchemy.migrate.steps import create_table_if_missing\n"
        "    for tag in ('primary', 'vocab'):\n"
        "        create_table_if_missing(f'toy_{tag}', sa.Column('id', sa.Integer, primary_key=True), schema_tag=tag)\n"
    )
    (directory / "0002_add.py").write_text(
        '"""add"""\n'
        "revision = '0002'\n"
        "down_revision = '0001'\n"
        "def upgrade():\n"
        "    import sqlalchemy as sa\n"
        "    from omop_alchemy.migrate.steps import add_column_if_missing\n"
        "    for tag in ('primary', 'vocab'):\n"
        "        add_column_if_missing(f'toy_{tag}', sa.Column('extra', sa.Integer), schema_tag=tag)\n"
    )


def table_columns(engine: sa.Engine, table_name: str) -> set[str]:
    inspector = sa.inspect(engine)
    if not inspector.has_table(table_name):
        return set()
    return {column["name"] for column in inspector.get_columns(table_name)}


def test_steps_change_only_tables_the_database_hosts(tmp_path):
    write_toy_revisions(tmp_path / "versions")
    spec = replace(SPEC, versions=tmp_path / "versions")
    resolved = split_resolved(tmp_path)
    with cdm_engines(resolved, enforce_revision=False) as (primary, vocab):
        context = MaintenanceContext(resolved=resolved, engine=primary, vocab_engine=vocab)
        for engine in (primary, vocab):
            upgrade(spec, engine, extras=migration_extras(context.hosted_roles(engine)))
        assert table_columns(primary, "toy_primary") == {"id", "extra"}
        assert table_columns(primary, "toy_vocab") == set()
        assert table_columns(vocab, "toy_vocab") == {"id", "extra"}
        assert table_columns(vocab, "toy_primary") == set()
        assert current_revision(spec, primary) == current_revision(spec, vocab) == "0002"


def test_steps_skip_a_change_the_database_already_has(tmp_path, fresh_resolved):
    write_toy_revisions(tmp_path / "versions")
    spec = replace(SPEC, versions=tmp_path / "versions")
    with cdm_engines(fresh_resolved, enforce_revision=False) as (primary, _):
        with primary.begin() as connection:
            connection.execute(
                sa.text("CREATE TABLE toy_primary (id INTEGER PRIMARY KEY, extra INTEGER)")
            )
        upgrade(spec, primary, extras=migration_extras(role.value for role in Role))
        assert table_columns(primary, "toy_primary") == {"id", "extra"}
        assert table_columns(primary, "toy_vocab") == {"id", "extra"}


def test_revision_without_hosted_tags_extra_fails_clearly(tmp_path, fresh_resolved):
    write_toy_revisions(tmp_path / "versions")
    spec = replace(SPEC, versions=tmp_path / "versions")
    with (
        cdm_engines(fresh_resolved, enforce_revision=False) as (primary, _),
        pytest.raises(Exception, match="hosted_tags"),
    ):
        upgrade(spec, primary)


def test_status_reports_a_new_database_as_ready(cli_database):
    result = runner.invoke(app, ["migrate", "status"])
    assert result.exit_code == 0, result.output
    assert "READY" in result.output


def test_status_of_an_unversioned_database_exits_nonzero(cli_database):
    create_db(cli_database, Base.metadata)
    result = runner.invoke(app, ["migrate", "status"])
    assert result.exit_code == 1, result.output
    assert "MISMATCH" in result.output


def test_upgrade_records_the_baseline_on_an_unversioned_database(cli_database):
    create_db(cli_database, Base.metadata)
    dry = runner.invoke(app, ["migrate", "upgrade", "--dry-run"])
    assert dry.exit_code == 0, dry.output
    assert "PLANNED" in dry.output
    assert runner.invoke(app, ["migrate", "status"]).exit_code == 1

    applied = runner.invoke(app, ["migrate", "upgrade"])
    assert applied.exit_code == 0, applied.output
    assert "APPLIED" in applied.output
    assert runner.invoke(app, ["migrate", "status"]).exit_code == 0
    with cdm_engines(cli_database) as (primary, _):
        assert current_revision(SPEC, primary) == head_revision(SPEC)


def test_upgrade_stamps_a_new_database_instead_of_replaying(cli_database):
    result = runner.invoke(app, ["migrate", "upgrade"])
    assert result.exit_code == 0, result.output
    assert "new database" in result.output
    with cdm_engines(cli_database, register_claims=False) as (primary, _):
        assert current_revision(SPEC, primary) == head_revision(SPEC)


def test_stamp_records_a_revision_without_running_it(cli_database):
    create_db(cli_database, Base.metadata)
    result = runner.invoke(app, ["migrate", "stamp", HEAD, "--yes"])
    assert result.exit_code == 0, result.output
    with cdm_engines(cli_database) as (primary, _):
        assert current_revision(SPEC, primary) == head_revision(SPEC)


def test_history_lists_the_baseline():
    result = runner.invoke(app, ["migrate", "history"])
    assert result.exit_code == 0
    assert "0001" in result.output


def test_commands_that_write_refuse_an_unversioned_database(cli_database):
    create_db(cli_database, Base.metadata)
    result = runner.invoke(app, ["create-missing-tables"])
    assert result.exit_code == 1
    assert "migrate upgrade" in result.output


def test_diagnostics_run_on_an_unversioned_database(cli_database):
    create_db(cli_database, Base.metadata)
    assert runner.invoke(app, ["doctor"]).exit_code == 0
    assert runner.invoke(app, ["info"]).exit_code == 0


def test_revision_status_names_each_database(fresh_resolved, fresh_engine):
    context = MaintenanceContext(
        resolved=fresh_resolved, engine=fresh_engine, vocab_engine=fresh_engine
    )
    found = collect_revision_status(context)
    assert len(found) == 1
    assert found[0].roles == tuple(role.value for role in Role)


@pytest.mark.duckdb
@pytest.mark.db_dialect
def test_schema_tags_resolve_to_physical_schemas(tmp_path, fresh_duckdb_resolved):
    write_toy_revisions(tmp_path / "versions")
    spec = replace(SPEC, versions=tmp_path / "versions")
    with cdm_engines(fresh_duckdb_resolved, enforce_revision=False) as (primary, _):
        upgrade(spec, primary, extras=migration_extras(role.value for role in Role))
        maintenance = physical_schema_of(primary, schema_tag=MAINTENANCE_SCHEMA)
        assert sa.inspect(primary).has_table(SPEC.table_name(primary), schema=maintenance)
        inspector = sa.inspect(primary)
        for tag in (Role.PRIMARY, Role.VOCAB):
            schema = physical_schema_of(primary, schema_tag=tag)
            assert {
                column["name"] for column in inspector.get_columns(f"toy_{tag}", schema=schema)
            } == {
                "id",
                "extra",
            }


def doctor_revision_check(context: MaintenanceContext):
    report = collect_doctor_report(context)
    check = next(check for check in report.checks if check.name == "schema revision")
    return check, report


def test_doctor_warns_about_an_unversioned_database(fresh_resolved, fresh_engine):
    create_db(fresh_resolved, Base.metadata)
    context = MaintenanceContext(
        resolved=fresh_resolved, engine=fresh_engine, vocab_engine=fresh_engine
    )
    check, report = doctor_revision_check(context)
    assert check.status == "warning"
    assert any("migrate upgrade" in (item.action or "") for item in report.recommendations)


def test_doctor_passes_a_database_at_head(fresh_resolved):
    with cdm_engines(fresh_resolved) as (primary, vocab):
        context = MaintenanceContext(resolved=fresh_resolved, engine=primary, vocab_engine=vocab)
        check, _ = doctor_revision_check(context)
    assert check.status == "passed"


def test_created_database_is_recorded_at_head(fresh_resolved):
    create_cdm_database(fresh_resolved)
    with cdm_engines(fresh_resolved, register_claims=False) as (primary, _):
        assert not database_is_new(primary)
        assert current_revision(SPEC, primary) == head_revision(SPEC)


def test_created_database_is_opened_by_a_writer_without_upgrading(fresh_resolved):
    create_cdm_database(fresh_resolved)
    with cdm_engines(fresh_resolved) as (primary, _):
        check_schema_revision(primary, writable=True)


def test_created_split_database_is_recorded_on_both_databases(tmp_path):
    resolved = split_resolved(tmp_path)
    create_cdm_database(resolved)
    with cdm_engines(resolved) as (primary, vocab):
        assert primary is not vocab
        assert current_revision(SPEC, primary) == current_revision(SPEC, vocab) == "0001"
        assert "person" in sa.inspect(primary).get_table_names()
        assert "concept" in sa.inspect(vocab).get_table_names()

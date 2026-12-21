"""Schema revisions: version scope per schema, the engine gate, the migrate commands and revision steps."""

from __future__ import annotations

import sqlite3
from collections.abc import Generator
from contextlib import closing, contextmanager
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
    qualified,
)
from oa_configurator.migrations import (
    HEAD,
    MigrationError,
    current_revision,
    head_revision,
    stamp,
    upgrade_or_stamp,
    validate_chain,
)
from orm_loader.helpers import Base

from omop_alchemy.config import create_cdm_engines
from omop_alchemy.errors import SchemaVersionError
from omop_alchemy.maintenance.cli import app
from omop_alchemy.maintenance.cli_migrate import collect_revision_status
from omop_alchemy.maintenance.cli_schema_doctor import collect_doctor_report
from omop_alchemy.maintenance.context import MaintenanceContext
from omop_alchemy.migrate import (
    SPEC,
    check_schema_revision,
    create_cdm_database,
    database_is_new,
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


def revisions(engine: sa.Engine) -> set[str | None]:
    """The revision recorded in each schema of *engine*."""
    return {
        current_revision(spec_at_schema, engine) for spec_at_schema in SPEC.at_each_schema(engine)
    }


def is_new(engine: sa.Engine) -> bool:
    return all(
        database_is_new(engine, spec_at_schema) for spec_at_schema in SPEC.at_each_schema(engine)
    )


def set_revision(engine: sa.Engine, revision: str) -> None:
    with engine.begin() as connection:
        for spec_at_schema in SPEC.at_each_schema(connection):
            table = qualified(connection, SPEC.version_table, physical_schema=spec_at_schema.schema)
            connection.execute(
                sa.text(f"UPDATE {table} SET version_num = :revision"), {"revision": revision}
            )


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
    assert head_revision(SPEC) == "0002"


def test_reader_leaves_a_new_database_unversioned(fresh_resolved):
    with cdm_engines(fresh_resolved, register_claims=False) as (primary, _):
        assert revisions(primary) == {None}
        assert is_new(primary)


def test_writer_stamps_a_new_database_at_head(fresh_resolved):
    with cdm_engines(fresh_resolved) as (primary, _):
        assert revisions(primary) == {head_revision(SPEC)}


def test_database_with_tables_is_not_new(fresh_resolved):
    create_db(fresh_resolved, Base.metadata)
    with cdm_engines(fresh_resolved, enforce_revision=False) as (primary, _):
        assert not is_new(primary)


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
        assert revisions(primary) == {None}


def test_database_recorded_by_a_newer_version_is_refused(fresh_resolved):
    with cdm_engines(fresh_resolved) as (primary, _):
        set_revision(primary, "9999")
    with pytest.raises(SchemaVersionError, match="Upgrade the package"):
        create_cdm_engines(fresh_resolved)


def test_gate_can_be_skipped(fresh_resolved):
    create_db(fresh_resolved, Base.metadata)
    with cdm_engines(fresh_resolved, enforce_revision=False) as (primary, _):
        assert revisions(primary) == {None}


def test_check_schema_revision_accepts_a_database_at_head(fresh_resolved):
    with cdm_engines(fresh_resolved) as (primary, _):
        check_schema_revision(primary, writable=False)


def test_each_database_of_a_split_deployment_is_versioned_on_its_own(tmp_path):
    resolved = split_resolved(tmp_path)
    with cdm_engines(resolved) as (primary, vocab):
        assert primary is not vocab
        assert revisions(primary) == {head_revision(SPEC)}
        assert revisions(vocab) == {head_revision(SPEC)}
        set_revision(vocab, "9999")
    with pytest.raises(SchemaVersionError):
        create_cdm_engines(resolved)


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
        inspector = sa.inspect(engine_a)
        for schema in ("cdm_a", "cdm_b"):
            assert inspector.has_table(SPEC.version_table, schema=schema)
        set_revision(engine_b, "9999")

    with cdm_engines(resolved_a):
        pass
    with pytest.raises(SchemaVersionError):
        create_cdm_engines(resolved_b)


def write_toy_revisions(directory: Path) -> None:
    directory.mkdir()
    (directory / "0001_create.py").write_text(
        '"""create"""\n'
        "revision = '0001'\n"
        "down_revision = None\n"
        "def upgrade():\n"
        "    import sqlalchemy as sa\n"
        "    from oa_configurator.migrations import create_table_if_missing\n"
        "    for tag in ('primary', 'vocab'):\n"
        "        create_table_if_missing(f'toy_{tag}', sa.Column('id', sa.Integer, primary_key=True), schema_tag=tag)\n"
    )
    (directory / "0002_add.py").write_text(
        '"""add"""\n'
        "revision = '0002'\n"
        "down_revision = '0001'\n"
        "def upgrade():\n"
        "    import sqlalchemy as sa\n"
        "    from oa_configurator.migrations import add_column_if_missing\n"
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
        for engine in context.engines:
            upgrade_or_stamp(spec, engine)
        assert table_columns(primary, "toy_primary") == {"id", "extra"}
        assert table_columns(primary, "toy_vocab") == set()
        assert table_columns(vocab, "toy_vocab") == {"id", "extra"}
        assert table_columns(vocab, "toy_primary") == set()
        assert (
            {current_revision(s, primary) for s in spec.at_each_schema(primary)}
            == {current_revision(s, vocab) for s in spec.at_each_schema(vocab)}
            == {"0002"}
        )


def test_steps_skip_a_change_the_database_already_has(tmp_path, fresh_resolved):
    write_toy_revisions(tmp_path / "versions")
    spec = replace(SPEC, versions=tmp_path / "versions")
    with cdm_engines(fresh_resolved, enforce_revision=False) as (primary, _):
        with primary.begin() as connection:
            connection.execute(
                sa.text("CREATE TABLE toy_primary (id INTEGER PRIMARY KEY, extra INTEGER)")
            )
        upgrade_or_stamp(spec, primary)
        assert table_columns(primary, "toy_primary") == {"id", "extra"}
        assert table_columns(primary, "toy_vocab") == {"id", "extra"}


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
        assert revisions(primary) == {head_revision(SPEC)}


def test_upgrade_stamps_a_new_database_instead_of_replaying(cli_database):
    result = runner.invoke(app, ["migrate", "upgrade"])
    assert result.exit_code == 0, result.output
    assert "new schema" in result.output
    with cdm_engines(cli_database, register_claims=False) as (primary, _):
        assert revisions(primary) == {head_revision(SPEC)}


def test_stamp_records_a_revision_without_running_it(cli_database):
    create_db(cli_database, Base.metadata)
    result = runner.invoke(app, ["migrate", "stamp", HEAD, "--yes"])
    assert result.exit_code == 0, result.output
    with cdm_engines(cli_database) as (primary, _):
        assert revisions(primary) == {head_revision(SPEC)}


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
    assert found[0].roles == tuple(sorted(Role))


@pytest.mark.duckdb
@pytest.mark.db_dialect
def test_schema_tags_resolve_to_physical_schemas(tmp_path, fresh_duckdb_resolved):
    write_toy_revisions(tmp_path / "versions")
    spec = replace(SPEC, versions=tmp_path / "versions")
    with cdm_engines(fresh_duckdb_resolved, enforce_revision=False) as (primary, _):
        upgrade_or_stamp(spec, primary)
        inspector = sa.inspect(primary)
        for spec_at_schema in spec.at_each_schema(primary):
            assert inspector.has_table(spec.version_table, schema=spec_at_schema.schema)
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
        assert not is_new(primary)
        assert revisions(primary) == {head_revision(SPEC)}


def test_created_database_is_opened_by_a_writer_without_upgrading(fresh_resolved):
    create_cdm_database(fresh_resolved)
    with cdm_engines(fresh_resolved) as (primary, _):
        check_schema_revision(primary, writable=True)


def test_created_split_database_is_recorded_on_both_databases(tmp_path):
    resolved = split_resolved(tmp_path)
    create_cdm_database(resolved)
    with cdm_engines(resolved) as (primary, vocab):
        assert primary is not vocab
        assert revisions(primary) == revisions(vocab) == {head_revision(SPEC)}
        assert "person" in sa.inspect(primary).get_table_names()
        assert "concept" in sa.inspect(vocab).get_table_names()


def with_dated_columns(resolved: ResolvedCDMDatabase, engine: sa.Engine) -> str:
    """Give ``source_to_concept_map`` the columns it had at revision 0001 and record 0001.

    Returns
    -------
    str
        The qualified table name.
    """
    create_db(resolved, Base.metadata)
    stcm = "source_to_concept_map"
    with engine.begin() as connection:
        table = qualified(
            connection, stcm, physical_schema=physical_schema_of(connection, schema_tag=Role.VOCAB)
        )
        for column in ("start_date", "start_datetime", "end_date", "end_datetime"):
            connection.execute(sa.text(f"ALTER TABLE {table} ADD COLUMN {column} DATE"))
    for spec_at_schema in SPEC.at_each_schema(engine):
        stamp(spec_at_schema, engine, "0001")
    return table


def stcm_state(engine: sa.Engine) -> tuple[set[str], set[str | None]]:
    inspector = sa.inspect(engine)
    schema = physical_schema_of(engine, schema_tag=Role.VOCAB)
    return (
        {
            column["name"]
            for column in inspector.get_columns("source_to_concept_map", schema=schema)
        },
        {index["name"] for index in inspector.get_indexes("source_to_concept_map", schema=schema)},
    )


def test_revision_0002_removes_the_columns_beyond_the_specification(fresh_resolved):
    with cdm_engines(fresh_resolved, enforce_revision=False) as (primary, _):
        with_dated_columns(fresh_resolved, primary)
        _, indexes = stcm_state(primary)

        upgrade_or_stamp(SPEC, primary)

        columns, remaining = stcm_state(primary)
        assert columns.isdisjoint({"start_date", "start_datetime", "end_date", "end_datetime"})
        assert remaining == indexes
        assert revisions(primary) == {"0002"}


@pytest.mark.duckdb
@pytest.mark.db_dialect
def test_revision_0002_recreates_the_indexes_duckdb_drops(fresh_duckdb_resolved):
    with cdm_engines(fresh_duckdb_resolved, enforce_revision=False) as (primary, _):
        with_dated_columns(fresh_duckdb_resolved, primary)
        _, indexes = stcm_state(primary)
        assert indexes

        upgrade_or_stamp(SPEC, primary)

        columns, remaining = stcm_state(primary)
        assert "start_date" not in columns
        assert remaining == indexes


def test_revision_0002_refuses_to_discard_values(fresh_resolved):
    with cdm_engines(fresh_resolved, enforce_revision=False) as (primary, _):
        table = with_dated_columns(fresh_resolved, primary)
        database = primary.url.database
        assert database is not None
        with closing(sqlite3.connect(database)) as connection, connection:
            connection.execute(
                f"INSERT INTO {table} (source_code, source_concept_id, source_vocabulary_id,"
                " target_concept_id, target_vocabulary_id, valid_start_date, valid_end_date,"
                " end_date) VALUES ('a', 0, 'v', 1, 'v', '2020-01-01', '2099-12-31', '2021-01-01')"
            )

        with pytest.raises(MigrationError, match="1 rows of source_to_concept_map"):
            upgrade_or_stamp(SPEC, primary)

        assert "end_date" in stcm_state(primary)[0]
        assert revisions(primary) == {"0001"}

"""Installed full-text sidecars are reported as optional, not as drift."""

from __future__ import annotations

from collections.abc import Iterator

import pytest
import sqlalchemy as sa
from oa_configurator import Role
from oa_configurator.testing import ScopedTestSchema, scoped_test_schema

from omop_alchemy.backends import PostgresBackend
from omop_alchemy.maintenance._cli_utils import Status
from omop_alchemy.maintenance.cli_fulltext import _install_fulltext_columns
from omop_alchemy.maintenance.cli_schema_reconcile import (
    ReconciliationIssue,
    SchemaReconciliationReport,
    is_blocking_issue,
    reconcile_schema,
)
from omop_alchemy.maintenance.cli_schema_tables import _create_missing_tables
from omop_alchemy.maintenance.context import MaintenanceContext
from tests.conftest import require_cdm

pytestmark = [pytest.mark.postgresql, pytest.mark.db_dialect]

_CONCEPT_TARGET = PostgresBackend().fulltext_targets[0]


@pytest.fixture
def installed(pg_db) -> Iterator[ScopedTestSchema]:
    """A scoped schema with every table created and the sidecars installed."""
    with scoped_test_schema(pg_db.resolved, prefix="reconcile_fulltext") as scoped:
        context = MaintenanceContext(
            resolved=require_cdm(scoped.resolved),
            engine=scoped.engine,
            vocab_engine=scoped.engine,
        )
        _create_missing_tables(context)
        _install_fulltext_columns(context)
        yield scoped


def _reconcile(scoped: ScopedTestSchema) -> SchemaReconciliationReport:
    return reconcile_schema(
        MaintenanceContext(
            resolved=require_cdm(scoped.resolved),
            engine=scoped.engine,
            vocab_engine=scoped.engine,
        ),
        vocabulary_included=True,
    )


def _sidecar_issues(report: SchemaReconciliationReport) -> list[ReconciliationIssue]:
    names = {
        name
        for config in PostgresBackend().fulltext_targets
        for name in (config.vector_column_name, config.index_name)
    }
    return [issue for issue in report.issues if issue.object_name in names]


def _execute(scoped: ScopedTestSchema, statement: str) -> None:
    schema = scoped.schemas[Role.PRIMARY]
    with scoped.engine.begin() as connection:
        connection.execute(sa.text(statement.format(schema=schema)))


def test_installed_sidecars_are_optional_and_not_blocking(installed: ScopedTestSchema) -> None:
    report = _reconcile(installed)

    assert {issue.status for issue in _sidecar_issues(report)} == {Status.OPTIONAL}
    assert len(_sidecar_issues(report)) == 4
    assert not any(issue.status == Status.UNEXPECTED for issue in report.issues)
    blocking = [issue for issue in report.issues if is_blocking_issue(issue)]
    assert {issue.component for issue in blocking} <= {"cluster"}


def test_column_without_its_index_is_a_warning(installed: ScopedTestSchema) -> None:
    _execute(installed, f'DROP INDEX "{{schema}}"."{_CONCEPT_TARGET.index_name}"')

    issues = {
        issue.object_name: issue
        for issue in _sidecar_issues(_reconcile(installed))
        if issue.table_name == _CONCEPT_TARGET.table_name
    }

    assert issues[_CONCEPT_TARGET.vector_column_name].status == Status.WARNING
    assert "without its index" in issues[_CONCEPT_TARGET.vector_column_name].detail
    assert "omop-alchemy fulltext install" in issues[_CONCEPT_TARGET.vector_column_name].detail
    assert _CONCEPT_TARGET.index_name not in issues
    assert not is_blocking_issue(issues[_CONCEPT_TARGET.vector_column_name])


def test_index_without_its_column_is_a_warning(installed: ScopedTestSchema) -> None:
    _execute(
        installed,
        f'ALTER TABLE "{{schema}}"."{_CONCEPT_TARGET.table_name}" '
        f'RENAME COLUMN "{_CONCEPT_TARGET.vector_column_name}" TO "renamed_tsvector"',
    )

    issues = {
        issue.object_name: issue
        for issue in _reconcile(installed).issues
        if issue.table_name == _CONCEPT_TARGET.table_name
    }

    assert issues[_CONCEPT_TARGET.index_name].status == Status.WARNING
    assert issues["renamed_tsvector"].status == Status.UNEXPECTED


def test_unrelated_index_stays_unexpected(installed: ScopedTestSchema) -> None:
    _execute(installed, 'CREATE INDEX idx_unrelated ON "{schema}".concept (domain_id)')

    issues = {issue.object_name: issue for issue in _reconcile(installed).issues}

    assert issues["idx_unrelated"].status == Status.UNEXPECTED
    assert issues[_CONCEPT_TARGET.index_name].status == Status.OPTIONAL

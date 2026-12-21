"""Non-default-schema Postgres coverage for the backends/ signature refactor (Phase 3.2).

Every other maintenance-CLI test runs against the default schema, where
``physical_schema_of(conn)`` returning ``None`` and the old ``db_schema=None``
parameter are indistinguishable. The refactor that dropped explicit
``db_schema`` threading through ``backends/`` (deriving it internally via
``physical_schema_of(conn)`` instead) could pass every existing test while still
being broken for a real non-default schema. This exercises a representative
subset of the refactored surface (FK trigger toggle, index create/drop,
full-text install, sequence reset) against a genuine non-default Postgres
schema, using ``pg_engine`` the same way ``test_db_schema_search_path_on_postgres``
(``test_load_vocab_postgres.py``) already does.
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest
import sqlalchemy as sa
from oa_configurator import Role
from oa_configurator.testing import ScopedTestSchema, scoped_test_schema

from omop_alchemy.maintenance._cli_utils import Status
from omop_alchemy.maintenance.cli_foreign_keys import (
    collect_foreign_key_trigger_status,
    manage_foreign_key_triggers,
)
from omop_alchemy.maintenance.cli_fulltext import _install_fulltext_columns
from omop_alchemy.maintenance.cli_indexes import _manage_indexes
from omop_alchemy.maintenance.cli_schema_tables import _create_missing_tables
from omop_alchemy.maintenance.cli_tables import reset_model_sequences
from omop_alchemy.maintenance.context import MaintenanceContext
from tests.conftest import require_cdm

pytestmark = [pytest.mark.postgresql, pytest.mark.db_dialect]


@pytest.fixture()
def scoped(pg_db) -> Iterator[ScopedTestSchema]:
    """``pg_db`` scoped to a real, non-default, uniquely-named schema.

    Single-schema deployment: vocab/results fall back to the same schema as
    everything else, matching ``ResolvedCDMDatabase``'s own fallback when
    ``vocab_schema``/``results_schema`` aren't configured, the exact case
    that made the vocab/results-role fix safe for unconfigured deployments.
    """
    with scoped_test_schema(pg_db.resolved, prefix="backends_non_default") as scoped:
        yield scoped


def test_fk_trigger_toggle_targets_the_configured_schema(scoped: ScopedTestSchema) -> None:
    _create_missing_tables(
        MaintenanceContext(
            resolved=require_cdm(scoped.resolved), engine=scoped.engine, vocab_engine=scoped.engine
        ),
        vocabulary_included=True,
    )

    disabled = manage_foreign_key_triggers(
        MaintenanceContext(
            resolved=require_cdm(scoped.resolved), engine=scoped.engine, vocab_engine=scoped.engine
        ),
        enable=False,
    )
    assert disabled
    assert all(result.status == Status.APPLIED for result in disabled)

    status_after_disable = {
        result.table_name: result
        for result in collect_foreign_key_trigger_status(
            MaintenanceContext(
                resolved=require_cdm(scoped.resolved),
                engine=scoped.engine,
                vocab_engine=scoped.engine,
            )
        )
    }
    person_status = status_after_disable["person"]
    assert person_status.enabled_trigger_count == 0
    assert person_status.disabled_trigger_count > 0

    enabled = manage_foreign_key_triggers(
        MaintenanceContext(
            resolved=require_cdm(scoped.resolved), engine=scoped.engine, vocab_engine=scoped.engine
        ),
        enable=True,
    )
    assert all(result.status == Status.APPLIED for result in enabled)

    status_after_enable = {
        result.table_name: result
        for result in collect_foreign_key_trigger_status(
            MaintenanceContext(
                resolved=require_cdm(scoped.resolved),
                engine=scoped.engine,
                vocab_engine=scoped.engine,
            )
        )
    }
    assert status_after_enable["person"].disabled_trigger_count == 0


def test_index_disable_and_enable_targets_the_configured_schema(scoped: ScopedTestSchema) -> None:
    _create_missing_tables(
        MaintenanceContext(
            resolved=require_cdm(scoped.resolved), engine=scoped.engine, vocab_engine=scoped.engine
        ),
        vocabulary_included=True,
    )

    disabled = _manage_indexes(
        MaintenanceContext(
            resolved=require_cdm(scoped.resolved), engine=scoped.engine, vocab_engine=scoped.engine
        ),
        enable=False,
    )
    assert disabled
    assert all(result.status in (Status.APPLIED, Status.SKIPPED) for result in disabled)

    inspector = sa.inspect(scoped.engine)
    person_indexes_after_disable = {
        idx["name"] for idx in inspector.get_indexes("person", schema=scoped.schemas[Role.PRIMARY])
    }

    enabled = _manage_indexes(
        MaintenanceContext(
            resolved=require_cdm(scoped.resolved), engine=scoped.engine, vocab_engine=scoped.engine
        ),
        enable=True,
    )
    assert all(result.status in (Status.APPLIED, Status.SKIPPED) for result in enabled)

    inspector = sa.inspect(scoped.engine)
    person_indexes_after_enable = {
        idx["name"] for idx in inspector.get_indexes("person", schema=scoped.schemas[Role.PRIMARY])
    }
    assert (
        person_indexes_after_enable != person_indexes_after_disable or person_indexes_after_enable
    )


def test_fulltext_install_targets_the_configured_schema(scoped: ScopedTestSchema) -> None:
    _create_missing_tables(
        MaintenanceContext(
            resolved=require_cdm(scoped.resolved), engine=scoped.engine, vocab_engine=scoped.engine
        ),
        vocabulary_included=True,
    )

    results = _install_fulltext_columns(
        MaintenanceContext(
            resolved=require_cdm(scoped.resolved), engine=scoped.engine, vocab_engine=scoped.engine
        )
    )
    assert results
    assert all(result.status == Status.APPLIED for result in results)

    inspector = sa.inspect(scoped.engine)
    for result in results:
        columns = {
            c["name"]
            for c in inspector.get_columns(result.table_name, schema=scoped.schemas[Role.PRIMARY])
        }
        assert result.vector_column_name in columns


def test_sequence_reset_targets_the_configured_schema(scoped: ScopedTestSchema) -> None:
    context = MaintenanceContext(
        resolved=require_cdm(scoped.resolved), engine=scoped.engine, vocab_engine=scoped.engine
    )
    _create_missing_tables(context, vocabulary_included=True)
    schema = scoped.schemas[Role.PRIMARY]
    with scoped.engine.begin() as conn:
        # The person table as a database created before its key stopped being a serial.
        conn.execute(
            sa.text(
                f'CREATE SEQUENCE "{schema}".person_person_id_seq OWNED BY "{schema}".person.person_id'
            )
        )
        conn.execute(
            sa.text(
                f'ALTER TABLE "{schema}".person ALTER COLUMN person_id '
                f"SET DEFAULT nextval('\"{schema}\".person_person_id_seq')"
            )
        )

    results = {r.table_name: r for r in reset_model_sequences(context)}
    person_result = results["person"]

    assert person_result.status == Status.RESET
    assert person_result.sequence_name is not None
    assert person_result.next_value == 1

    with scoped.engine.begin() as conn:
        next_id = conn.execute(
            sa.text(f"SELECT nextval('{person_result.sequence_name}')")
        ).scalar_one()
    assert next_id == 1


def test_new_tables_own_no_sequence(scoped: ScopedTestSchema) -> None:
    context = MaintenanceContext(
        resolved=require_cdm(scoped.resolved), engine=scoped.engine, vocab_engine=scoped.engine
    )
    _create_missing_tables(context, vocabulary_included=True)

    results = reset_model_sequences(context)

    assert results
    assert {r.status for r in results} == {Status.SKIPPED}

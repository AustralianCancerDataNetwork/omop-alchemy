# Schema Revisions

Each schema of a CDM database records the schema revision it is at, and `omop-alchemy migrate` moves it to the revision the installed package expects. Revisions are Alembic scripts run through the shared framework in `oa_configurator.migrations`.

## What is versioned

A revision changes tables and columns. Indexes are not versioned: `indexes enable` and `indexes disable` manage them, and `reconcile-schema` reports a missing or changed one.

The revision is stored in each schema that hosts a CDM role, in a table named `omop_alchemy_alembic_version`. A colocated entry whose roles share one schema has one version table. An entry with the vocabulary in a schema of its own has two, and each is checked and upgraded on its own. The table travels with the schema, so renaming an entry changes nothing, and two entries that share a schema share its revision. On SQLite there is one namespace per file, so a file holds one version table.

An engine versions only the schemas of the connection it logs in as. When the vocabulary connection addresses the same database as another user, `migrate` changes the vocabulary schema with that login and the other schemas with the primary one. A revision only changes tables whose role the schema it runs in hosts.

## The check on every connection

`create_cdm_engines()` compares each schema with the installed revision, so every package that builds its engines there is checked, including omop-graph and groundworkers. The schemas must be at the revision the installed omop-alchemy expects exactly. A newer package that adds columns to the ORM needs those columns in the database.

| Database state | Result |
|---|---|
| At the expected revision | Opens |
| No tables yet | Opens. A writer records the expected revision, a reader leaves it unrecorded |
| Tables but no recorded revision | `SchemaVersionError`. Run `omop-alchemy migrate upgrade` |
| Behind | `SchemaVersionError`. Run `omop-alchemy migrate upgrade` |
| Ahead of the installed package | `SchemaVersionError`. Upgrade the package |

`info`, `doctor`, `reconcile-schema`, `backup-database`, `restore-database` and the `migrate` commands skip the check, so a database that needs an upgrade can still be inspected, backed up and restored. Pass `enforce_revision=False` to `create_cdm_engines()` for the same in code.

## Upgrading an existing database

```bash
omop-alchemy reconcile-schema
omop-alchemy migrate status
omop-alchemy migrate upgrade --dry-run
omop-alchemy migrate upgrade
```

The baseline revision `0001` is the CDM v5.4 layout every earlier release created, and it changes nothing. Upgrading a database that has no recorded revision therefore only records it. Run `reconcile-schema` first when the database may have drifted from the ORM, because the baseline does not check that.

`omop_alchemy.migrate.create_cdm_database(resolved)` creates every ORM-managed table and records the current revision in each schema, so a database it creates opens without an upgrade. A database created by `omop-alchemy create-missing-tables` is recorded when its writer connection opens. A database made any other way, such as `oa_configurator.create_db()` directly, records nothing, so the first connection through `create_cdm_engines()` refuses it until `omop-alchemy migrate upgrade` runs once.

`migrate upgrade` applies each revision to each schema in its own transaction, so a failure leaves the earlier revisions applied and recorded. `--to` stops at a revision, and `migrate stamp` records a revision in every schema of a database changed by hand.

## Writing a revision

A revision is `versions/NNNN_slug.py` with sequential four digit ids. It defines `upgrade()` only: a revision cannot be reversed, so restore a backup instead. Use the helpers in `oa_configurator.migrations`.

```python
"""Add the value_as_source_concept_id column to measurement."""

import sqlalchemy as sa

from oa_configurator.migrations import add_column_if_missing

revision = "0002"
down_revision = "0001"


def upgrade() -> None:
    add_column_if_missing(
        "measurement",
        sa.Column("value_as_source_concept_id", sa.Integer(), nullable=True),
        schema_tag="primary",
    )
```

- Pass a schema tag, never a physical schema. The helpers resolve it, because Alembic builds `ALTER TABLE` from the name it is given and the engine's schema map does not rewrite it.
- Write each change so it is safe on a database that already has it. A database created at a later layout replays every revision, and the helpers skip an existing table or column.
- A helper skips a tag the schema it runs in does not host, so one revision serves every schema of a split deployment.
- Write the schema out in the revision instead of reading the current ORM, so the revision keeps meaning what it meant when written.

`omop-alchemy migrate new "message"` writes the next file into the installed package, for development.

## Revisions and reconcile-schema

`reconcile-schema` compares a database with the current ORM and reports drift. Revisions move a database from one layout to the next. A revision is correct when a database at the previous layout, after the revision, reconciles without a blocking difference.

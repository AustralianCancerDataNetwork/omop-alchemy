# Schema Revisions

Each CDM database records the schema revision it is at, and `omop-alchemy migrate` moves it to the revision the installed package expects. Revisions are Alembic scripts run through the shared framework in `oa_configurator.migrations`.

## What is versioned

A revision changes tables and columns. Indexes are not versioned: `indexes enable` and `indexes disable` manage them, and `reconcile-schema` reports a missing or changed one.

The revision is stored per engine of a database entry, in a table named `omop_alchemy_alembic_version_<entry>` in the `omop_alchemy_maintenance` schema. A split deployment has a second engine for the vocabulary, on another database or on the same one under another user. It records its revision in `omop_alchemy_alembic_version_<entry>__vocab`, and `migrate` applies each engine's revisions with that engine's login, to the tables it serves. The entry name is shortened with a hash when the table name would exceed 63 characters. Several CDM entries can share one database, for example one connection with a schema each. Each has its own version table, so each entry is checked and upgraded on its own.

A colocated entry has one database and one revision. A split entry has two, primary and vocabulary, and each is versioned on its own. When both connections address the same database as different users, it is one database. A revision only changes tables whose role the database it runs on hosts.

Renaming an entry leaves its version table behind, and the entry then reports tables but no recorded revision. `omop-alchemy migrate status` lists any version table that no configured entry accounts for. Record the revision under the new name with `omop-alchemy migrate stamp`, or rename the table by hand.

## The check on every connection

`create_cdm_engines()` compares each database with the installed revision, so every package that builds its engines there is checked, including omop-graph and groundworkers. The databases must be at the revision the installed omop-alchemy expects exactly. A newer package that adds columns to the ORM needs those columns in the database.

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

`omop_alchemy.migrate.create_cdm_database(resolved)` creates every ORM-managed table and records the current revision on each database, so a database it creates opens without an upgrade. A database created by `omop-alchemy create-missing-tables` is recorded when its writer connection opens. A database made any other way, such as `oa_configurator.create_db()` directly, records nothing, so the first connection through `create_cdm_engines()` refuses it until `omop-alchemy migrate upgrade` runs once.

`migrate upgrade` applies each revision to each database in its own transaction, so a failure leaves the earlier revisions applied and recorded. `--to` stops at a revision, and `migrate stamp` records a revision for a database changed by hand.

## Writing a revision

A revision is `versions/NNNN_slug.py` with sequential four digit ids. It defines `upgrade()` only: a revision cannot be reversed, so restore a backup instead. Use the helpers in `omop_alchemy.migrate.steps`.

```python
"""Add the value_as_source_concept_id column to measurement."""

import sqlalchemy as sa

from omop_alchemy.migrate.steps import add_column_if_missing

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
- A step skips a tag the database does not host, so one revision serves both databases of a split deployment.
- Write the schema out in the revision instead of reading the current ORM, so the revision keeps meaning what it meant when written.

`omop-alchemy migrate new "message"` writes the next file into the installed package, for development.

## Revisions and reconcile-schema

`reconcile-schema` compares a database with the current ORM and reports drift. Revisions move a database from one layout to the next. A revision is correct when a database at the previous layout, after the revision, reconciles without a blocking difference.

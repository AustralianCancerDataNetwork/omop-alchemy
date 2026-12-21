# Command Reference

Connection and schema configuration comes from `~/.config/omop/config.toml` — no per-command connection flags are needed. See the [CLI Overview](index.md) for how the `@omop_command` decorator resolves the connection, and [Configuration](../getting-started/configuration.md) for setup.

---

## Schema inspection

### `info`

Inspect maintenance CLI readiness, backend compatibility, and current installation state.

| Flag | Type / Choices | Default | Description |
|---|---|---|---|
| `--vocab` / `--no-vocab` | bool | `False` | Include OMOP vocabulary tables in the managed-table count. |

---

### `doctor`

Run a read-only maintenance health check across connection readiness, schema drift, and FK state.

| Flag | Type / Choices | Default | Description |
|---|---|---|---|
| `--vocab` / `--no-vocab` | bool | `False` | Include OMOP vocabulary tables in the selection. |
| `--deep` | bool | `False` | Include heavier checks: FK validation scans every constraint for referential integrity violations. |

---

### `reconcile-schema`

Compare ORM-managed SQLAlchemy metadata against the current target database schema.

An optional index that is not enabled, and installed full-text search columns and indexes, are reported as `optional`, which is informational and not drift. A live index with the ORM name and a different definition is reported as `mismatch`, and [`indexes enable --replace`](#indexes-enable) rebuilds it.

| Flag | Type / Choices | Default | Description |
|---|---|---|---|
| `--vocab` / `--no-vocab` | bool | `False` | Include OMOP vocabulary tables in the reconciliation. |

---

### `create-missing-tables`

Create missing ORM-managed OMOP tables from metadata.

| Flag | Type / Choices | Default | Description |
|---|---|---|---|
| `--vocab` / `--no-vocab` | bool | `True` | Include OMOP vocabulary tables in the selection. Enabled by default. |
| `--dry-run` | bool | `False` | Preview planned actions without applying any changes to the database. |

---

### `data-summary`

Summarise ORM-managed OMOP tables present in the target database.

| Flag | Type / Choices | Default | Description |
|---|---|---|---|
| `--vocab` / `--no-vocab` | bool | `False` | Include OMOP vocabulary tables in the summary. |
| `--include-missing` | bool | `False` | Also list ORM-managed tables that are absent from the target database. |

---

## Vocabulary

### `load-vocab-source`

Load Athena vocabulary CSVs from the configured source path into the target database. By default all vocabulary tables are loaded; use `--table` to restrict the load to one or more specific tables.

!!! warning "Clustering"
    `--bulk-mode` (default) drops the default-tier secondary indexes before loading and recreates them afterward. Optional indexes you have enabled are left in place. Physical table clustering is **not** run as part of the load. Use [`indexes cluster`](#indexes-cluster) as a separate step once the load completes and you have confirmed sufficient free disk space.

!!! tip "Single-table loads"
    When targeting a specific table with `--table`, consider passing `--no-bulk-mode` to avoid dropping and rebuilding indexes across all vocabulary tables for a single-file update.

| Flag | Type / Choices | Default | Description |
|---|---|---|---|
| `--athena-source` | str (optional) | (saved default) | Path to the unzipped Athena vocabulary CSV directory. Falls back to the saved athena-source default. |
| `--table` | str (repeatable, optional) | (none — all tables) | Restrict the load to one or more vocabulary tables by name (e.g. `--table concept --table vocabulary`). Skips the all-required-files preflight; errors if the named CSV is absent from the source directory. |
| `--merge-strategy` | `replace` / `upsert` / `insert` | `replace` | `replace` overwrites rows whose primary keys occur in the source but preserves source-absent rows. `upsert` preserves existing rows on primary-key conflicts. `insert` adds the rows without checking keys: the fast path for a fresh empty target, and an existing key fails. Truncate first when the database must exactly mirror the export. |
| `--quote-mode` | `by_delimiter` / `csv` / `literal` | `by_delimiter` | Interpret double-quotes according to the delimiter by default: literal data in tab-delimited Athena files, RFC-4180 quoting in comma-delimited files. Use `csv` or `literal` only to force a mode. |
| `--bulk-mode` / `--no-bulk-mode` | bool | `True` | Disable FK triggers and drop indexes globally before loading, then rebuild after. Much faster for a full vocabulary reload. Ignored on backends that do not support it. |
| `--merge-batch-size` | int (optional) | `None` | [Phase 2] Rows per transaction when merging staging → target table. Default: `None` (single INSERT per table, fastest for high-RAM systems). Set to a positive integer to enable paginated commits for memory-constrained systems; note that pagination adds a COUNT query and an index build on the staging table before the merge begins. If the load fails, rows from earlier batches stay committed on PostgreSQL and DuckDB. |
| `--dry-run` | bool | `False` | Preview planned actions without applying any changes to the database. |

---

## Tables

### `analyze-tables`

Analyse selected ORM-managed tables to update planner statistics.

| Flag | Type / Choices | Default | Description |
|---|---|---|---|
| `--scope` | `clinical` / `vocabulary` / `derived` / ... (optional) | all tables | CDM category scope to analyze. Defaults to all ORM-managed tables when omitted. |
| `--table` | str (repeatable, optional) | (none) | Specific ORM-managed table name to analyze. Repeat to target multiple tables. |
| `--vacuum` | bool | `False` | Use VACUUM ANALYZE instead of plain ANALYZE to also reclaim dead tuples. Not available on all backends. |
| `--dry-run` | bool | `False` | Preview planned actions without applying any changes to the database. |

---

### `reset-sequences`

Reset each owned sequence to MAX(pk) + 1 to prevent insert conflicts after bulk loads.

| Flag | Type / Choices | Default | Description |
|---|---|---|---|
| `--vocab` / `--no-vocab` | bool | `False` | Include OMOP vocabulary tables in the selection. |
| `--dry-run` | bool | `False` | Preview planned actions without applying any changes to the database. |

---

### `truncate-tables`

Truncate selected ORM-managed OMOP tables. Aborts if external FK references would block unless `--cascade` is set.

| Flag | Type / Choices | Default | Description |
|---|---|---|---|
| `--scope` | str (optional) | (none) | CDM category scope to truncate (e.g. `clinical`, `vocabulary`). Must specify scope or `--table`. |
| `--table` | str (repeatable, optional) | (none) | Specific ORM-managed table name to truncate. Repeat to target multiple tables. |
| `--restart-identities` | bool | `False` | Reset owned sequences to 1 after truncation (`TRUNCATE ... RESTART IDENTITY`). |
| `--cascade` | bool | `False` | Automatically truncate dependent tables via PostgreSQL CASCADE. Use with care. |
| `--yes` | bool | `False` | Confirm the destructive operation. Required when not using `--dry-run`. |
| `--dry-run` | bool | `False` | Preview planned actions without applying any changes to the database. |

---

## Indexes

### Index tiers

Every ORM-defined index has a tier. Default indexes are created with the tables and by `indexes enable`. Optional indexes are costly or need a feature the database may lack, so `create-missing-tables` skips them and they are built only when selected. An optional index can declare the dialects and PostgreSQL extension it needs. `--tier` and `--name` select indexes in the commands below. `--name` takes an ORM index name from `indexes list` and selects it in any tier. The results table of `enable` and `disable` adds a Tier column when it includes an optional index.

---

### `indexes list`

List ORM-defined indexes with their tier, state, columns, size, scan count, requirements and purpose. Size and scan count are reported on PostgreSQL only.

The state is `matched` for a live index with the ORM definition, `mismatch` for one with a different definition, `renamed` for an equivalent index under another name, `missing` for an absent default index and `optional` for an absent optional index.

| Flag | Type / Choices | Default | Description |
|---|---|---|---|
| `--vocab` / `--no-vocab` | bool | `False` | Include OMOP vocabulary tables in the listing. |
| `--tier` | `default` / `optional` (repeatable) | all tiers | Tier to list. |
| `--name` | str (repeatable) | (none) | ORM index name to list, in any tier. |

---

### `indexes disable`

Drop ORM-defined secondary indexes from the target database. Useful before bulk data loads. Drops the default tier unless `--tier` or `--name` is given, so optional indexes are kept.

| Flag | Type / Choices | Default | Description |
|---|---|---|---|
| `--vocab` / `--no-vocab` | bool | `False` | Include OMOP vocabulary tables in the selection. |
| `--tier` | `default` / `optional` (repeatable) | `default` | Tier to drop. Ignored when `--name` is given. |
| `--name` | str (repeatable) | (none) | ORM index name to drop, in any tier. |
| `--dry-run` | bool | `False` | Preview planned actions without applying any changes to the database. |

---

### `indexes enable`

Create ORM-defined secondary indexes. Also CLUSTERs tables on PostgreSQL where metadata specifies it. Creates the default tier unless `--tier` or `--name` is given.

An optional index is created only when selected. It is reported as `blocked` and not created when the database lacks a dialect or extension it needs. The command never installs an extension.

Clustering runs only when the whole default tier is selected, so enabling an optional index does not rewrite any table.

`--replace` rebuilds an index that exists under its ORM name with a different definition. The columns, uniqueness, access method and `WHERE` predicate are compared. A matching index is left alone, and `--dry-run` lists the indexes that would be rebuilt. An index the ORM no longer defines, for example after a rename, is not matched by name. `reconcile-schema` keeps reporting it as unexpected, and it has to be dropped by hand.

!!! note
    Physical clustering (`CLUSTER`) requires approximately 2× the table size in free disk space and is therefore a separate step on large databases. When called without `--vocab`, any cluster metadata on vocabulary tables is skipped. For vocabulary tables (especially `concept_ancestor`), use [`indexes cluster --vocab`](#indexes-cluster) after the load.

| Flag | Type / Choices | Default | Description |
|---|---|---|---|
| `--vocab` / `--no-vocab` | bool | `False` | Include OMOP vocabulary tables in the selection. |
| `--cluster` / `--no-cluster` | bool | `True` | Also CLUSTER tables using their ORM-designated cluster index. Use `--no-cluster` to skip the full heap rewrite on large vocabulary tables. |
| `--tier` | `default` / `optional` (repeatable) | `default` | Tier to create. Ignored when `--name` is given. |
| `--name` | str (repeatable) | (none) | ORM index name to create, in any tier. |
| `--replace` | bool | `False` | Drop and recreate an index whose live definition differs from the ORM definition. |
| `--dry-run` | bool | `False` | Preview planned actions without applying any changes to the database. |

---

### `indexes cluster`

Physically rewrite tables on disk sorted by their ORM-designated cluster index, then run `ANALYZE` to refresh planner statistics.

This is intentionally separate from `indexes enable` because `CLUSTER` writes a full second copy of each heap before swapping it in. On large vocabulary tables (`concept_ancestor` alone can be 3–4 GB) you need that much free disk space on top of the existing database. Confirm available disk headroom before running — on Docker Desktop check **Settings → Resources → Virtual Disk Limit**.

Recommended workflow after a full vocabulary load:

```bash
# Indexes are already built by load-vocab-source --bulk-mode.
# Cluster and analyze vocabulary tables once disk space is confirmed:
omop-alchemy indexes cluster --vocab
```

| Flag | Type / Choices | Default | Description |
|---|---|---|---|
| `--vocab` / `--no-vocab` | bool | `False` | Include OMOP vocabulary tables in the selection. |
| `--dry-run` | bool | `False` | Preview planned actions without applying any changes to the database. |

---

## Foreign keys

### `foreign-keys disable`

Disable PostgreSQL RI trigger enforcement for all participating OMOP tables.

| Flag | Type / Choices | Default | Description |
|---|---|---|---|
| `--vocab` / `--no-vocab` | bool | `False` | Include OMOP vocabulary tables in the selection. |
| `--strict` | bool | `False` | Validate all FK relationships and report violations before disabling trigger enforcement. |
| `--dry-run` | bool | `False` | Preview planned actions without applying any changes to the database. |

---

### `foreign-keys enable`

Re-enable PostgreSQL RI trigger enforcement. Use `--strict` to abort if any violations exist first.

| Flag | Type / Choices | Default | Description |
|---|---|---|---|
| `--vocab` / `--no-vocab` | bool | `False` | Include OMOP vocabulary tables in the selection. |
| `--strict` | bool | `False` | Validate all FK relationships before enabling trigger enforcement. Aborts if any violations are found. |
| `--dry-run` | bool | `False` | Preview planned actions without applying any changes to the database. |

---

### `foreign-keys status`

Show the current enabled/disabled state of RI triggers for each participating OMOP table.

| Flag | Type / Choices | Default | Description |
|---|---|---|---|
| `--vocab` / `--no-vocab` | bool | `False` | Include OMOP vocabulary tables in the selection. |

---

### `foreign-keys validate`

Validate FK constraints on selected tables and report any rows that violate referential integrity.

| Flag | Type / Choices | Default | Description |
|---|---|---|---|
| `--vocab` / `--no-vocab` | bool | `False` | Include OMOP vocabulary tables in the selection. |

---

## Full-text search

### `fulltext install`

Add tsvector sidecar columns to vocabulary tables and optionally create GIN indexes for fast full-text search.

| Flag | Type / Choices | Default | Description |
|---|---|---|---|
| `--create-indexes` / `--no-create-indexes` | bool | `True` | Create GIN indexes alongside the tsvector columns for fast full-text search. |
| `--fastupdate` / `--no-fastupdate` | bool | `False` | Enable PostgreSQL GIN fastupdate on newly created indexes (trades write speed for query latency). |
| `--dry-run` | bool | `False` | Preview planned actions without applying any changes to the database. |

---

### `fulltext populate`

Fill tsvector sidecar columns with pre-computed search vectors using the specified PostgreSQL text search configuration.

| Flag | Type / Choices | Default | Description |
|---|---|---|---|
| `--regconfig` | str | `english` | PostgreSQL text search configuration to use when building tsvector values (e.g. `english`, `simple`). |
| `--dry-run` | bool | `False` | Preview planned actions without applying any changes to the database. |

---

### `fulltext drop`

Remove tsvector sidecar columns and their associated GIN indexes from vocabulary tables.

| Flag | Type / Choices | Default | Description |
|---|---|---|---|
| `--drop-indexes` / `--no-drop-indexes` | bool | `True` | Drop managed GIN indexes before dropping the tsvector columns. |
| `--dry-run` | bool | `False` | Preview planned actions without applying any changes to the database. |

---

## Backup and restore

### `backup-database`

Create a database backup that can be restored with `restore-database`.

| Flag | Type / Choices | Default | Description |
|---|---|---|---|
| `--output-path` | str (optional) | timestamped path in cwd | Output path for the backup artifact (a directory on DuckDB). Defaults to a timestamped path in the current directory. |
| `--format` | `custom` / `plain` | `custom` | pg_dump output format on PostgreSQL. `custom` produces a binary `.dump` file. `plain` produces a plain SQL `.sql` file. Ignored on DuckDB, which always backs up to a Parquet directory. |
| `--dry-run` | bool | `False` | Preview planned actions without applying any changes to the database. |

---

### `restore-database`

Restore a database backup that was created with `backup-database`.

| Argument / Flag | Type / Choices | Default | Description |
|---|---|---|---|
| `PATH` (argument) | str | (required) | Path to the backup artifact to restore (`.dump`/`.sql` file, or a Parquet directory on DuckDB). |
| `--format` | `custom` / `plain` | (required) | Format of the artifact to restore on PostgreSQL; must match the format used when the backup was created. Ignored on DuckDB. |
| `--dry-run` | bool | `False` | Preview planned actions without applying any changes to the database. |


!!! note
    On DuckDB, each target table must already exist (e.g. via `create-missing-tables`); restore loads row data only and resets owned sequences afterward.

---

## Configuration

Connection and schema settings are managed via `omop-config` (oa_configurator). Use `omop-config init` to create `~/.config/omop/config.toml` and `omop-config configure omop_alchemy` to set package-specific options such as `athena_source_path`. See [Configuration](../getting-started/configuration.md).

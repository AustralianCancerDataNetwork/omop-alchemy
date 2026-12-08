# Substring Search Index

Prefix and substring searches on concept names, such as `concept_name ILIKE '%type 2 diabetes%'`, read every concept unless the database has a trigram index. OMOP Alchemy declares that index as an **optional** index on `concept.concept_name` and `concept_synonym.concept_synonym_name`.

!!! warning "Requirements"
    The index needs PostgreSQL and the `pg_trgm` extension. It is not created with the tables, and the queries do not change. For word-based search with stemming, see [PostgreSQL Full-Text Search](fulltext.md).

---

## Enable It

```bash
omop-alchemy indexes list --vocab --tier optional
omop-alchemy indexes enable --vocab --tier optional
```

`indexes enable` creates the index when the database has `pg_trgm` installed and reports it as `blocked` when it does not. It never installs an extension. Create the extension once as a user with the right to do so:

```sql
CREATE EXTENSION IF NOT EXISTS pg_trgm;
```

`indexes enable --vocab --tier optional` also creates the optional relationship indexes. To create only the substring indexes, name them:

```bash
omop-alchemy indexes enable --vocab \
  --name ix_concept_concept_name_substring \
  --name ix_concept_synonym_concept_synonym_name_substring
```

`indexes disable --name ...` drops them. `reconcile-schema` reports a missing substring index as `optional`, which is not drift.

---

## What It Costs

Measured on an Athena release with 10.2 million concepts and 5.5 million synonyms, on PostgreSQL. Each time is the fastest of three runs.

| Index | Build time | Size |
| --- | --- | --- |
| `concept.concept_name` | 85 s | 747 MB |
| `concept_synonym.concept_synonym_name` | 46 s | 390 MB |

| Search | Concept names before | after | Synonyms before | after |
| --- | --- | --- | --- | --- |
| `ILIKE 'type 2 diabetes%'`, limit 50 | 529 ms | 36 ms | 1,081 ms | 19 ms |
| `ILIKE '%type 2 diabetes%'`, limit 50 | 601 ms | 23 ms | 758 ms | 12 ms |
| `ILIKE '%nephropathy diabetic%'`, no match | 2,050 ms | 25 ms | 815 ms | 14 ms |
| `ILIKE '%diab%'`, all matches | 1,874 ms (8,884 rows) | 10 ms | 755 ms (7,921 rows) | 8 ms |

---

## Limits

- Patterns shorter than three characters cannot use the index.
- SQLite and DuckDB do not need it and `indexes enable` reports it as `blocked` there. The same searches run without an index on every backend.
- The index stays in place during `load-vocab-source --bulk-mode` and slows the load. See [Vocabulary Load Performance](vocabulary_load_performance.md).

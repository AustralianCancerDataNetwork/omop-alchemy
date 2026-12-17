# Query Filtering

`omop_alchemy.cdm.query` provides `ConceptFilter`, a shared, reusable way to filter CDM `concept`-table queries by domain, vocabulary, concept ID, and standard/active status.

It exists so that downstream packages do not each need to reimplement the same filtering logic against their own copy of `Concept`'s column names. Since this package owns the `Concept` model directly, the filter can reference real columns rather than duck-typing against an opaquely imported table.

```python
from sqlalchemy import select
from omop_alchemy.cdm.model.vocabulary import Concept
from omop_alchemy.cdm.query import ConceptFilter

concept_filter = ConceptFilter(
    domains=("Condition", "Drug"),
    require_standard=True,
)
query = concept_filter.apply(select(Concept))
```

All fields are optional and combinable. `excluded_concept_ids`, `excluded_domains` and `excluded_vocabularies` drop matching concepts. A value cannot be both included and excluded, and creating such a filter raises `ValueError`. Every list is sent as one bind parameter, so its length does not hit the driver limit.

`intersect()` combines two filters into one that admits only what both admit, which is how a caller adds its own constraints to a base filter.

```python
scope = ConceptFilter(excluded_concept_ids=missing_ids)
combined = scope.intersect(ConceptFilter(vocabularies=("SNOMED",), require_standard=True))
```

::: omop_alchemy.cdm.query.ConceptFilter
    options:
      heading_level: 3

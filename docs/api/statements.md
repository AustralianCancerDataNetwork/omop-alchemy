# Statement Helpers

`omop_alchemy.statements` provides helpers that adjust how a statement is built or executed.

## Streaming

`stream()` fetches a result in batches through a server-side cursor, so a consumer that stops early does not read every row into memory. It only has an effect on PostgreSQL drivers with server-side cursors. Other dialects ignore it. Use it for results that can be large, not for small lookups, where the cursor costs more than it saves.

```python
from sqlalchemy import select
from omop_alchemy.cdm.model.vocabulary import Concept
from omop_alchemy.statements import stream

for concept in session.execute(stream(select(Concept))).scalars():
    ...
```

::: omop_alchemy.statements.stream
    options:
      heading_level: 3

## Filtering by a long list

`in_values()` replaces `column.in_(values)` for lists that can be long. A plain `IN` list uses one bind parameter per value and hits the driver limit, 32,766 on SQLite and 65,535 on PostgreSQL. `in_values()` sends the whole list as one parameter, so the limit does not apply. The dialect is read when the statement is compiled, so no dialect argument is needed.

```python
from omop_alchemy.statements import in_values

query = select(Concept).where(in_values(Concept.concept_id, concept_ids))
```

`ConceptFilter`, the concept toolkit and the series builders use it for their value lists, and `filter_by_keys()` uses it when the keys come from another database. Subqueries stay as subqueries, since the database does the join in one statement.

::: omop_alchemy.statements.in_values
    options:
      heading_level: 3

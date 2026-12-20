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

## Paging an ordered result

`page()` returns one window of a statement with the exact total of the whole result, for callers that answer paged requests. The order is a required argument and replaces any ordering of the statement, so no page is unordered; its last key must be unique, otherwise rows with equal keys can move between pages. `limit` must be at least 1 and `offset` at least 0. The total runs as a second count statement. `stream()` reads a whole result in batches, `page()` reads one window of it.

```python
from omop_alchemy.statements import page

result = page(
    session, select(Concept.concept_id), order_by=[Concept.concept_id], limit=50, offset=100
)
result.rows, result.total
```

::: omop_alchemy.statements.page
    options:
      heading_level: 3

::: omop_alchemy.statements.Page
    options:
      heading_level: 3

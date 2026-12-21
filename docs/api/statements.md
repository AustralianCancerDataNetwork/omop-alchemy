# Statement Helpers

`omop_alchemy.statements` provides helpers that adjust how a statement is executed.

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

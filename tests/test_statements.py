"""stream configures batched fetching without altering the statement."""

from __future__ import annotations

import sqlalchemy as sa

from omop_alchemy.statements import stream


def _numbers(count: int) -> sa.Select[tuple[int]]:
    rows = sa.union_all(*(sa.select(sa.literal(i).label("n")) for i in range(count))).subquery()
    return sa.select(rows.c.n).order_by(rows.c.n)


def test_stream_sets_server_side_cursor_options():
    streamed = stream(_numbers(1), batch_size=7)
    assert streamed.get_execution_options() == {"stream_results": True, "yield_per": 7}


def test_stream_defaults_to_ten_thousand_rows():
    assert stream(_numbers(1)).get_execution_options()["yield_per"] == 10_000


def test_stream_leaves_the_original_statement_unchanged():
    stmt = _numbers(1)
    stream(stmt)
    assert stmt.get_execution_options() == {}


def test_streamed_statement_returns_the_same_rows_in_batches(fresh_engine: sa.Engine):
    stmt = _numbers(5)
    with fresh_engine.connect() as connection:
        expected = connection.execute(stmt).all()
        batches = [
            list(batch) for batch in connection.execute(stream(stmt, batch_size=2)).partitions()
        ]
    assert [len(batch) for batch in batches] == [2, 2, 1]
    assert [row for batch in batches for row in batch] == expected

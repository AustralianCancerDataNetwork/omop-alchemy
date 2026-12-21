"""stream configures batched fetching and page returns ordered windows with a total."""

from __future__ import annotations

import pytest
import sqlalchemy as sa

from omop_alchemy.statements import page, stream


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


def test_page_returns_the_window_and_the_whole_total(fresh_engine: sa.Engine):
    stmt = _numbers(5)
    key = stmt.selected_columns.n
    with fresh_engine.connect() as connection:
        result = page(connection, stmt, order_by=[key.desc()], limit=2, offset=1)
    assert [row.n for row in result.rows] == [3, 2]
    assert result.total == 5


def test_page_past_the_end_is_empty_with_the_total(fresh_engine: sa.Engine):
    stmt = _numbers(3)
    with fresh_engine.connect() as connection:
        result = page(connection, stmt, order_by=[stmt.selected_columns.n], limit=2, offset=3)
    assert result.rows == []
    assert result.total == 3


def test_page_leaves_the_original_statement_unchanged(fresh_engine: sa.Engine):
    stmt = _numbers(3)
    with fresh_engine.connect() as connection:
        page(connection, stmt, order_by=[stmt.selected_columns.n.desc()], limit=1, offset=0)
    assert str(stmt) == str(_numbers(3))


@pytest.mark.parametrize(
    ("order_by", "limit", "offset"),
    [((), 1, 0), (None, 0, 0), (None, 1, -1)],
)
def test_page_rejects_unordered_or_invalid_windows(
    fresh_engine: sa.Engine, order_by, limit, offset
):
    stmt = _numbers(1)
    keys = [stmt.selected_columns.n] if order_by is None else list(order_by)
    with fresh_engine.connect() as connection, pytest.raises(ValueError):
        page(connection, stmt, order_by=keys, limit=limit, offset=offset)

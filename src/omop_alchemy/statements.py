"""Helpers that adjust how a statement is built or executed."""

from __future__ import annotations

from sqlalchemy.sql.base import Executable


def stream[StatementT: Executable](stmt: StatementT, batch_size: int = 10_000) -> StatementT:
    """Return stmt configured to fetch its rows in batches.

    On dialects with server-side cursors (psycopg, psycopg2) the driver sends
    ``batch_size`` rows at a time instead of the whole result at execution, so
    a consumer that stops early does not pay for the remaining rows. Other
    dialects ignore the options and behave as before.

    Each streamed result opens a named cursor, which costs more than a plain
    fetch for small results. Use it for results that can be large or
    consumers that can stop early, not for small lookups.

    Parameters
    ----------
    stmt : sqlalchemy.sql.base.Executable
        Statement to stream. It is not modified.
    batch_size : int, default 10000
        Rows fetched per round trip. Overrides any ``yield_per`` set on the
        engine or session for this statement.

    Returns
    -------
    sqlalchemy.sql.base.Executable
        A copy of stmt with ``stream_results`` and ``yield_per`` set.
    """
    return stmt.execution_options(stream_results=True, yield_per=batch_size)

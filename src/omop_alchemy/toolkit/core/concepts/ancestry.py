"""Read stored ancestry from the ``concept_ancestor`` table.

``concept_ancestor`` holds a row from every standard or classification concept to
itself at level 0, and none for other concepts. ``include_self`` decides whether that
row is read. Level 0 also occurs between different concepts, such as a branded drug
under its clinical drug, and is always read.
"""

from __future__ import annotations

from collections.abc import Iterable
from enum import StrEnum

import sqlalchemy as sa
import sqlalchemy.orm as so

from omop_alchemy.cdm.model.vocabulary import Concept, Concept_Ancestor
from omop_alchemy.cdm.query import ConceptFilter
from omop_alchemy.statements import Page, in_values, page


class AncestryDirection(StrEnum):
    """Which side of ``concept_ancestor`` the given concepts are on."""

    ANCESTORS = "ancestors"
    """Read the ancestors of the given concepts."""
    DESCENDANTS = "descendants"
    """Read the descendants of the given concepts."""


class AncestryColumn(StrEnum):
    """Labels of the columns :func:`ancestry_select` selects."""

    origin = "origin"
    other = "other"
    min_levels_of_separation = "min_levels_of_separation"
    max_levels_of_separation = "max_levels_of_separation"


def ancestry_select(
    concept_ids: Iterable[int],
    direction: AncestryDirection,
    *,
    others: Iterable[int] | None = None,
    max_levels: int | None = None,
    include_self: bool = False,
) -> sa.Select[tuple[int, int, int, int]]:
    """Select the stored ancestry rows of each concept.

    Parameters
    ----------
    concept_ids : collections.abc.Iterable[int]
        The concepts to read the rows of, as ``origin``.
    direction : AncestryDirection
        ``ANCESTORS`` reads their ancestors and ``DESCENDANTS`` their descendants, as ``other``.
    others : collections.abc.Iterable[int], optional
        Only rows whose ``other`` is one of these, for checking given pairs.
    max_levels : int, optional
        Only rows whose fewest levels of separation are at most this many, at least 0.
    include_self : bool, default False
        Read the row from a concept to itself.

    Returns
    -------
    sqlalchemy.Select
        Selects the columns of :class:`AncestryColumn`.

    Raises
    ------
    ValueError
        If ``max_levels`` is below 0.
    """
    if max_levels is not None and max_levels < 0:
        raise ValueError(f"max_levels must be at least 0, got {max_levels}")
    origin, other = (
        (Concept_Ancestor.descendant_concept_id, Concept_Ancestor.ancestor_concept_id)
        if direction is AncestryDirection.ANCESTORS
        else (Concept_Ancestor.ancestor_concept_id, Concept_Ancestor.descendant_concept_id)
    )
    stmt = sa.select(
        origin.label(AncestryColumn.origin),
        other.label(AncestryColumn.other),
        Concept_Ancestor.min_levels_of_separation.label(AncestryColumn.min_levels_of_separation),
        Concept_Ancestor.max_levels_of_separation.label(AncestryColumn.max_levels_of_separation),
    ).where(in_values(origin, concept_ids))
    if others is not None:
        stmt = stmt.where(in_values(other, others))
    if max_levels is not None:
        stmt = stmt.where(Concept_Ancestor.min_levels_of_separation <= max_levels)
    if not include_self:
        stmt = stmt.where(origin != other)
    return stmt


def ancestry_page(
    session: so.Session | sa.Connection,
    concept_id: int,
    direction: AncestryDirection,
    *,
    limit: int,
    offset: int,
    max_levels: int | None = None,
    concept_filter: ConceptFilter | None = None,
    include_self: bool = False,
) -> Page[sa.Row[tuple[int, int, int, int]]]:
    """Return one page of the stored ancestors or descendants of a concept, with the total.

    The scope is applied in SQL before paging, so the total and the pages count only
    concepts in scope. Rows are ordered by fewest levels of separation, then by the
    other concept.

    Parameters
    ----------
    session : sqlalchemy.orm.Session or sqlalchemy.Connection
        Runs the page and count statements.
    concept_id : int
        The concept to read the rows of.
    direction : AncestryDirection
        ``ANCESTORS`` or ``DESCENDANTS``.
    limit : int
        Maximum number of rows in the page, at least 1.
    offset : int
        Rows skipped before the page, at least 0.
    max_levels : int, optional
        Only rows whose fewest levels of separation are at most this many, at least 0.
    concept_filter : ConceptFilter, optional
        Only rows whose other concept passes this filter.
    include_self : bool, default False
        Read the row from the concept to itself.

    Returns
    -------
    Page
        Rows with the columns of :class:`AncestryColumn`, and the total.
    """
    stmt = ancestry_select(
        (concept_id,), direction, max_levels=max_levels, include_self=include_self
    )
    other = stmt.selected_columns[AncestryColumn.other]
    if concept_filter is not None and not concept_filter.is_empty():
        stmt = concept_filter.apply(stmt.join(Concept, Concept.concept_id == other))
    return page(
        session,
        stmt,
        order_by=[stmt.selected_columns[AncestryColumn.min_levels_of_separation], other],
        limit=limit,
        offset=offset,
    )

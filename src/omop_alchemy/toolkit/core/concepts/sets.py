"""Resolve concept sets from items, as in an ATLAS concept set expression.

The members of a concept set are::

    (expanded(included items) - expanded(excluded items)) | listed

``expanded`` holds the concept of each item, its stored descendants when the item
includes descendants, and the concepts with a valid ``Maps to`` to any of those when
the item includes mapped. ``listed`` holds the concept of each included item without
descendants, so an exclusion never removes a listed concept. ATLAS resolves
``(expanded(included items) | listed) - expanded(excluded items)`` instead, where an
exclusion also removes a listed concept.

Every member is read from ``concept``.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable
from dataclasses import dataclass
from typing import Any

import sqlalchemy as sa
import sqlalchemy.orm as so

from omop_alchemy.cdm.model.vocabulary import Concept
from omop_alchemy.cdm.query import ConceptFilter
from omop_alchemy.cross_database import filter_by_keys
from omop_alchemy.statements import Page, in_values, page

from .ancestry import AncestryColumn, AncestryDirection, ancestry_select
from .relationships import (
    StandardConceptMappingColumn,
    StandardConceptMappingSpec,
    standard_concept_mapping_select,
)


@dataclass(frozen=True, slots=True, order=True)
class ConceptSetItem:
    """One item of a concept set expression.

    Parameters
    ----------
    concept_id : int
        The concept of the item.
    include_descendants : bool, default False
        Expand the item with the stored descendants of the concept.
    is_excluded : bool, default False
        Subtract the item's expansion from the expansion of the included items.
    include_mapped : bool, default False
        Expand the item with the concepts that have a valid ``Maps to`` to its concept
        or, with ``include_descendants``, to any of its descendants.
    """

    concept_id: int
    include_descendants: bool = False
    is_excluded: bool = False
    include_mapped: bool = False


def _single_column(statement: sa.Select[Any] | sa.CompoundSelect[Any]) -> sa.Select[Any]:
    """Select the one column of ``statement`` from a subquery, so compounds never nest."""
    subquery = statement.subquery()
    return sa.select(subquery.c[0])


def _union(parts: list[sa.Select[Any]]) -> sa.Select[Any]:
    return parts[0] if len(parts) == 1 else _single_column(sa.union(*parts))


def _listed(concept_ids: Iterable[int]) -> sa.Select[Any]:
    return sa.select(Concept.concept_id).where(in_values(Concept.concept_id, concept_ids))


def _descendants(concept_ids: Iterable[int]) -> sa.Select[Any]:
    statement = ancestry_select(concept_ids, AncestryDirection.DESCENDANTS, include_self=True)
    return statement.with_only_columns(statement.selected_columns[AncestryColumn.other])


def _expanded(items: Collection[ConceptSetItem]) -> sa.Select[Any]:
    """Select the concepts, the descendants and the mapped concepts of ``items``."""
    concept_ids = [item.concept_id for item in items]
    with_descendants = [item.concept_id for item in items if item.include_descendants]
    parts = [_listed(concept_ids)]
    if with_descendants:
        parts.append(_descendants(with_descendants))
    mapped = [item for item in items if item.include_mapped]
    if mapped:
        targets = [_listed(item.concept_id for item in mapped)]
        mapped_with_descendants = [item.concept_id for item in mapped if item.include_descendants]
        if mapped_with_descendants:
            targets.append(_descendants(mapped_with_descendants))
        mapping = standard_concept_mapping_select(StandardConceptMappingSpec())
        columns = mapping.selected_columns
        parts.append(
            mapping.with_only_columns(
                columns[StandardConceptMappingColumn.source_concept_id]
            ).where(columns[StandardConceptMappingColumn.standard_concept_id].in_(_union(targets)))
        )
    return _union(parts)


def concept_set_select(
    items: Collection[ConceptSetItem],
    *,
    concept_filter: ConceptFilter | None = None,
) -> sa.Select[tuple[int]]:
    """Select each member of a concept set once.

    Parameters
    ----------
    items : collections.abc.Collection[ConceptSetItem]
        The items of the concept set expression.
    concept_filter : ConceptFilter, optional
        Only members that pass this filter, applied in SQL to every member.

    Returns
    -------
    sqlalchemy.Select
        Selects ``concept.concept_id``. Without included items it selects nothing.
    """
    included = [item for item in items if not item.is_excluded]
    if not included:
        return sa.select(Concept.concept_id).where(sa.false())
    excluded = [item for item in items if item.is_excluded]
    kept = _expanded(included)
    if excluded:
        kept = _single_column(sa.except_(kept, _expanded(excluded)))
    listed = [item.concept_id for item in included if not item.include_descendants]
    members = (_union([kept, _listed(listed)]) if listed else kept).subquery()
    statement = sa.select(Concept.concept_id).join(members, members.c[0] == Concept.concept_id)
    if concept_filter is not None and not concept_filter.is_empty():
        statement = concept_filter.apply(statement)
    return statement


def concept_set_page(
    session: so.Session | sa.Connection,
    items: Collection[ConceptSetItem],
    *,
    limit: int,
    offset: int,
    concept_filter: ConceptFilter | None = None,
) -> Page[sa.Row[tuple[int]]]:
    """Return one page of the members of a concept set, ordered by concept, with the total.

    Parameters
    ----------
    session : sqlalchemy.orm.Session or sqlalchemy.Connection
        Runs the page and count statements.
    items : collections.abc.Collection[ConceptSetItem]
        The items of the concept set expression.
    limit : int
        Maximum number of members in the page, at least 1.
    offset : int
        Members skipped before the page, at least 0.
    concept_filter : ConceptFilter, optional
        Only members that pass this filter.

    Returns
    -------
    Page
        Rows holding ``concept_id``, and the total.
    """
    statement = concept_set_select(items, concept_filter=concept_filter)
    return page(
        session,
        statement,
        order_by=[statement.selected_columns[0]],
        limit=limit,
        offset=offset,
    )


def concept_set_membership(
    column: sa.SQLColumnExpression[Any],
    items: Collection[ConceptSetItem],
    *,
    concept_filter: ConceptFilter | None = None,
    session: so.Session | None = None,
) -> sa.ColumnElement[bool]:
    """``column`` holds a member of a concept set.

    Parameters
    ----------
    column : sqlalchemy.SQLColumnExpression
        The concept ID column to test.
    items : collections.abc.Collection[ConceptSetItem]
        The items of the concept set expression.
    concept_filter : ConceptFilter, optional
        Only members that pass this filter.
    session : sqlalchemy.orm.Session, optional
        Without it the members are a subquery, which needs ``column`` on the
        vocabulary's database. With it they go through
        :func:`~omop_alchemy.cross_database.filter_by_keys`, which also works when the
        vocabulary is on its own database.

    Returns
    -------
    sqlalchemy.ColumnElement[bool]
        False without included items.
    """
    if all(item.is_excluded for item in items):
        return sa.false()
    members = concept_set_select(items, concept_filter=concept_filter)
    if session is None:
        return column.in_(members)
    return filter_by_keys(column, keys_select=members, session=session)

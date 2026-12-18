"""Stored ancestry reads from concept_ancestor."""

from __future__ import annotations

from datetime import date

import pytest

from omop_alchemy.cdm.model.vocabulary import Concept, Concept_Ancestor
from omop_alchemy.cdm.query import ConceptFilter
from omop_alchemy.toolkit.core.concepts import (
    AncestryDirection,
    OMOPConceptSource,
    ancestry_page,
    ancestry_select,
)


@pytest.fixture
def hierarchy(session):
    """A root with two clinical drugs and a branded drug at level 0 under one of them."""
    concepts = (
        (991_000, "Clinical Drug Form"),
        (991_001, "Clinical Drug"),
        (991_002, "Branded Drug"),
        (991_003, "Clinical Drug"),
    )
    session.add_all(
        Concept(
            concept_id=concept_id,
            concept_name=f"ancestry fixture {concept_id}",
            domain_id="Drug",
            vocabulary_id="RxNorm",
            concept_class_id=concept_class_id,
            standard_concept="S",
            concept_code=str(concept_id),
            valid_start_date=date(1970, 1, 1),
            valid_end_date=date(2099, 12, 31),
        )
        for concept_id, concept_class_id in concepts
    )
    session.flush()
    rows = [(concept_id, concept_id, 0, 0) for concept_id, _ in concepts]
    rows += [
        (991_000, 991_001, 1, 1),
        (991_000, 991_002, 1, 1),
        (991_000, 991_003, 1, 2),
        (991_001, 991_002, 0, 0),
    ]
    session.add_all(
        Concept_Ancestor(
            ancestor_concept_id=ancestor,
            descendant_concept_id=descendant,
            min_levels_of_separation=min_levels,
            max_levels_of_separation=max_levels,
        )
        for ancestor, descendant, min_levels, max_levels in rows
    )
    session.flush()
    return session


def _rows(session, stmt) -> set[tuple[int, int, int, int]]:
    return {tuple(row) for row in session.execute(stmt)}


def test_descendants_leave_out_the_self_row_by_default(hierarchy):
    stmt = ancestry_select((991_000,), AncestryDirection.DESCENDANTS)

    assert _rows(hierarchy, stmt) == {
        (991_000, 991_001, 1, 1),
        (991_000, 991_002, 1, 1),
        (991_000, 991_003, 1, 2),
    }


def test_include_self_reads_the_self_row(hierarchy):
    stmt = ancestry_select((991_000,), AncestryDirection.DESCENDANTS, include_self=True)

    assert (991_000, 991_000, 0, 0) in _rows(hierarchy, stmt)


def test_ancestors_keep_level_zero_between_different_concepts(hierarchy):
    stmt = ancestry_select((991_002,), AncestryDirection.ANCESTORS)

    assert _rows(hierarchy, stmt) == {(991_002, 991_000, 1, 1), (991_002, 991_001, 0, 0)}


@pytest.mark.parametrize(
    "include_self, expected",
    [(False, {991_001}), (True, {991_001, 991_002})],
    ids=["without self", "with self"],
)
def test_max_levels_zero_reads_only_level_zero(hierarchy, include_self, expected):
    stmt = ancestry_select(
        (991_002,), AncestryDirection.ANCESTORS, max_levels=0, include_self=include_self
    )

    assert {row[1] for row in _rows(hierarchy, stmt)} == expected


def test_others_check_given_pairs(hierarchy):
    stmt = ancestry_select((991_002, 991_003), AncestryDirection.ANCESTORS, others=(991_001,))

    assert _rows(hierarchy, stmt) == {(991_002, 991_001, 0, 0)}


def test_negative_max_levels_is_rejected():
    with pytest.raises(ValueError, match="max_levels must be at least 0"):
        ancestry_select((1,), AncestryDirection.ANCESTORS, max_levels=-1)


@pytest.mark.parametrize(
    "offset, expected",
    [(0, [991_001, 991_002]), (2, [991_003])],
    ids=["first page", "last page"],
)
def test_ancestry_page_orders_by_levels_then_concept(hierarchy, offset, expected):
    result = ancestry_page(
        hierarchy, 991_000, AncestryDirection.DESCENDANTS, limit=2, offset=offset
    )

    assert [row.other for row in result.rows] == expected
    assert result.total == 3


def test_ancestry_page_scope_applies_before_paging(hierarchy):
    result = ancestry_page(
        hierarchy,
        991_000,
        AncestryDirection.DESCENDANTS,
        limit=1,
        offset=1,
        concept_filter=ConceptFilter(concept_classes=("Clinical Drug",)),
    )

    assert [row.other for row in result.rows] == [991_003]
    assert result.total == 2


def test_lookup_parents_include_the_parent_itself(hierarchy):
    rows = OMOPConceptSource.fetch_concepts(hierarchy, parents=[991_001])

    assert {row.concept_id for row in rows} == {991_001, 991_002}

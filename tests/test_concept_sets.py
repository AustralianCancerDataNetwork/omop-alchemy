"""Concept sets resolved from items: (expanded(included) - expanded(excluded)) | listed."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import date

import pytest
import sqlalchemy as sa
import sqlalchemy.orm as so

from omop_alchemy.cdm.model.vocabulary import (
    Concept,
    Concept_Ancestor,
    Concept_Class,
    Concept_Relationship,
    Domain,
    Relationship,
    Vocabulary,
)
from omop_alchemy.cdm.query import ConceptFilter
from omop_alchemy.maintenance.cli_schema import _create_missing_tables
from omop_alchemy.maintenance.context import MaintenanceContext
from omop_alchemy.toolkit.core.concepts import (
    ConceptSetItem,
    concept_set_membership,
    concept_set_page,
    concept_set_select,
)

ROOT = 992_000
CHILD = 992_001
CLASSIFICATION = 992_002
EXCLUDED_ROOT = 992_003
GRANDCHILD = 992_004
SOURCE_OF_CHILD = 992_010
SOURCE_OF_GRANDCHILD = 992_011
NON_STANDARD_PARENT = 992_020


def _add_vocabulary(session: so.Session) -> None:
    """Root over a child, a classification and an excluded root with a grandchild.

    Two non-standard sources map to the child and the grandchild, and a non-standard
    concept has no ancestry at all.
    """
    concepts = (
        (ROOT, "S"),
        (CHILD, "S"),
        (CLASSIFICATION, "C"),
        (EXCLUDED_ROOT, "S"),
        (GRANDCHILD, "S"),
        (SOURCE_OF_CHILD, None),
        (SOURCE_OF_GRANDCHILD, None),
        (NON_STANDARD_PARENT, None),
    )
    session.add_all(
        Concept(
            concept_id=concept_id,
            concept_name=f"concept set fixture {concept_id}",
            domain_id="Condition",
            vocabulary_id="SNOMED",
            concept_class_id="Clinical Finding",
            standard_concept=standard_concept,
            concept_code=str(concept_id),
            valid_start_date=date(1970, 1, 1),
            valid_end_date=date(2099, 12, 31),
        )
        for concept_id, standard_concept in concepts
    )
    session.flush()
    rows = [(concept_id, concept_id, 0) for concept_id, flag in concepts if flag]
    rows += [
        (ROOT, CHILD, 1),
        (ROOT, CLASSIFICATION, 1),
        (ROOT, EXCLUDED_ROOT, 1),
        (ROOT, GRANDCHILD, 2),
        (EXCLUDED_ROOT, GRANDCHILD, 1),
    ]
    session.add_all(
        Concept_Ancestor(
            ancestor_concept_id=ancestor,
            descendant_concept_id=descendant,
            min_levels_of_separation=levels,
            max_levels_of_separation=levels,
        )
        for ancestor, descendant, levels in rows
    )
    session.add_all(
        Concept_Relationship(
            concept_id_1=source,
            concept_id_2=target,
            relationship_id="Maps to",
            valid_start_date=date(1970, 1, 1),
            valid_end_date=date(2099, 12, 31),
        )
        for source, target in ((SOURCE_OF_CHILD, CHILD), (SOURCE_OF_GRANDCHILD, GRANDCHILD))
    )
    session.flush()


@pytest.fixture
def vocabulary(session: so.Session) -> so.Session:
    _add_vocabulary(session)
    return session


def _members(session: so.Session, items, **kwargs) -> list[int]:
    return sorted(session.scalars(concept_set_select(items, **kwargs)))


@pytest.mark.parametrize(
    ("items", "expected"),
    [
        pytest.param(
            [ConceptSetItem(ROOT, include_descendants=True)],
            [ROOT, CHILD, CLASSIFICATION, EXCLUDED_ROOT, GRANDCHILD],
            id="descendants",
        ),
        pytest.param(
            [
                ConceptSetItem(ROOT, include_descendants=True),
                ConceptSetItem(EXCLUDED_ROOT, include_descendants=True, is_excluded=True),
            ],
            [ROOT, CHILD, CLASSIFICATION],
            id="exclusion-subtracts-descendants",
        ),
        pytest.param(
            [
                ConceptSetItem(ROOT, include_descendants=True),
                ConceptSetItem(EXCLUDED_ROOT, include_descendants=True, is_excluded=True),
                ConceptSetItem(GRANDCHILD),
            ],
            [ROOT, CHILD, CLASSIFICATION, GRANDCHILD],
            id="listed-concept-survives-exclusion",
        ),
        pytest.param(
            [
                ConceptSetItem(ROOT, include_descendants=True),
                ConceptSetItem(EXCLUDED_ROOT, is_excluded=True),
            ],
            [ROOT, CHILD, CLASSIFICATION, GRANDCHILD],
            id="excluded-item-without-descendants-removes-its-concept",
        ),
        pytest.param(
            [ConceptSetItem(NON_STANDARD_PARENT, include_descendants=True)],
            [NON_STANDARD_PARENT],
            id="non-standard-parent-kept-alone",
        ),
        pytest.param([ConceptSetItem(999_999_991)], [], id="listed-concept-needs-concept-row"),
        pytest.param(
            [ConceptSetItem(ROOT, include_descendants=True, include_mapped=True)],
            [
                ROOT,
                CHILD,
                CLASSIFICATION,
                EXCLUDED_ROOT,
                GRANDCHILD,
                SOURCE_OF_CHILD,
                SOURCE_OF_GRANDCHILD,
            ],
            id="mapped-to-descendants",
        ),
        pytest.param(
            [ConceptSetItem(CHILD, include_mapped=True)],
            [CHILD, SOURCE_OF_CHILD],
            id="mapped-to-listed-concept",
        ),
        pytest.param(
            [
                ConceptSetItem(ROOT, include_descendants=True, include_mapped=True),
                ConceptSetItem(
                    EXCLUDED_ROOT, include_descendants=True, is_excluded=True, include_mapped=True
                ),
            ],
            [ROOT, CHILD, CLASSIFICATION, SOURCE_OF_CHILD],
            id="exclusion-subtracts-mapped",
        ),
        pytest.param(
            [ConceptSetItem(EXCLUDED_ROOT, include_descendants=True, is_excluded=True)],
            [],
            id="no-included-items",
        ),
    ],
)
def test_members_follow_the_rule(vocabulary, items, expected):
    assert _members(vocabulary, items) == expected


def test_concept_filter_applies_to_listed_members(vocabulary):
    items = [ConceptSetItem(ROOT, include_descendants=True), ConceptSetItem(SOURCE_OF_CHILD)]
    scope = ConceptFilter(require_standard=True, include_classification=False)

    assert _members(vocabulary, items, concept_filter=scope) == [
        ROOT,
        CHILD,
        EXCLUDED_ROOT,
        GRANDCHILD,
    ]


def test_overlapping_items_select_each_member_once(vocabulary):
    items = [
        ConceptSetItem(ROOT, include_descendants=True),
        ConceptSetItem(EXCLUDED_ROOT, include_descendants=True),
        ConceptSetItem(GRANDCHILD),
    ]
    members = list(vocabulary.scalars(concept_set_select(items)))

    assert len(members) == len(set(members)) == 5


def test_page_orders_by_concept_and_counts_every_member(vocabulary):
    result = concept_set_page(
        vocabulary, [ConceptSetItem(ROOT, include_descendants=True)], limit=2, offset=1
    )

    assert [row.concept_id for row in result.rows] == [CHILD, CLASSIFICATION]
    assert result.total == 5


def test_membership_matches_select(vocabulary):
    items = [
        ConceptSetItem(ROOT, include_descendants=True, include_mapped=True),
        ConceptSetItem(EXCLUDED_ROOT, include_descendants=True, is_excluded=True),
        ConceptSetItem(GRANDCHILD),
    ]
    via_membership = vocabulary.scalars(
        sa.select(Concept.concept_id).where(concept_set_membership(Concept.concept_id, items))
    )

    assert sorted(via_membership) == _members(vocabulary, items)


def test_membership_without_included_items_is_false():
    items = [ConceptSetItem(ROOT, is_excluded=True)]

    assert concept_set_membership(Concept.concept_id, items).compare(sa.false())


@pytest.fixture
def duckdb_vocabulary(fresh_duckdb_engine, fresh_duckdb_resolved) -> Iterator[so.Session]:
    _create_missing_tables(
        MaintenanceContext(
            resolved=fresh_duckdb_resolved,
            engine=fresh_duckdb_engine,
            vocab_engine=fresh_duckdb_engine,
        ),
        vocabulary_included=True,
    )
    with so.Session(fresh_duckdb_engine) as session:
        session.add(Domain(domain_id="Condition", domain_name="Condition", domain_concept_id=0))
        session.add(
            Vocabulary(vocabulary_id="SNOMED", vocabulary_name="SNOMED", vocabulary_concept_id=0)
        )
        session.add(
            Concept_Class(
                concept_class_id="Clinical Finding",
                concept_class_name="Clinical Finding",
                concept_class_concept_id=0,
            )
        )
        session.flush()
        session.add(
            Concept(
                concept_id=0,
                concept_name="No matching concept",
                domain_id="Condition",
                vocabulary_id="SNOMED",
                concept_class_id="Clinical Finding",
                concept_code="0",
                valid_start_date=date(1970, 1, 1),
                valid_end_date=date(2099, 12, 31),
            )
        )
        session.flush()
        session.add(
            Relationship(
                relationship_id="Maps to",
                relationship_name="Maps to",
                is_hierarchical=0,
                defines_ancestry=0,
                reverse_relationship_id="Mapped from",
                relationship_concept_id=0,
            )
        )
        session.flush()
        _add_vocabulary(session)
        yield session


@pytest.mark.duckdb
@pytest.mark.db_dialect
def test_nested_set_operations_run_on_duckdb(duckdb_vocabulary):
    items = [
        ConceptSetItem(ROOT, include_descendants=True, include_mapped=True),
        ConceptSetItem(EXCLUDED_ROOT, include_descendants=True, is_excluded=True),
        ConceptSetItem(GRANDCHILD),
    ]

    assert _members(duckdb_vocabulary, items) == [
        ROOT,
        CHILD,
        CLASSIFICATION,
        GRANDCHILD,
        SOURCE_OF_CHILD,
        SOURCE_OF_GRANDCHILD,
    ]

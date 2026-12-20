"""AlchemyVocabularyOracle answers omop-semantics projection's vocabulary questions."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import date

import pytest
import sqlalchemy as sa
import sqlalchemy.orm as so

from omop_alchemy.cdm.model.vocabulary import (
    Concept,
    Concept_Ancestor,
    Concept_Relationship,
    Domain,
    Relationship,
)
from omop_alchemy.toolkit.core.concepts import AlchemyVocabularyOracle

pytest.importorskip("omop_semantics.projection")

PARENT, CHILD, CLASSIFIER, NON_STANDARD, INVALID, QUESTION, YES, NO = (
    10,
    11,
    12,
    13,
    14,
    20,
    21,
    22,
)
DUE_TO_OF, HAS_DUE_TO, HAS_ANSWER_CONCEPT = 44818878, 44818780, 45754656
TABLES = [
    t.__table__ for t in (Concept, Concept_Ancestor, Concept_Relationship, Relationship, Domain)
]
START, END = date(1970, 1, 1), date(2099, 12, 31)


def _concept(concept_id: int, domain: str, standard: str | None, invalid: str | None = None):
    return {
        "concept_id": concept_id,
        "concept_name": f"c{concept_id}",
        "domain_id": domain,
        "vocabulary_id": "SNOMED",
        "concept_class_id": "Clinical Finding",
        "concept_code": str(concept_id),
        "standard_concept": standard,
        "invalid_reason": invalid,
        "valid_start_date": START,
        "valid_end_date": END,
    }


def _relation(one: int, two: int, relationship_id: str, invalid: str | None = None):
    return {
        "concept_id_1": one,
        "concept_id_2": two,
        "relationship_id": relationship_id,
        "invalid_reason": invalid,
        "valid_start_date": START,
        "valid_end_date": END,
    }


def _ancestor(ancestor: int, descendant: int, level: int):
    return {
        "ancestor_concept_id": ancestor,
        "descendant_concept_id": descendant,
        "min_levels_of_separation": level,
        "max_levels_of_separation": level,
    }


@pytest.fixture
def engine() -> Iterator[sa.Engine]:
    engine = sa.create_engine("sqlite://").execution_options(
        schema_translate_map={table.schema: None for table in TABLES}
    )
    TABLES[0].metadata.create_all(engine, tables=TABLES)
    with engine.begin() as conn:
        conn.execute(
            sa.insert(Concept.__table__),
            [
                _concept(PARENT, "Condition", "S"),
                _concept(CHILD, "Condition", "S"),
                _concept(CLASSIFIER, "Drug", "C"),
                # Athena loads often store absent flags as empty strings.
                _concept(NON_STANDARD, "Condition", ""),
                _concept(INVALID, "Condition", "", "D"),
                _concept(QUESTION, "Observation", "S"),
                _concept(YES, "Meas Value", "S"),
                _concept(NO, "Meas Value", "S"),
            ],
        )
        conn.execute(
            sa.insert(Concept_Ancestor.__table__),
            [
                _ancestor(PARENT, PARENT, 0),
                _ancestor(CHILD, CHILD, 0),
                _ancestor(PARENT, CHILD, 1),
                _ancestor(CLASSIFIER, CLASSIFIER, 0),
                _ancestor(QUESTION, QUESTION, 0),
                _ancestor(YES, YES, 0),
                _ancestor(NO, NO, 0),
            ],
        )
        conn.execute(
            sa.insert(Concept_Relationship.__table__),
            [
                _relation(QUESTION, YES, "Has Answer"),
                _relation(QUESTION, NO, "Has Answer"),
                _relation(QUESTION, PARENT, "Has Answer", invalid="D"),  # invalid row: ignored
                _relation(CHILD, PARENT, "Is a"),
            ],
        )
        conn.execute(
            sa.insert(Relationship.__table__),
            [
                {
                    "relationship_id": "Due to of",
                    "relationship_name": "Due to of (SNOMED)",
                    "is_hierarchical": "0",
                    "defines_ancestry": "0",
                    "reverse_relationship_id": "Has due to",
                    "relationship_concept_id": DUE_TO_OF,
                },
                {
                    "relationship_id": "Has due to",
                    "relationship_name": "Has due to (SNOMED)",
                    "is_hierarchical": "0",
                    "defines_ancestry": "0",
                    "reverse_relationship_id": "Due to of",
                    "relationship_concept_id": HAS_DUE_TO,
                },
            ],
        )
        conn.execute(
            sa.insert(Domain.__table__),
            [
                {"domain_id": d, "domain_name": d, "domain_concept_id": cid}
                for d, cid in (
                    ("Condition", 19),
                    ("Drug", 13),
                    ("Observation", 27),
                    ("Meas Value", 34),
                )
            ],
        )
    yield engine
    engine.dispose()


@pytest.fixture
def oracle(engine: sa.Engine) -> AlchemyVocabularyOracle:
    return AlchemyVocabularyOracle(so.sessionmaker(engine))


def test_answers_follow_the_vocabulary_tables(oracle: AlchemyVocabularyOracle) -> None:
    assert oracle.is_descendant(CHILD, PARENT)
    assert not oracle.is_descendant(PARENT, CHILD)
    assert oracle.is_descendant(PARENT, PARENT)  # self row
    assert not oracle.is_descendant(NON_STANDARD, NON_STANDARD)  # no self row stored

    assert oracle.is_standard(PARENT)
    assert not oracle.is_standard(CLASSIFIER)
    assert not oracle.is_standard(NON_STANDARD)
    assert not oracle.is_standard(INVALID)
    assert not oracle.is_standard(-1)

    assert oracle.domain_of(PARENT) == "Condition"
    assert oracle.domain_of(NON_STANDARD) == "Condition"
    assert oracle.domain_of(INVALID) is None
    assert oracle.domain_of(-1) is None

    assert oracle.reverse_relationship_concept_id(DUE_TO_OF) == HAS_DUE_TO
    assert oracle.reverse_relationship_concept_id(HAS_DUE_TO) == DUE_TO_OF
    assert oracle.reverse_relationship_concept_id(PARENT) is None

    assert oracle.domain_concept_id("Condition") == 19
    assert oracle.domain_concept_id("Nope") is None

    assert oracle.closed_answer_concept_ids(QUESTION) == frozenset({YES, NO})
    assert oracle.closed_answer_concept_ids(PARENT) is None  # never an empty set


def test_an_unreadable_vocabulary_defers_answer_lists() -> None:
    from omop_semantics.projection import CheckStatus

    empty = sa.create_engine("sqlite://")  # no tables
    oracle = AlchemyVocabularyOracle(so.sessionmaker(empty))
    assert oracle.closed_answer_concept_ids(QUESTION) is CheckStatus.deferred
    with pytest.raises(sa.exc.OperationalError):
        oracle.is_standard(PARENT)


def test_a_caller_owned_session_is_used_and_left_open(engine: sa.Engine) -> None:
    with so.Session(engine) as session:
        oracle = AlchemyVocabularyOracle(session)
        assert oracle.is_standard(PARENT)
        assert oracle.closed_answer_concept_ids(QUESTION) == frozenset({YES, NO})
        assert session.execute(sa.select(sa.literal(1))).scalar() == 1


def test_it_passes_the_omop_semantics_conformance_check(oracle: AlchemyVocabularyOracle) -> None:
    projection = pytest.importorskip("omop_semantics.projection")
    check = getattr(projection, "check_vocabulary_oracle", None)
    if check is None:
        pytest.skip("check_vocabulary_oracle needs omop-semantics 1.0")
    concepts = (PARENT, CHILD, CLASSIFIER, NON_STANDARD, INVALID, QUESTION, YES, NO)
    assert (
        check(
            oracle,
            concept_ids=concepts,
            descendant_pairs=[(CHILD, PARENT)],
            relationship_concept_ids=[DUE_TO_OF],
        )
        == ()
    )
    # The shipped registry's concepts are missing from this vocabulary, which is
    # vocabulary content, not oracle behaviour: still no issues.
    assert check(oracle) == ()


def test_it_satisfies_the_protocol_for_type_checkers(oracle: AlchemyVocabularyOracle) -> None:
    from omop_semantics.projection import VocabularyOracle

    typed: VocabularyOracle = oracle
    assert typed is oracle

"""Tests for ConceptFilter, the shared CDM concept-table WHERE builder."""

from datetime import date
from typing import Any

import pytest
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql, sqlite

from omop_alchemy.cdm.model import (
    InvalidReasonFlag,
    StandardConceptFlag,
    normalised_flag,
    normalised_flag_expr,
)
from omop_alchemy.cdm.model.vocabulary import (
    Concept,
    Concept_Relationship,
    ConceptView,
    Drug_Strength,
    Relationship,
    Source_To_Concept_Map,
)
from omop_alchemy.cdm.query import ConceptColumns, ConceptFilter


def _seed_flagged_concept(session, concept_id, *, standard_concept=None, invalid_reason=None):
    """Add one concept carrying an arbitrary — possibly dirty — flag value."""
    session.add(
        Concept(
            concept_id=concept_id,
            concept_name=f"flag fixture {concept_id}",
            domain_id="Condition",
            vocabulary_id="SNOMED",
            concept_class_id="Clinical Finding",
            standard_concept=standard_concept,
            concept_code=f"flag-{concept_id}",
            valid_start_date=date(1970, 1, 1),
            valid_end_date=date(2099, 12, 31),
            invalid_reason=invalid_reason,
        )
    )
    session.flush()


class TestConceptFilterApply:
    def test_empty_filter_adds_no_clauses(self):
        query = sa.select(Concept.concept_id)
        result = ConceptFilter().apply(query)

        assert str(result) == str(query)

    def test_concept_ids_adds_in_clause(self):
        query = sa.select(Concept.concept_id)
        result = ConceptFilter(concept_ids=(1, 2, 3)).apply(query)

        compiled = str(result)
        assert "WHERE" in compiled
        assert "concept_id IN" in compiled

    def test_domains_adds_in_clause(self):
        query = sa.select(Concept.concept_id)
        result = ConceptFilter(domains=("Condition", "Drug")).apply(query)

        assert "domain_id IN" in str(result)

    def test_vocabularies_adds_in_clause(self):
        query = sa.select(Concept.concept_id)
        result = ConceptFilter(vocabularies=("SNOMED",)).apply(query)

        assert "vocabulary_id IN" in str(result)

    def test_require_standard_adds_clause(self):
        query = sa.select(Concept.concept_id)
        result = ConceptFilter(require_standard=True).apply(query)

        compiled = str(result).lower()
        assert "nullif" in compiled
        assert "trim" in compiled
        assert "coalesce" in compiled

    def test_require_active_adds_clause(self):
        query = sa.select(Concept.concept_id)
        result = ConceptFilter(require_active=True).apply(query)

        compiled = str(result).lower()
        assert "nullif" in compiled
        assert "trim" in compiled
        assert "is null" in compiled

    def test_require_active_does_not_exclude_null_invalid_reason(self, session):
        """Regression test: NULL invalid_reason (the normal, active case) must
        not be dropped by a SQL NOT IN three-valued-logic bug."""
        query = sa.select(Concept.concept_id)
        result = ConceptFilter(require_active=True).apply(query)

        returned_ids = set(session.scalars(result).all())
        all_ids = set(session.scalars(sa.select(Concept.concept_id)).all())
        assert returned_ids == all_ids
        assert returned_ids  # sanity: fixtures aren't empty

    def test_require_standard_executes_and_matches_fixtures(self, session):
        """Regression test: prove require_standard actually executes and
        matches real 'S' rows, not just that the compiled clause looks right."""
        query = sa.select(Concept.concept_id)
        result = ConceptFilter(require_standard=True).apply(query)

        returned_ids = set(session.scalars(result).all())
        all_ids = set(session.scalars(sa.select(Concept.concept_id)).all())
        assert returned_ids == all_ids - {0}  # the sentinel concept is not standard
        assert returned_ids  # sanity: fixtures aren't empty

    def test_require_standard_compiles_with_literal_binds(self):
        """The standard filter must compile to the standard flag only."""
        query = sa.select(Concept.concept_id)
        result = ConceptFilter(require_standard=True).apply(query)

        compiled = str(result.compile(compile_kwargs={"literal_binds": True}))
        assert "'S'" in compiled
        assert "'C'" not in compiled

    def test_include_classification_widens_to_the_union(self):
        """include_classification restores the pre-1.x 'S' or 'C' behaviour."""
        query = sa.select(Concept.concept_id)
        result = ConceptFilter(require_standard=True, include_classification=True).apply(query)

        compiled = str(result.compile(compile_kwargs={"literal_binds": True}))
        assert "'S'" in compiled
        assert "'C'" in compiled
        assert " OR " in compiled.upper()

    def test_include_classification_is_inert_without_require_standard(self):
        """It widens require_standard; alone it imposes no constraint at all."""
        query = sa.select(Concept.concept_id)
        result = ConceptFilter(include_classification=True).apply(query)

        assert str(result) == str(query)

    def test_include_classification_matches_the_legacy_union(self, session):
        """The composed union must reproduce the old ``IN ('S', 'C')`` result set
        exactly, so callers can restore prior behaviour by opting in."""
        for offset, flag in enumerate(("S", "C", None, "", "   ", "X"), start=1):
            _seed_flagged_concept(session, 930000 + offset, standard_concept=flag)

        union_ids = set(
            session.scalars(
                ConceptFilter(require_standard=True, include_classification=True).apply(
                    sa.select(Concept.concept_id)
                )
            ).all()
        )
        legacy_ids = set(
            session.scalars(
                sa.select(Concept.concept_id).where(
                    normalised_flag_expr(Concept.standard_concept).in_(("S", "C"))
                )
            ).all()
        )

        assert union_ids == legacy_ids
        # Sanity: the fixture actually contains both flags, so this is not a
        # vacuous comparison of two empty sets.
        assert 930001 in union_ids and 930002 in union_ids

    def test_require_standard_alone_excludes_classification(self, session):
        """Default behaviour: 'C' is not a valid mapping target."""
        _seed_flagged_concept(session, 931001, standard_concept="S")
        _seed_flagged_concept(session, 931002, standard_concept="C")

        returned = set(
            session.scalars(
                ConceptFilter(require_standard=True).apply(sa.select(Concept.concept_id))
            ).all()
        )

        assert 931001 in returned
        assert 931002 not in returned

    def test_is_empty(self):
        assert ConceptFilter().is_empty()
        assert not ConceptFilter(domains=("Drug",)).is_empty()
        assert not ConceptFilter(require_standard=True).is_empty()
        assert not ConceptFilter(require_active=True).is_empty()
        assert not ConceptFilter(excluded_concept_ids=(1,)).is_empty()
        assert not ConceptFilter(excluded_domains=("Drug",)).is_empty()
        assert not ConceptFilter(excluded_vocabularies=("SNOMED",)).is_empty()
        assert not ConceptFilter(concept_classes=("Ingredient",)).is_empty()
        assert not ConceptFilter(excluded_concept_classes=("Ingredient",)).is_empty()
        # include_classification widens require_standard rather than
        # constraining on its own, so it must not make a filter non-empty.
        assert ConceptFilter(include_classification=True).is_empty()


def _seed_concepts(session) -> None:
    """Add four concepts spread over two vocabularies and two domains."""
    for concept_id, vocabulary_id, domain_id, concept_class_id in (
        (940001, "SNOMED", "Condition", "Clinical Finding"),
        (940002, "SNOMED", "Drug", "Clinical Drug"),
        (940003, "LOINC", "Condition", "Clinical Finding"),
        (940004, "LOINC", "Drug", "Clinical Drug"),
    ):
        session.add(
            Concept(
                concept_id=concept_id,
                concept_name=f"exclusion fixture {concept_id}",
                domain_id=domain_id,
                vocabulary_id=vocabulary_id,
                concept_class_id=concept_class_id,
                concept_code=f"exclusion-{concept_id}",
                valid_start_date=date(1970, 1, 1),
                valid_end_date=date(2099, 12, 31),
            )
        )
    session.flush()


def _fixture_ids(session, concept_filter: ConceptFilter) -> set[int]:
    query = concept_filter.apply(sa.select(Concept.concept_id))
    return {i for i in session.scalars(query) if 940001 <= i <= 940004}


EXCLUSION_CASES = [
    (ConceptFilter(excluded_concept_ids=(940001, 940004)), {940002, 940003}),
    (ConceptFilter(excluded_vocabularies=("LOINC",)), {940001, 940002}),
    (ConceptFilter(excluded_domains=("Drug",)), {940001, 940003}),
    (ConceptFilter(excluded_vocabularies=("LOINC",), excluded_domains=("Drug",)), {940001}),
    (ConceptFilter(excluded_concept_ids=()), {940001, 940002, 940003, 940004}),
    (ConceptFilter(vocabularies=("SNOMED",), excluded_concept_ids=(940001,)), {940002}),
    (ConceptFilter(domains=("Drug",), excluded_vocabularies=("SNOMED",)), {940004}),
    (ConceptFilter(concept_classes=("Clinical Drug",)), {940002, 940004}),
    (ConceptFilter(excluded_concept_classes=("Clinical Drug",)), {940001, 940003}),
    (ConceptFilter(concept_classes=("Clinical Drug",), excluded_vocabularies=("LOINC",)), {940002}),
]


class TestConceptFilterExclusions:
    @pytest.mark.parametrize(
        "concept_filter, expected",
        EXCLUSION_CASES,
        ids=[
            "ids",
            "vocabulary",
            "domain",
            "vocabulary and domain",
            "empty exclusion drops nothing",
            "inclusion and exclusion on different fields",
            "included domain with excluded vocabulary",
            "concept class",
            "excluded concept class",
            "concept class with excluded vocabulary",
        ],
    )
    def test_excluded_values_are_dropped(self, session, concept_filter, expected):
        _seed_concepts(session)

        assert _fixture_ids(session, concept_filter) == expected

    @pytest.mark.parametrize(
        "dialect", [postgresql.dialect(), sqlite.dialect()], ids=["pg", "sqlite"]
    )
    def test_exclusions_send_each_list_as_one_parameter(self, dialect):
        def compiled(n: int):
            query = ConceptFilter(
                excluded_concept_ids=tuple(range(n)), excluded_domains=("Drug",)
            ).apply(sa.select(Concept.concept_id))
            return query.compile(dialect=dialect)

        assert str(compiled(1)) == str(compiled(70_000))
        assert len(compiled(70_000).params) == 2


class TestConceptColumns:
    """A filter constrains the columns it is given, and the concept table by default."""

    @staticmethod
    def _copy_table() -> sa.Table:
        return sa.Table(
            "concept_copy",
            sa.MetaData(),
            sa.Column("cid", sa.Integer),
            sa.Column("dom", sa.String),
            sa.Column("voc", sa.String),
            sa.Column("std", sa.Boolean),
            sa.Column("cls", sa.Boolean),
            sa.Column("val", sa.Boolean),
        )

    @classmethod
    def _columns(cls, table: sa.Table) -> ConceptColumns:
        return ConceptColumns(
            concept_id=table.c.cid,
            domain_id=table.c.dom,
            vocabulary_id=table.c.voc,
            is_standard=table.c.std,
            is_classification=table.c.cls,
            is_valid=table.c.val,
        )

    def test_default_columns_are_the_concept_table(self):
        query = sa.select(Concept.concept_id)
        concept_filter = ConceptFilter(
            concept_ids=(1, 2),
            excluded_vocabularies=("SNOMED",),
            require_standard=True,
            include_classification=True,
            require_active=True,
        )

        assert str(concept_filter.apply(query)) == str(
            concept_filter.apply(query, ConceptColumns.of_concept())
        )

    def test_other_columns_select_the_same_rows_without_touching_concept(self):
        table = self._copy_table()
        engine = sa.create_engine("sqlite://")
        table.metadata.create_all(engine)
        rows = [
            (1, "Drug", "RxNorm", True, False, True),
            (2, "Drug", "RxNorm", False, True, True),
            (3, "Condition", "SNOMED", True, False, False),
            (4, "Condition", "SNOMED", False, False, True),
        ]
        with engine.begin() as connection:
            connection.execute(
                sa.insert(table),
                [dict(zip(("cid", "dom", "voc", "std", "cls", "val"), row)) for row in rows],
            )

        def selected(concept_filter: ConceptFilter) -> set[int]:
            query = concept_filter.apply(sa.select(table.c.cid), self._columns(table))
            assert query.get_final_froms() == [table]
            with engine.connect() as connection:
                return set(connection.execute(query).scalars())

        assert selected(ConceptFilter()) == {1, 2, 3, 4}
        assert selected(ConceptFilter(excluded_vocabularies=("SNOMED",))) == {1, 2}
        assert selected(ConceptFilter(domains=("Condition",), require_active=True)) == {4}
        assert selected(ConceptFilter(require_standard=True)) == {1, 3}
        assert selected(ConceptFilter(require_standard=True, include_classification=True)) == {
            1,
            2,
            3,
        }
        assert selected(
            ConceptFilter(concept_ids=(1, 3, 4), excluded_vocabularies=("SNOMED",))
        ) == {1}

    @pytest.mark.parametrize(
        "concept_filter",
        [
            ConceptFilter(concept_classes=("Clinical Drug",)),
            ConceptFilter(excluded_concept_classes=()),
        ],
        ids=["included", "excluded"],
    )
    def test_concept_classes_need_a_concept_class_column(self, concept_filter):
        table = self._copy_table()
        with pytest.raises(ValueError, match="no concept_class_id"):
            concept_filter.apply(sa.select(table.c.cid), self._columns(table))

    def test_every_column_is_required(self):
        with pytest.raises(TypeError):
            ConceptColumns(concept_id=sa.column("cid"))  # ty: ignore[missing-argument]


class TestConceptFilterOverlap:
    @pytest.mark.parametrize("field", ConceptFilter._INCLUDED)
    def test_a_value_in_a_field_and_its_exclusion_is_rejected(self, field):
        values = {
            "concept_ids": (1, 2),
            "domains": ("Drug", "Condition"),
            "vocabularies": ("A", "B"),
            "concept_classes": ("Clinical Drug", "Ingredient"),
        }
        shared = values[field][:1]

        with pytest.raises(ValueError, match=f"{field} and excluded_{field} overlap"):
            _lenient_filter(**{field: values[field], f"excluded_{field}": shared})

    def test_disjoint_values_and_different_fields_are_accepted(self):
        ConceptFilter(concept_ids=(1, 2), excluded_concept_ids=(3,))
        ConceptFilter(domains=("Drug",), excluded_vocabularies=("Drug",))

    def test_an_empty_tuple_never_overlaps(self):
        ConceptFilter(domains=(), excluded_domains=("Drug",))
        ConceptFilter(domains=("Drug",), excluded_domains=())


class TestConceptFilterIntersect:
    def test_inclusion_tuples_intersect(self):
        a = ConceptFilter(concept_ids=(1, 2, 3), vocabularies=("SNOMED", "LOINC"))
        b = ConceptFilter(concept_ids=(2, 3, 4), vocabularies=("LOINC",))

        result = a.intersect(b)

        assert result.concept_ids == (2, 3)
        assert result.vocabularies == ("LOINC",)

    def test_concept_classes_intersect_and_their_exclusions_unite(self):
        a = ConceptFilter(
            concept_classes=("Clinical Drug", "Ingredient"),
            excluded_concept_classes=("Brand Name",),
        )
        b = ConceptFilter(concept_classes=("Ingredient",), excluded_concept_classes=("Dose Form",))

        result = a.intersect(b)

        assert result.concept_classes == ("Ingredient",)
        assert result.excluded_concept_classes == ("Brand Name", "Dose Form")

    def test_exclusion_tuples_unite(self):
        a = ConceptFilter(excluded_concept_ids=(1, 2), excluded_domains=("Drug",))
        b = ConceptFilter(excluded_concept_ids=(2, 3), excluded_vocabularies=("LOINC",))

        result = a.intersect(b)

        assert result.excluded_concept_ids == (1, 2, 3)
        assert result.excluded_domains == ("Drug",)
        assert result.excluded_vocabularies == ("LOINC",)

    def test_excluded_values_are_removed_from_the_inclusions(self):
        a = ConceptFilter(vocabularies=("SNOMED", "LOINC"), concept_ids=(1, 2))
        b = ConceptFilter(excluded_vocabularies=("LOINC",), excluded_concept_ids=(2,))

        result = a.intersect(b)

        assert result.vocabularies == ("SNOMED",)
        assert result.concept_ids == (1,)
        assert result.excluded_vocabularies == ("LOINC",)
        assert result.excluded_concept_ids == (2,)

    def test_everything_included_then_excluded_matches_nothing(self):
        a = ConceptFilter(domains=("Drug",))
        b = ConceptFilter(excluded_domains=("Drug",))

        assert a.intersect(b).domains == ()
        assert b.intersect(a).domains == ()

    def test_a_missing_field_imposes_nothing(self):
        f = ConceptFilter(concept_ids=(1, 2), excluded_domains=("Drug",))

        assert f.intersect(ConceptFilter()) == f
        assert ConceptFilter().intersect(f) == f

    def test_disjoint_inclusions_match_nothing(self):
        result = ConceptFilter(concept_ids=(1,)).intersect(ConceptFilter(concept_ids=(2,)))

        assert result.concept_ids == ()

    @pytest.mark.parametrize("flag", ["require_standard", "require_active"])
    def test_flags_hold_if_either_filter_sets_them(self, flag):
        flagged = _lenient_filter(**{flag: True})

        assert getattr(flagged.intersect(ConceptFilter()), flag)
        assert getattr(ConceptFilter().intersect(flagged), flag)
        assert not getattr(ConceptFilter().intersect(ConceptFilter()), flag)

    @pytest.mark.parametrize(
        "a, b, expected",
        [
            ({"require_standard": True, "include_classification": True}, {}, True),
            (
                {"require_standard": True, "include_classification": True},
                {"require_standard": True},
                False,
            ),
            (
                {"require_standard": True, "include_classification": True},
                {"require_standard": True, "include_classification": True},
                True,
            ),
            ({"include_classification": True}, {"include_classification": True}, False),
        ],
        ids=["other imposes nothing", "other is stricter", "both admit", "no standard requirement"],
    )
    def test_classification_is_admitted_only_if_every_standard_filter_admits_it(
        self, a, b, expected
    ):
        result = _lenient_filter(**a).intersect(_lenient_filter(**b))

        assert result.include_classification is expected

    def test_inputs_are_not_modified_and_the_result_is_normalised(self):
        a = ConceptFilter(concept_ids=(3, 1, 2))
        b = ConceptFilter(concept_ids=(2, 3))

        assert a.intersect(b).concept_ids == (2, 3)
        assert a.concept_ids == (1, 2, 3)
        assert b.concept_ids == (2, 3)

    def test_intersected_filter_selects_the_overlap(self, session):
        _seed_concepts(session)
        a = ConceptFilter(vocabularies=("SNOMED", "LOINC"), excluded_concept_ids=(940001,))
        b = ConceptFilter(domains=("Condition",), excluded_vocabularies=("SNOMED",))

        assert _fixture_ids(session, a.intersect(b)) == {940003}


def _lenient_filter(**fields: Any) -> ConceptFilter:
    """Build a filter from values the field annotations do not allow."""
    return ConceptFilter(**fields)


class TestConceptFilterNormalisation:
    @pytest.mark.parametrize(
        "field, given, expected",
        [
            ("vocabularies", ("SNOMED", "LOINC"), ("LOINC", "SNOMED")),
            ("domains", ("Drug", "Condition", "Drug"), ("Condition", "Drug")),
            ("concept_ids", (3, 1, 2, 3), (1, 2, 3)),
            ("excluded_vocabularies", ("SNOMED", "LOINC", "LOINC"), ("LOINC", "SNOMED")),
            ("excluded_domains", ("Drug", "Condition", "Drug"), ("Condition", "Drug")),
            ("excluded_concept_ids", (3, 1, 2, 3), (1, 2, 3)),
            ("concept_classes", ("Ingredient", "Clinical Drug"), ("Clinical Drug", "Ingredient")),
            ("excluded_concept_classes", ("Ingredient", "Ingredient"), ("Ingredient",)),
        ],
    )
    def test_tuples_become_sorted_without_duplicates(self, field, given, expected):
        assert getattr(ConceptFilter(**{field: given}), field) == expected

    def test_equal_filters_compare_and_hash_equal(self):
        a = ConceptFilter(vocabularies=("SNOMED", "LOINC"), concept_ids=(2, 1))
        b = ConceptFilter(vocabularies=("LOINC", "SNOMED", "LOINC"), concept_ids=(1, 2, 2))

        assert a == b
        assert hash(a) == hash(b)
        assert {a: "cached"}[b] == "cached"

    def test_unset_fields_stay_none_and_empty_ones_stay_empty(self):
        f = ConceptFilter(domains=())

        assert f.vocabularies is None
        assert f.domains == ()
        assert not f.is_empty()

    def test_empty_tuple_matches_no_concepts(self, session):
        query = ConceptFilter(domains=()).apply(sa.select(Concept.concept_id))

        assert session.scalars(query).all() == []

    def test_equivalent_filters_build_the_same_statement(self):
        query = sa.select(Concept.concept_id)
        a = ConceptFilter(vocabularies=("SNOMED", "LOINC")).apply(query)
        b = ConceptFilter(vocabularies=("LOINC", "SNOMED", "SNOMED")).apply(query)

        assert a.compile().params == b.compile().params

    @pytest.mark.parametrize("field", [*ConceptFilter._INCLUDED, *ConceptFilter._EXCLUDED])
    @pytest.mark.parametrize(
        "given",
        ["SNOMED", b"ab", {"SNOMED": 1}, 5, range(3), (n for n in (1, 2)), ["SNOMED"], {"SNOMED"}],
        ids=["str", "bytes", "dict", "int", "range", "generator", "list", "set"],
    )
    def test_anything_but_a_tuple_is_rejected(self, field, given):
        with pytest.raises(TypeError, match=f"{field} must be a tuple"):
            _lenient_filter(**{field: given})

    @pytest.mark.parametrize(
        "given",
        [("1", "2"), (1.5,), (1.0,), (True,), (None,), ((1,),), (1, "a")],
        ids=["str", "float", "whole float", "bool", "none", "tuple", "mixed"],
    )
    @pytest.mark.parametrize("field", ["concept_ids", "excluded_concept_ids"])
    def test_concept_ids_must_be_integers(self, field, given):
        with pytest.raises(TypeError, match=f"{field} must contain integers"):
            _lenient_filter(**{field: given})

    @pytest.mark.parametrize(
        "field",
        [
            "domains",
            "vocabularies",
            "concept_classes",
            "excluded_domains",
            "excluded_vocabularies",
            "excluded_concept_classes",
        ],
    )
    @pytest.mark.parametrize("given", [(1,), (None,), (b"Drug",), (("Drug",),), ("Drug", 1)])
    def test_names_must_be_strings(self, field, given):
        with pytest.raises(TypeError, match=f"{field} must contain strings"):
            _lenient_filter(**{field: given})

    def test_integer_types_are_stored_as_plain_ints(self):
        numpy = pytest.importorskip("numpy")
        f = _lenient_filter(concept_ids=(numpy.int64(2), numpy.int32(1), 2))

        assert f.concept_ids == (1, 2)
        assert all(type(n) is int for n in f.concept_ids)


class TestNormalisedFlagExpr:
    """normalised_flag_expr must trim whitespace and turn blank strings into
    NULL, while leaving NULL and non-blank values (canonical or not) alone."""

    @pytest.mark.parametrize(
        "raw, expected",
        [
            (None, None),
            ("", None),
            ("   ", None),
            ("S", "S"),
            (" S ", "S"),
            ("X", "X"),  # non-canonical, non-blank values pass through unchanged
        ],
    )
    def test_normalises_value(self, session, raw, expected):
        result = session.scalar(sa.select(normalised_flag_expr(sa.literal(raw, type_=sa.String))))
        assert result == expected


class TestConceptViewFlags:
    """ConceptView flags must distinguish standard and classification concepts."""

    @pytest.mark.parametrize(
        "standard_concept, expected",
        [
            (StandardConceptFlag.STANDARD, True),
            (f" {StandardConceptFlag.STANDARD} ", True),
            (StandardConceptFlag.CLASSIFICATION, False),
            (f" {StandardConceptFlag.CLASSIFICATION} ", False),
            (None, False),
            ("", False),
            ("   ", False),
            ("X", False),
        ],
    )
    def test_is_standard(self, standard_concept, expected):
        cv = ConceptView(standard_concept=standard_concept)
        assert cv.is_standard is expected

    @pytest.mark.parametrize(
        "standard_concept, expected",
        [
            (StandardConceptFlag.CLASSIFICATION, True),
            (f" {StandardConceptFlag.CLASSIFICATION} ", True),
            (StandardConceptFlag.STANDARD, False),
            (f" {StandardConceptFlag.STANDARD} ", False),
            (None, False),
            ("", False),
            ("   ", False),
            ("X", False),
        ],
    )
    def test_is_classification(self, standard_concept, expected):
        cv = ConceptView(standard_concept=standard_concept)
        assert cv.is_classification is expected

    @pytest.mark.parametrize(
        "invalid_reason, expected",
        [
            (None, True),
            ("", True),
            ("   ", True),
            (InvalidReasonFlag.DELETED, False),
            (InvalidReasonFlag.UPDATED, False),
        ],
    )
    def test_is_valid(self, invalid_reason, expected):
        cv = ConceptView(invalid_reason=invalid_reason)
        assert cv.is_valid is expected

    @pytest.mark.parametrize("invalid_reason", [None, "", "   ", "D", "U", "X", " X "])
    def test_is_valid_agrees_with_require_active_filter(self, session, invalid_reason):
        """PR feedback regression test: a 'dirty' row must not be judged
        active by ConceptFilter(require_active=True) but invalid by
        ConceptView.is_valid, or vice versa."""
        included_by_filter = session.scalar(
            sa.select(normalised_flag_expr(sa.literal(invalid_reason, type_=sa.String)).is_(None))
        )
        cv = ConceptView(invalid_reason=invalid_reason)
        assert cv.is_valid == included_by_filter

    @pytest.mark.parametrize(
        "standard_concept", [None, "", "   ", "S", " S ", "C", " C ", "X", " X "]
    )
    def test_is_standard_agrees_with_require_standard_filter(self, session, standard_concept):
        """Same consistency check as above, for is_standard/require_standard."""
        included_by_filter = bool(
            session.scalar(
                sa.select(
                    sa.func.coalesce(
                        normalised_flag_expr(sa.literal(standard_concept, type_=sa.String))
                        == StandardConceptFlag.STANDARD.value,
                        sa.false(),
                    )
                )
            )
        )
        cv = ConceptView(standard_concept=standard_concept)
        assert cv.is_standard == included_by_filter


class TestPredicateComplement:
    """The ``_expr`` predicates must be two-valued.

    ``nullif(trim(col), '') = 'S'`` evaluates to SQL NULL for an unset flag, so a
    bare ``NOT`` over it silently drops every unset-flag row instead of returning
    it. The predicates coalesce to false to close that hole; these tests pin it,
    because the failure is invisible in a plain WHERE clause.
    """

    FLAGS = ("S", "C", None, "", "   ", "X")

    def _seed_all_flags(self, session, base):
        for offset, flag in enumerate(self.FLAGS, start=1):
            _seed_flagged_concept(session, base + offset, standard_concept=flag)

    def _count(self, session, expr):
        return session.scalar(sa.select(sa.func.count()).select_from(Concept).where(expr))

    def test_is_standard_negation_returns_the_complement(self, session):
        self._seed_all_flags(session, 940000)
        total = session.scalar(sa.select(sa.func.count()).select_from(Concept))

        matching = self._count(session, Concept.is_standard_expr())
        complement = self._count(session, sa.not_(Concept.is_standard_expr()))

        assert matching + complement == total
        assert complement > 0  # unset-flag rows must survive the negation

    def test_is_classification_negation_returns_the_complement(self, session):
        self._seed_all_flags(session, 941000)
        total = session.scalar(sa.select(sa.func.count()).select_from(Concept))

        matching = self._count(session, Concept.is_classification_expr())
        complement = self._count(session, sa.not_(Concept.is_classification_expr()))

        assert matching + complement == total
        assert matching > 0

    def test_standard_and_classification_are_disjoint(self, session):
        self._seed_all_flags(session, 942000)

        both = self._count(
            session,
            sa.and_(Concept.is_standard_expr(), Concept.is_classification_expr()),
        )
        assert both == 0

    @pytest.mark.parametrize("flag", FLAGS)
    def test_python_and_sql_agree(self, session, flag):
        """The property and the expression must never disagree for any input."""
        concept_id = 943000 + abs(hash(str(flag))) % 900
        _seed_flagged_concept(session, concept_id, standard_concept=flag)

        row = session.execute(
            sa.select(
                Concept.is_standard_expr().label("sql_standard"),
                Concept.is_classification_expr().label("sql_classification"),
            ).where(Concept.concept_id == concept_id)
        ).one()
        concept = session.get(Concept, concept_id)

        assert concept.is_standard is bool(row.sql_standard)
        assert concept.is_classification is bool(row.sql_classification)


class TestRelationshipFlagPredicates:
    """``relationship.is_hierarchical`` / ``defines_ancestry`` hold '1'/'0' as
    *text*. ``'0'`` is truthy in Python, so a bare ``bool()`` on the raw column
    reports every relationship as hierarchical — the defect these predicates
    exist to make unreachable.
    """

    @pytest.mark.parametrize(
        "raw, expected",
        [
            ("1", True),
            (" 1 ", True),
            ("0", False),
            (" 0 ", False),
            ("", False),
            ("   ", False),
            (None, False),
            ("X", False),
        ],
    )
    def test_is_hierarchical_relationship(self, raw, expected):
        rel = Relationship(is_hierarchical=raw)
        assert rel.is_hierarchical_relationship is expected

    @pytest.mark.parametrize(
        "raw, expected",
        [("1", True), (" 1 ", True), ("0", False), ("", False), (None, False)],
    )
    def test_is_ancestry_defining(self, raw, expected):
        rel = Relationship(defines_ancestry=raw)
        assert rel.is_ancestry_defining is expected

    def test_zero_string_is_not_truthy_through_the_predicate(self):
        """Guards the exact bug: bool('0') is True, the predicate must not be."""
        rel = Relationship(is_hierarchical="0", defines_ancestry="0")
        assert bool(rel.is_hierarchical) is True  # the raw column, as stored
        assert rel.is_hierarchical_relationship is False
        assert rel.is_ancestry_defining is False

    def test_expressions_compile_to_the_true_flag_only(self):
        for expr in (
            Relationship.is_hierarchical_relationship_expr(),
            Relationship.is_ancestry_defining_expr(),
        ):
            assert isinstance(expr, sa.ColumnElement)
            compiled = str(expr.compile(compile_kwargs={"literal_binds": True}))
            assert "'1'" in compiled
            assert "'0'" not in compiled
            assert "coalesce" in compiled.lower()

    def test_defines_ancestry_expr_discriminates_in_sql(self, session):
        """Fixtures carry one ancestry-defining and one non-defining relationship."""
        defining = set(
            session.scalars(
                sa.select(Relationship.relationship_id).where(
                    Relationship.is_ancestry_defining_expr()
                )
            ).all()
        )
        all_ids = set(session.scalars(sa.select(Relationship.relationship_id)).all())

        assert defining
        assert defining != all_ids  # the '0' row must be excluded

    def test_python_and_sql_agree(self, session):
        for rel in session.scalars(sa.select(Relationship)).all():
            sql_value = session.scalar(
                sa.select(Relationship.is_ancestry_defining_expr()).where(
                    Relationship.relationship_id == rel.relationship_id
                )
            )
            assert rel.is_ancestry_defining is bool(sql_value)


class TestInvalidReasonMixin:
    """``InvalidReasonMixin`` is the single implementation of the validity rule
    for every CDM table carrying ``invalid_reason``."""

    MIXED_IN = (Concept, Concept_Relationship, Drug_Strength, Source_To_Concept_Map)

    @pytest.mark.parametrize("model", MIXED_IN, ids=lambda m: m.__name__)
    @pytest.mark.parametrize(
        "raw, expected",
        [
            (None, True),
            ("", True),
            ("   ", True),
            (InvalidReasonFlag.DELETED, False),
            (InvalidReasonFlag.UPDATED, False),
            (" D ", False),
            ("X", False),
        ],
    )
    def test_is_valid_is_identical_across_tables(self, model, raw, expected):
        assert model(invalid_reason=raw).is_valid is expected

    @pytest.mark.parametrize("model", MIXED_IN, ids=lambda m: m.__name__)
    def test_is_valid_expr_targets_its_own_table(self, model):
        compiled = str(model.is_valid_expr()).lower()
        assert f"{model.__tablename__}.invalid_reason" in compiled
        assert "is null" in compiled

    @pytest.mark.parametrize("model", MIXED_IN, ids=lambda m: m.__name__)
    def test_python_and_sql_agree_on_blank(self, session, model):
        """A blank string is *not* SQL NULL — the case a raw ``IS NULL`` test
        gets wrong, and the reason the normalisation exists."""
        for raw in (None, "", "   ", "D"):
            sql_value = session.scalar(
                sa.select(normalised_flag_expr(sa.literal(raw, type_=sa.String)).is_(None))
            )
            assert model(invalid_reason=raw).is_valid is bool(sql_value)


class TestNormalisedFlagPairing:
    """``normalised_flag`` is the published Python counterpart to
    ``normalised_flag_expr``; the two must never diverge."""

    @pytest.mark.parametrize(
        "raw", [None, "", " ", "   ", "S", " S ", "C", "D", "1", "0", "X", " X "]
    )
    def test_python_matches_sql(self, session, raw):
        sql_value = session.scalar(
            sa.select(normalised_flag_expr(sa.literal(raw, type_=sa.String)))
        )
        assert normalised_flag(raw) == sql_value

"""Governed concept groups and their database-backed expansion.

omop-semantics publishes *anchors*: governed concept IDs for named clinical
ideas, with no database access.  Expanding an anchor set into the concepts that
actually appear in data is vocabulary-release-specific, so it belongs here
rather than in the portable package.

``ConceptGroupSpec`` names a governed semantic unit and how to expand it.
``ResolvedConceptGroup`` is the expansion, cached per vocabulary, and answers
membership two ways from one definition::

    group = resolve_concept_group(session, SACT_DRUGS)

    drug.drug_concept_id in group            # Python, O(1)
    group.expression(Drug_Exposure.drug_concept_id)   # SQL, evaluated per query
    group.expression(Drug_Exposure.drug_concept_id, session=session)  # any topology

Both renderings come from the same spec, so they cannot disagree.  The SQL form
deliberately re-derives a subquery rather than embedding the resolved IDs as a
literal ``IN`` list: a closure of tens of thousands of IDs makes for poor query
plans and can exceed driver parameter limits.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import sqlalchemy as sa
import sqlalchemy.orm as so

from omop_alchemy.cdm.query import ConceptFilter

from .semantics import ConceptGroupAnchors
from .sets import ConceptSetItem, concept_set_membership, concept_set_select


@dataclass(frozen=True)
class ConceptGroupSpec:
    """A governed omop-semantics semantic unit plus how to expand it.

    Declarative and side-effect free: constructing one performs no I/O and
    touches no database. Members follow :mod:`.sets`, so an exact member is never
    removed by an excluded parent.

    Parameters
    ----------
    name : str
        Stable identifier for this group, used as the cache key. Use the
        governed semantic-unit name so the key derives from the governed
        identity rather than a locally invented label.
    unit : ConceptGroupAnchors
        The omop-semantics ``RuntimeSemanticUnit`` supplying anchors. Read
        lazily, so a spec can be declared at module scope without loading the
        semantics runtime. ``parent_ids`` expand through descendants,
        ``excluded_parent_ids`` subtract their descendants, and ``exact_ids``
        are listed.
    include_descendants : bool, default True
        Expand ``parent_ids`` through ``concept_ancestor``. When False the
        parents are listed like ``exact_ids``.
    concept_filter : ConceptFilter, optional
        Only members that pass this filter.
    """

    name: str
    unit: ConceptGroupAnchors
    include_descendants: bool = True
    concept_filter: ConceptFilter | None = None

    def parent_ids(self) -> tuple[int, ...]:
        """Governed descendant-expanding anchors."""
        return tuple(sorted(self.unit.parent_ids))

    def excluded_parent_ids(self) -> tuple[int, ...]:
        """Governed anchors whose descendants are subtracted."""
        return tuple(sorted(self.unit.excluded_parent_ids))

    def exact_ids(self) -> tuple[int, ...]:
        """Governed members matched directly, without descendant expansion."""
        return tuple(sorted(self.unit.exact_ids))

    def items(self) -> tuple[ConceptSetItem, ...]:
        """The anchors as concept set items."""
        return (
            *(
                ConceptSetItem(concept_id, include_descendants=self.include_descendants)
                for concept_id in self.parent_ids()
            ),
            *(
                ConceptSetItem(concept_id, include_descendants=True, is_excluded=True)
                for concept_id in self.excluded_parent_ids()
            ),
            *(ConceptSetItem(concept_id) for concept_id in self.exact_ids()),
        )

    def expression_for(
        self,
        column: sa.SQLColumnExpression[Any],
        *,
        session: so.Session | None = None,
    ) -> sa.ColumnElement[bool]:
        """SQL membership for this group.

        Without ``session`` the members are a subquery the database runs with
        the surrounding query, which lets a ``hybrid_property`` expose the set
        at class level; that form needs ``column`` on the vocabulary's database.
        Pass ``session`` when it may not be; see
        :func:`~.sets.concept_set_membership`.

        Parameters
        ----------
        column : sqlalchemy.SQLColumnExpression
            The concept ID column to test.
        session : sqlalchemy.orm.Session, optional
            Decides where the members are read.

        Returns
        -------
        sqlalchemy.ColumnElement[bool]
            ``column`` holds a member of the group.
        """
        return concept_set_membership(
            column, self.items(), concept_filter=self.concept_filter, session=session
        )


@dataclass(frozen=True)
class ResolvedConceptGroup:
    """A governed group expanded against one vocabulary."""

    spec: ConceptGroupSpec
    ids: frozenset[int] = field(repr=False)

    def __contains__(self, concept_id: int | None) -> bool:
        return concept_id is not None and concept_id in self.ids

    def __len__(self) -> int:
        return len(self.ids)

    def __repr__(self) -> str:
        return f"<ResolvedConceptGroup {self.spec.name!r} ids={len(self.ids)}>"

    def estimated_bytes(self) -> int:
        """Approximate retained size, for cache accounting.

        Measured at ~80 bytes per ID for a ``frozenset`` of OMOP-magnitude
        concept IDs: a distinct ``PyLong`` each, plus hash-table overhead at a
        0.6 load factor.
        """
        return 80 * len(self.ids)

    def expression(
        self,
        column: sa.SQLColumnExpression[Any],
        *,
        session: so.Session | None = None,
    ) -> sa.ColumnElement[bool]:
        """SQL membership for this group, delegating to the spec.

        Kept here so a caller holding a resolved group can reach either
        rendering without going back to the spec, but the definition lives in
        one place.
        """
        return self.spec.expression_for(column, session=session)


def build_concept_group(
    session: so.Session,
    spec: ConceptGroupSpec,
) -> ResolvedConceptGroup:
    """Expand a governed group against the vocabulary behind ``session`` in one query.

    Callers normally go through the cache in ``registry`` instead.

    Parameters
    ----------
    session : sqlalchemy.orm.Session
        Reads the vocabulary.
    spec : ConceptGroupSpec
        The group to expand.

    Returns
    -------
    ResolvedConceptGroup
        The members of the group.
    """
    statement = concept_set_select(spec.items(), concept_filter=spec.concept_filter)
    return ResolvedConceptGroup(spec=spec, ids=frozenset(session.scalars(statement)))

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

from omop_alchemy.statements import in_values

from .runtime import descendant_concept_select, descendant_membership
from .semantics import ConceptGroupAnchors


@dataclass(frozen=True)
class ConceptGroupSpec:
    """A governed omop-semantics semantic unit plus how to expand it.

    Declarative and side-effect free — constructing one performs no I/O and
    touches no database.

    Parameters
    ----------
    name
        Stable identifier for this group, used as the cache key.  Use the
        governed semantic-unit name so the key derives from the governed
        identity rather than a locally invented label.
    unit
        The omop-semantics ``RuntimeSemanticUnit`` supplying anchors.  Read
        lazily, so a spec can be declared at module scope without loading the
        semantics runtime. The unit supplies mixed-role anchors:
        ``parent_ids`` expand through descendants while ``exact_ids`` are
        matched directly.
    include_descendants
        Expand ``parent_ids`` through ``concept_ancestor``.  When False only
        the anchors themselves are members.
    require_standard
        Restrict expansion to concepts carrying a standardness flag.  Defaults to
        False, so expansion reads ``concept_ancestor`` without a standard
        filter. ``OMOPConceptSource.descendants`` defaults to requiring standard
        concepts.
    include_classification
        Widens ``require_standard`` to admit classification ('C') concepts.
        Defaults to True so a governed group can be anchored on a classification
        node (ATC, for example) without silently losing it.  Has no effect unless
        ``require_standard`` is set.
    """

    name: str
    unit: ConceptGroupAnchors
    include_descendants: bool = True
    require_standard: bool = False
    include_classification: bool = True

    def parent_ids(self) -> tuple[int, ...]:
        """Governed descendant-expanding anchors."""
        return tuple(sorted(self.unit.parent_ids))

    def excluded_parent_ids(self) -> tuple[int, ...]:
        """Governed anchors whose descendants are subtracted."""
        return tuple(sorted(self.unit.excluded_parent_ids))

    def exact_ids(self) -> tuple[int, ...]:
        """Governed members matched directly, without descendant expansion."""
        return tuple(sorted(self.unit.exact_ids))

    def expression_for(
        self,
        column: sa.SQLColumnExpression[Any],
        *,
        session: so.Session | None = None,
    ) -> sa.ColumnElement[bool]:
        """SQL membership for this group, traversing ``concept_ancestor``.

        Without *session* the traversal is a subquery performed by the
        database when the query runs, which is what lets a ``hybrid_property``
        expose the set at class level. That form needs *column* on the
        vocabulary's database. Pass *session* when it may not be; see
        :func:`~.runtime.descendant_membership`.

        Deliberately a subquery rather than a literal ``IN`` list built from a
        resolved group: a closure of tens of thousands of IDs degrades query
        plans and can exceed driver parameter limits.
        """
        parents = self.parent_ids()
        exact = self.exact_ids()

        clauses: list[sa.ColumnElement[bool]] = []

        if parents and self.include_descendants:
            expr = descendant_membership(
                column,
                parents,
                require_standard=self.require_standard,
                include_classification=self.include_classification,
                session=session,
            )
            excluded = self.excluded_parent_ids()
            if excluded:
                expr = expr & sa.not_(
                    descendant_membership(
                        column,
                        excluded,
                        require_standard=self.require_standard,
                        include_classification=self.include_classification,
                        session=session,
                    )
                )
            clauses.append(expr)
        elif parents:
            clauses.append(in_values(column, parents))

        if exact:
            clauses.append(in_values(column, exact))

        if not clauses:
            return sa.false()
        return sa.or_(*clauses)


@dataclass(frozen=True)
class ResolvedConceptGroup:
    """A governed group expanded against one vocabulary.

    Membership is
    ``(descendants(parents) - descendants(excluded parents)) | exact_ids``.
    Exact members are explicit inclusions and are never subtracted by the
    exclusion step, matching omop-semantics' composition contract.
    """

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
    """Expand a governed group against the vocabulary behind ``session``.

    Performs up to two queries — the include closure and, when the group
    declares exclusions, the exclude closure.  Callers should normally go
    through the cache in ``registry`` rather than calling this directly.
    """
    parents = spec.parent_ids()
    ids: set[int] = set()

    if parents:
        if spec.include_descendants:
            stmt = descendant_concept_select(
                parents,
                require_standard=spec.require_standard,
                include_classification=spec.include_classification,
            )
            ids |= set(session.execute(stmt).scalars().all())
            excluded = spec.excluded_parent_ids()
            if excluded:
                stmt = descendant_concept_select(
                    excluded,
                    require_standard=spec.require_standard,
                    include_classification=spec.include_classification,
                )
                ids -= set(session.execute(stmt).scalars().all())
        else:
            ids |= set(parents)

    # Exact members are explicit inclusions, applied after any subtraction.
    ids |= set(spec.exact_ids())

    return ResolvedConceptGroup(spec=spec, ids=frozenset(ids))

"""Shared CDM concept-table query filtering."""

from __future__ import annotations

import numbers
from dataclasses import dataclass, replace
from typing import Any, ClassVar

import sqlalchemy as sa

from omop_alchemy.cdm.model.vocabulary import Concept
from omop_alchemy.statements import in_values


@dataclass(frozen=True)
class ConceptFilter:
    """Search constraints for plain CDM ``concept``-table queries.

    All fields are optional. Unset fields impose no constraint.

    Attributes
    ----------
    concept_ids : tuple[int, ...], optional
        Restrict results to this set of concept IDs.
    domains : tuple[str, ...], optional
        Restrict results to concepts in these OMOP domains.
    vocabularies : tuple[str, ...], optional
        Restrict results to concepts from these vocabularies.
    require_standard : bool
        When ``True``, only concepts where ``Concept.is_standard`` is
        ``True`` are returned (``standard_concept == 'S'``, tolerating
        surrounding whitespace). Classification concepts (``'C'``) are
        excluded because they are not valid mapping targets. Default ``False``.
    include_classification : bool
        Only meaningful with ``require_standard``. When ``True``, classification
        concepts (``'C'``) are admitted alongside standard ones. Default ``False``.
    require_active : bool
        When ``True``, only concepts where ``Concept.is_valid`` is ``True``
        are returned (``invalid_reason`` is ``NULL``/blank/whitespace, i.e.
        not ``'D'`` or ``'U'``). Default ``False``.
    excluded_concept_ids : tuple[int, ...], optional
        Drop these concept IDs from the results.
    excluded_domains : tuple[str, ...], optional
        Drop concepts in these OMOP domains from the results.
    excluded_vocabularies : tuple[str, ...], optional
        Drop concepts from these vocabularies from the results.

    Notes
    -----
    - The ID, domain, vocabulary and their excluded fields are sets in meaning, so duplicates
      are removed and the values are sorted when the filter is created. Equal filters
      compare and hash equal and can key a cache.
    - An empty inclusion tuple matches no concepts and an empty exclusion tuple drops none.
      ``None`` imposes no constraint.
    - A value cannot be in both a field and its excluded counterpart (for example ``domains``
      and ``excluded_domains``). A ``ValueError`` is raised when the filter is created.
    - A ``TypeError`` is raised for a value that is not a tuple, and for elements that are
      not integers (concept IDs) or strings (domains, vocabularies).
    """

    concept_ids: tuple[int, ...] | None = None
    domains: tuple[str, ...] | None = None
    vocabularies: tuple[str, ...] | None = None
    require_standard: bool = False
    include_classification: bool = False
    require_active: bool = False
    excluded_concept_ids: tuple[int, ...] | None = None
    excluded_domains: tuple[str, ...] | None = None
    excluded_vocabularies: tuple[str, ...] | None = None

    _INCLUDED: ClassVar[dict[str, type]] = {
        "concept_ids": numbers.Integral,
        "domains": str,
        "vocabularies": str,
    }
    _EXCLUDED: ClassVar[dict[str, type]] = {
        "excluded_concept_ids": numbers.Integral,
        "excluded_domains": str,
        "excluded_vocabularies": str,
    }

    def __post_init__(self) -> None:
        for name, element_type in (self._INCLUDED | self._EXCLUDED).items():
            value = getattr(self, name)
            if value is None:
                continue
            if not isinstance(value, tuple):
                raise TypeError(
                    f"ConceptFilter.{name} must be a tuple, not {type(value).__name__}."
                )
            items = set()
            for item in value:
                # bool is subclass of int, but we don't want to accept True/False as concept IDs.
                if isinstance(item, bool) or not isinstance(item, element_type):
                    expected = "integers" if element_type is numbers.Integral else "strings"
                    raise TypeError(f"ConceptFilter.{name} must contain {expected}, got {item!r}.")
                items.add(int(item) if element_type is numbers.Integral else item)
            object.__setattr__(self, name, tuple(sorted(items)))
        for name in self._INCLUDED:
            included, excluded = getattr(self, name), getattr(self, f"excluded_{name}")
            if included is not None and excluded is not None:
                overlap = set(included) & set(excluded)
                if overlap:
                    raise ValueError(
                        f"ConceptFilter.{name} and excluded_{name} overlap: {tuple(sorted(overlap))}."
                    )

    def apply(self, query: sa.Select) -> sa.Select:
        """Apply filter constraints to a Select whose FROM clause includes Concept."""
        if self.concept_ids is not None:
            query = query.where(in_values(Concept.concept_id, self.concept_ids))

        if self.domains is not None:
            query = query.where(in_values(Concept.domain_id, self.domains))

        if self.vocabularies is not None:
            query = query.where(in_values(Concept.vocabulary_id, self.vocabularies))

        if self.excluded_concept_ids is not None:
            query = query.where(~in_values(Concept.concept_id, self.excluded_concept_ids))

        if self.excluded_domains is not None:
            query = query.where(~in_values(Concept.domain_id, self.excluded_domains))

        if self.excluded_vocabularies is not None:
            query = query.where(~in_values(Concept.vocabulary_id, self.excluded_vocabularies))

        if self.require_standard:
            query = query.where(
                sa.or_(
                    Concept.is_standard_expr(),
                    Concept.is_classification_expr(),
                )
                if self.include_classification
                else Concept.is_standard_expr()
            )
        if self.require_active:
            query = query.where(Concept.is_valid_expr())

        return query

    def is_empty(self) -> bool:
        """Return ``True`` if no constraints are set."""
        return (
            self.concept_ids is None
            and self.domains is None
            and self.vocabularies is None
            and self.excluded_concept_ids is None
            and self.excluded_domains is None
            and self.excluded_vocabularies is None
            and not self.require_standard
            and not self.require_active
        )

    def intersect(self, other: ConceptFilter) -> ConceptFilter:
        """Return the filter that admits only what both filters admit.

        Inclusion tuples are intersected and exclusion tuples are united, where ``None`` imposes
        nothing. Excluded values are then removed from the inclusion tuples. ``require_standard`` and ``require_active`` hold if either filter sets them.
        Classification concepts are admitted only if every filter requiring standard concepts
        admits them.

        Parameters
        ----------
        other : ConceptFilter
            Filter to combine with.

        Returns
        -------
        ConceptFilter
            The combined filter. Neither input is modified.
        """
        merged: dict[str, Any] = {}
        for names, combine in ((self._INCLUDED, set.intersection), (self._EXCLUDED, set.union)):
            for name in names:
                mine, theirs = getattr(self, name), getattr(other, name)
                if mine is None or theirs is None:
                    merged[name] = theirs if mine is None else mine
                else:
                    merged[name] = tuple(combine(set(mine), set(theirs)))
        for name in self._INCLUDED:
            included, excluded = merged[name], merged[f"excluded_{name}"]
            if included is not None and excluded is not None:
                # remove excluded values from included values
                merged[name] = tuple(set(included) - set(excluded))
        standard = [f for f in (self, other) if f.require_standard]
        merged["require_standard"] = bool(standard)
        merged["include_classification"] = bool(standard) and all(
            f.include_classification for f in standard
        )
        merged["require_active"] = self.require_active or other.require_active
        return replace(self, **merged)

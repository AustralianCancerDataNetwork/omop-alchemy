"""Shared CDM concept-table query filtering."""

from __future__ import annotations

import numbers
from dataclasses import dataclass, replace
from typing import Any, ClassVar

import sqlalchemy as sa

from omop_alchemy.cdm.model.vocabulary import Concept
from omop_alchemy.statements import in_values


@dataclass(frozen=True)
class ConceptColumns:
    """The SQL expressions a ``ConceptFilter`` constrains.

    ``ConceptColumns.of_concept()`` reads the ``concept`` table. A table that copies the
    filterable concept fields, such as an embedding table, supplies its own columns.
    The first six are required, so a query never mixes in a table it does not select from.
    ``concept_class_id`` is optional for tables without concept classes.

    Attributes
    ----------
    concept_id : sqlalchemy.SQLColumnExpression
    domain_id : sqlalchemy.SQLColumnExpression
    vocabulary_id : sqlalchemy.SQLColumnExpression
    is_standard : sqlalchemy.SQLColumnExpression
        Boolean, true for standard concepts. Never ``NULL``.
    is_classification : sqlalchemy.SQLColumnExpression
        Boolean, true for classification concepts. Never ``NULL``.
    is_valid : sqlalchemy.SQLColumnExpression
        Boolean, true for concepts that are not deprecated or upgraded. Never ``NULL``.
    concept_class_id : sqlalchemy.SQLColumnExpression, optional
        Concept class of each concept. ``None`` for a table without it.
    """

    concept_id: sa.SQLColumnExpression[Any]
    domain_id: sa.SQLColumnExpression[Any]
    vocabulary_id: sa.SQLColumnExpression[Any]
    is_standard: sa.SQLColumnExpression[bool]
    is_classification: sa.SQLColumnExpression[bool]
    is_valid: sa.SQLColumnExpression[bool]
    concept_class_id: sa.SQLColumnExpression[Any] | None = None

    @classmethod
    def of_concept(cls) -> ConceptColumns:
        """Return the columns of the CDM ``concept`` table."""
        return cls(
            concept_id=Concept.concept_id,
            domain_id=Concept.domain_id,
            vocabulary_id=Concept.vocabulary_id,
            is_standard=Concept.is_standard_expr(),
            is_classification=Concept.is_classification_expr(),
            is_valid=Concept.is_valid_expr(),
            concept_class_id=Concept.concept_class_id,
        )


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
    concept_classes : tuple[str, ...], optional
        Restrict results to concepts in these concept classes.
    excluded_concept_classes : tuple[str, ...], optional
        Drop concepts in these concept classes from the results.

    Notes
    -----
    - The ID, domain, vocabulary, concept class and their excluded fields are sets in meaning, so duplicates
      are removed and the values are sorted when the filter is created. Equal filters
      compare and hash equal and can key a cache.
    - An empty inclusion tuple matches no concepts and an empty exclusion tuple drops none.
      ``None`` imposes no constraint.
    - A value cannot be in both a field and its excluded counterpart (for example ``domains``
      and ``excluded_domains``). A ``ValueError`` is raised when the filter is created.
    - A ``TypeError`` is raised for a value that is not a tuple, and for elements that are
      not integers (concept IDs) or strings (domains, vocabularies, concept classes).
    - The concept class fields need ``ConceptColumns.concept_class_id``. ``apply`` raises a
      ``ValueError`` when they are set and the columns have none.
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
    concept_classes: tuple[str, ...] | None = None
    excluded_concept_classes: tuple[str, ...] | None = None

    _INCLUDED: ClassVar[dict[str, type]] = {
        "concept_ids": numbers.Integral,
        "domains": str,
        "vocabularies": str,
        "concept_classes": str,
    }
    _EXCLUDED: ClassVar[dict[str, type]] = {
        "excluded_concept_ids": numbers.Integral,
        "excluded_domains": str,
        "excluded_vocabularies": str,
        "excluded_concept_classes": str,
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

    def apply(self, query: sa.Select, columns: ConceptColumns | None = None) -> sa.Select:
        """Apply the filter constraints to a Select.

        Parameters
        ----------
        query : sqlalchemy.Select
            Query whose FROM clause includes the table of ``columns``.
        columns : ConceptColumns, optional
            Columns to constrain. Defaults to the ``concept`` table.

        Returns
        -------
        sqlalchemy.Select

        Raises
        ------
        ValueError
            If a concept class field is set and ``columns`` has no ``concept_class_id``.
        """
        columns = columns or ConceptColumns.of_concept()
        if self.concept_classes is not None or self.excluded_concept_classes is not None:
            if columns.concept_class_id is None:
                raise ValueError(
                    "ConceptFilter sets concept classes, but the columns have no concept_class_id."
                )
            if self.concept_classes is not None:
                query = query.where(in_values(columns.concept_class_id, self.concept_classes))
            if self.excluded_concept_classes is not None:
                query = query.where(
                    ~in_values(columns.concept_class_id, self.excluded_concept_classes)
                )
        if self.concept_ids is not None:
            query = query.where(in_values(columns.concept_id, self.concept_ids))

        if self.domains is not None:
            query = query.where(in_values(columns.domain_id, self.domains))

        if self.vocabularies is not None:
            query = query.where(in_values(columns.vocabulary_id, self.vocabularies))

        if self.excluded_concept_ids is not None:
            query = query.where(~in_values(columns.concept_id, self.excluded_concept_ids))

        if self.excluded_domains is not None:
            query = query.where(~in_values(columns.domain_id, self.excluded_domains))

        if self.excluded_vocabularies is not None:
            query = query.where(~in_values(columns.vocabulary_id, self.excluded_vocabularies))

        if self.require_standard:
            query = query.where(
                sa.or_(columns.is_standard, columns.is_classification)
                if self.include_classification
                else columns.is_standard
            )
        if self.require_active:
            query = query.where(columns.is_valid)

        return query

    def is_empty(self) -> bool:
        """Return ``True`` if no constraints are set."""
        return (
            all(getattr(self, name) is None for name in self._INCLUDED | self._EXCLUDED)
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

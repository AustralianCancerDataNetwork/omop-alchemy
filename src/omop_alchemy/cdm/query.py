"""Shared CDM concept-table query filtering."""

from __future__ import annotations

import numbers
from dataclasses import dataclass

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

    Notes
    -----
    - ``concept_ids``, ``domains`` and ``vocabularies`` are sets in meaning, so duplicates
      are removed and the values are sorted when the filter is created. Equal filters
      compare and hash equal and can key a cache.
    - An empty tuple matches no concepts. ``None`` imposes no constraint.
    - A ``TypeError`` is raised for a value that is not a tuple, and for elements that are
      not integers (``concept_ids``) or strings (``domains``, ``vocabularies``).
    """

    concept_ids: tuple[int, ...] | None = None
    domains: tuple[str, ...] | None = None
    vocabularies: tuple[str, ...] | None = None
    require_standard: bool = False
    include_classification: bool = False
    require_active: bool = False

    def __post_init__(self) -> None:
        for name, element_type in (
            ("concept_ids", numbers.Integral),
            ("domains", str),
            ("vocabularies", str),
        ):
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

    def apply(self, query: sa.Select) -> sa.Select:
        """Apply filter constraints to a Select whose FROM clause includes Concept."""
        if self.concept_ids is not None:
            query = query.where(in_values(Concept.concept_id, self.concept_ids))

        if self.domains is not None:
            query = query.where(in_values(Concept.domain_id, self.domains))

        if self.vocabularies is not None:
            query = query.where(in_values(Concept.vocabulary_id, self.vocabularies))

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
            and not self.require_standard
            and not self.require_active
        )

"""Delivered external-beam measurements linked to existing procedures."""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass, field
from itertools import batched
from math import isfinite

import sqlalchemy as sa
from sqlalchemy.orm import Session

from omop_alchemy.cdm.model.clinical import Measurement, Procedure_Occurrence
from omop_alchemy.toolkit.core.modifiers import (
    canonical_modifier_projection,
    canonical_modifier_target_projection,
    modifier_target_queries,
)
from omop_alchemy.toolkit.core.units import RadiationDoseUnitConversionRules

from .concept_sets import actual_external_beam_dose_concept_id


@dataclass(frozen=True)
class RTDoseMeasurement:
    """A procedure-linked dose reading with its original value and unit."""

    procedure_id: int
    person_id: int
    measurement_id: int
    value_as_number: float | None
    unit_concept_id: int | None
    unit_rules: RadiationDoseUnitConversionRules | None = field(
        default=None, repr=False, compare=False
    )

    @property
    def dose_gy(self) -> float | None:
        value = self.value_as_number
        if value is None or not isfinite(value) or value <= 0:
            return None
        rules = self.unit_rules or RadiationDoseUnitConversionRules.default()
        return rules.normalize_dose_gy(value, self.unit_concept_id)


def read_rt_dose_measurements(
    session: Session,
    procedure_ids: Collection[int],
    *,
    unit_rules: RadiationDoseUnitConversionRules | None = None,
) -> list[RTDoseMeasurement]:
    """Read governed delivered-dose modifiers for explicit procedure IDs."""
    if not procedure_ids:
        return []

    dose_concept_id = actual_external_beam_dose_concept_id()
    rules = unit_rules or RadiationDoseUnitConversionRules.default()
    source = canonical_modifier_projection(Measurement).where(
        Measurement.measurement_concept_id == dose_concept_id,
    )
    result: list[RTDoseMeasurement] = []
    for ids in batched(sorted(set(procedure_ids)), 5000):
        targets = canonical_modifier_target_projection(Procedure_Occurrence).where(
            Procedure_Occurrence.procedure_occurrence_id.in_(ids),
        )
        links = modifier_target_queries(source, targets).matches.subquery()
        statement = sa.select(
            links.c.resolved_target_event_id.label("procedure_id"),
            links.c.person_id,
            links.c.modifier_id.label("measurement_id"),
            links.c.value_as_number,
            links.c.unit_concept_id,
        ).order_by(links.c.resolved_target_event_id, links.c.modifier_id)
        result.extend(
            RTDoseMeasurement(**row, unit_rules=rules)
            for row in session.execute(statement).mappings()
        )
    return result

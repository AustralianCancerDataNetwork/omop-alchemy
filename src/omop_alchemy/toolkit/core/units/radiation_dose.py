"""Unit conversion for physical absorbed radiation dose."""

from __future__ import annotations

from dataclasses import dataclass
from functools import cache

from omop_alchemy.toolkit.core._semantics import default_semantics_runtime

CGY_TO_GY = 0.01


@dataclass(frozen=True)
class RadiationDoseUnitConcepts:
    """Concept IDs representing gray and centigray in a deployment."""

    gy: int
    cgy: int


def default_radiation_dose_unit_concepts() -> RadiationDoseUnitConcepts:
    units = default_semantics_runtime().measurements_numeric.radiation_dose_units
    return RadiationDoseUnitConcepts(gy=units.gy, cgy=units.cgy)


@dataclass(frozen=True)
class RadiationDoseUnitConversionRules:
    """Convert known physical absorbed dose units to gray."""

    units: RadiationDoseUnitConcepts

    @classmethod
    def default(cls) -> RadiationDoseUnitConversionRules:
        return default_radiation_dose_unit_conversion_rules()

    @property
    def dose_unit_conversion_to_gy(self) -> dict[int, float]:
        return {self.units.gy: 1.0, self.units.cgy: CGY_TO_GY}

    def normalize_dose_gy(self, value: float | None, unit_concept_id: int | None) -> float | None:
        if value is None or unit_concept_id is None:
            return None
        factor = self.dose_unit_conversion_to_gy.get(unit_concept_id)
        return value * factor if factor is not None else None


@cache
def default_radiation_dose_unit_conversion_rules() -> RadiationDoseUnitConversionRules:
    return RadiationDoseUnitConversionRules(units=default_radiation_dose_unit_concepts())

from __future__ import annotations

from dataclasses import dataclass

from omop_alchemy.toolkit.core._semantics import default_semantics_runtime


@dataclass(frozen=True)
class BodySizeMeasurementConcepts:
    """Canonical concept IDs and additional exact matches for measurement readers."""

    weight: int
    height: int
    additional_weight_ids: tuple[int, ...] = ()
    additional_height_ids: tuple[int, ...] = ()


def default_body_size_measurement_concepts() -> BodySizeMeasurementConcepts:
    numeric = default_semantics_runtime().measurements_numeric
    measurements = numeric.body_size_measurements
    return BodySizeMeasurementConcepts(
        weight=measurements.weight,
        height=measurements.height,
        additional_weight_ids=tuple(sorted(numeric.body_weight.exact_ids - {measurements.weight})),
        additional_height_ids=tuple(sorted(numeric.body_height.exact_ids - {measurements.height})),
    )

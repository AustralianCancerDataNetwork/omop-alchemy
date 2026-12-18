from datetime import date
from types import SimpleNamespace

from omop_alchemy.cdm.base import ModifierFieldConcepts
from omop_alchemy.cdm.model.clinical import MeasurementView


def test_measurement_view_requires_measurement_domain_for_linked_rows(monkeypatch):
    concepts = {
        4_160_593: SimpleNamespace(domain_id="Observation"),
        100: SimpleNamespace(domain_id="Measurement"),
        1: SimpleNamespace(domain_id="Type Concept"),
    }
    fake_session = SimpleNamespace(get=lambda _model, concept_id: concepts.get(concept_id))
    monkeypatch.setattr(
        "omop_alchemy.cdm.model.clinical.measurement.so.object_session", lambda _row: fake_session
    )

    rt_modifier = MeasurementView(
        measurement_id=1,
        person_id=11,
        measurement_concept_id=4_160_593,
        measurement_date=date(2026, 1, 1),
        measurement_type_concept_id=1,
        measurement_event_id=20,
        meas_event_field_concept_id=ModifierFieldConcepts.PROCEDURE_OCCURRENCE,
    )
    unrelated_observation = MeasurementView(
        measurement_id=2,
        person_id=11,
        measurement_concept_id=4_160_593,
        measurement_date=date(2026, 1, 1),
        measurement_type_concept_id=1,
    )
    regular_measurement = MeasurementView(
        measurement_id=3,
        person_id=11,
        measurement_concept_id=100,
        measurement_date=date(2026, 1, 1),
        measurement_type_concept_id=1,
    )

    # The generic view checks the concept domain for every Measurement row.
    assert not rt_modifier.is_domain_valid
    assert not unrelated_observation.is_domain_valid
    assert regular_measurement.is_domain_valid

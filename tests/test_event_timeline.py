"""Behavioural coverage for the lightweight clinical event timeline."""

from __future__ import annotations

import json
from datetime import date, datetime

import pytest
import sqlalchemy as sa
import sqlalchemy.orm as so
from sqlalchemy import event
from sqlalchemy.dialects import sqlite

from omop_alchemy.cdm.base import ModifierFieldConcepts
from omop_alchemy.cdm.model.clinical import (
    Condition_Occurrence,
    Drug_Exposure,
    Measurement,
    MeasurementView,
    Observation,
    ObservationView,
    Person,
)
from omop_alchemy.toolkit.core.events import ClinicalEventRow
from omop_alchemy.toolkit.core.timeline import (
    ClinicalEvent,
    Condition_Event,
    Drug_Exposure_Event,
    Measurement_Event,
    Observation_Event,
    Person_Timeline,
)
from omop_alchemy.toolkit.core.timeline.event_timeline import EventMapping


def test_observation_event_implements_the_timeline_contract():
    event = Observation_Event(
        observation_id=7,
        person_id=101,
        observation_concept_id=900_001,
        observation_date=date(2026, 1, 20),
        observation_datetime=datetime(2026, 1, 20, 9, 30),
        observation_type_concept_id=32817,
        value_as_string="family history",
    )

    assert isinstance(event, ClinicalEventRow)
    assert event.event_id == 7
    assert event.event_source_table == "observation"
    assert event.event_field_concept_id == ModifierFieldConcepts.OBSERVATION
    assert event.event_concept_id == 900_001
    assert event.event_date == date(2026, 1, 20)
    assert event.event_time.start == datetime(2026, 1, 20, 9, 30)
    assert event.event_time.end is None
    assert event.event_value().type == "string"
    assert event.event_value().value == "family history"

    payload = json.loads(event.to_json())
    assert payload["event_id"] == 7
    assert payload["event_source_table"] == "observation"
    assert payload["event_concept_id"] == 900_001
    assert "concept_id" not in payload


def test_observation_event_is_part_of_person_timeline_and_compiles():
    assert Observation_Event in Person_Timeline.EVENT_TABLES

    statement = sa.select(Observation_Event).where(Observation_Event.person_id == 101)
    compiled = str(statement.compile(dialect=sqlite.dialect()))

    assert "observation" in compiled
    assert "person_id" in compiled


def test_drug_exposure_quantity_is_a_numeric_timeline_value():
    event = Drug_Exposure_Event(
        drug_exposure_id=8,
        person_id=101,
        drug_concept_id=900_002,
        drug_exposure_start_date=date(2026, 1, 21),
        drug_type_concept_id=32817,
        quantity=12.5,
    )

    assert event.event_value().type == "numeric"
    assert event.event_value().value == 12.5
    assert event.to_dict()["value"] == {"type": "numeric", "value": 12.5}


def test_measurement_event_only_declares_measurement_value_columns():
    assert Measurement_Event._mapping.value_fields == [
        "value_as_concept_id",
        "value_as_number",
    ]


def test_measurement_and_observation_views_expose_schema_backed_unit_context():
    measurement_relationships = MeasurementView.__mapper__.relationships
    observation_relationships = ObservationView.__mapper__.relationships

    assert "unit_concept" in measurement_relationships
    assert "unit_source_concept" in measurement_relationships
    assert "unit_concept" in observation_relationships
    assert "unit_source_concept" not in observation_relationships


def test_all_timeline_events_use_clinical_event_behaviour():
    assert Condition_Event.to_json is ClinicalEvent.to_json
    assert Drug_Exposure_Event.to_json is ClinicalEvent.to_json
    assert Observation_Event.to_json is ClinicalEvent.to_json


@pytest.mark.parametrize("model", [Measurement_Event, Observation_Event])
@pytest.mark.parametrize("has_datetime", [False, True])
def test_single_date_events_remain_points_with_inferred_metadata(model, has_datetime):
    mapping = EventMapping.from_model(model)
    assert mapping.start_date_field is not None
    fields = {mapping.start_date_field: date(2026, 9, 17)}
    if has_datetime:
        assert mapping.start_datetime_field is not None
        fields[mapping.start_datetime_field] = datetime(2026, 9, 17, 9, 30)
    event = model(**fields)
    assert mapping.end_date_field is None
    assert mapping.end_datetime_field is None
    assert event.event_time.kind == "point"
    assert event.to_dict()["event_end"] is None


@pytest.mark.parametrize("model", [Condition_Event, Drug_Exposure_Event])
@pytest.mark.parametrize("has_datetime", [False, True])
def test_interval_events_infer_independent_endpoints(model, has_datetime):
    mapping = EventMapping.from_model(model)
    assert mapping.start_date_field is not None
    assert mapping.end_date_field is not None
    fields = {
        mapping.start_date_field: date(2026, 9, 16),
        mapping.end_date_field: date(2026, 9, 17),
    }
    expected_end = datetime(2026, 9, 17, 23, 59, 59, 999999)
    if has_datetime:
        assert mapping.start_datetime_field is not None
        assert mapping.end_datetime_field is not None
        fields[mapping.start_datetime_field] = datetime(2026, 9, 16, 9, 30)
        fields[mapping.end_datetime_field] = expected_end = datetime(2026, 9, 17, 11, 30)
    event = model(**fields)
    assert event.event_time.kind == "interval"
    assert event.event_time.end == expected_end
    assert event.to_dict()["event_end"] == expected_end.isoformat()


def test_explicit_endpoint_overrides_can_disable_inferred_intervals():
    mapping = EventMapping.from_model(
        Condition_Event,
        end_date_field=None,
        end_datetime_field=None,
    )
    assert mapping.end_date_field is None
    assert mapping.end_datetime_field is None
    overridden = EventMapping.from_model(
        Condition_Event,
        end_date_field="custom_end_date",
        end_datetime_field="custom_end_datetime",
    )
    assert overridden.end_date_field == "custom_end_date"
    assert overridden.end_datetime_field == "custom_end_datetime"


COHORT = (9001, 9002, 9003)
CONCEPT_ID = 100
TYPE_CONCEPT_ID = 1


@pytest.fixture
def cohort_session(session: so.Session):
    """Person 9001 has a condition and a measurement, 9002 has one event in
    every table, and 9003 has no events. Nothing is committed."""
    session.add_all(
        Person(
            person_id=person_id,
            year_of_birth=1980,
            gender_concept_id=CONCEPT_ID,
            race_concept_id=CONCEPT_ID,
            ethnicity_concept_id=CONCEPT_ID,
        )
        for person_id in COHORT
    )
    session.add_all(
        [
            Condition_Occurrence(
                condition_occurrence_id=9001,
                person_id=COHORT[0],
                condition_concept_id=CONCEPT_ID,
                condition_start_date=date(2020, 3, 1),
                condition_type_concept_id=TYPE_CONCEPT_ID,
            ),
            Measurement(
                measurement_id=9001,
                person_id=COHORT[0],
                measurement_concept_id=CONCEPT_ID,
                measurement_date=date(2020, 1, 1),
                measurement_type_concept_id=TYPE_CONCEPT_ID,
            ),
            Condition_Occurrence(
                condition_occurrence_id=9002,
                person_id=COHORT[1],
                condition_concept_id=CONCEPT_ID,
                condition_start_date=date(2020, 4, 1),
                condition_type_concept_id=TYPE_CONCEPT_ID,
            ),
            Measurement(
                measurement_id=9002,
                person_id=COHORT[1],
                measurement_concept_id=CONCEPT_ID,
                measurement_date=date(2020, 2, 1),
                measurement_type_concept_id=TYPE_CONCEPT_ID,
            ),
            Drug_Exposure(
                drug_exposure_id=9001,
                person_id=COHORT[1],
                drug_concept_id=CONCEPT_ID,
                drug_exposure_start_date=date(2020, 5, 1),
                drug_exposure_end_date=date(2020, 5, 2),
                drug_type_concept_id=TYPE_CONCEPT_ID,
            ),
            Observation(
                observation_id=9001,
                person_id=COHORT[1],
                observation_concept_id=CONCEPT_ID,
                observation_date=date(2020, 6, 1),
                observation_type_concept_id=TYPE_CONCEPT_ID,
            ),
        ]
    )
    session.flush()
    session.expunge_all()
    yield session


def _identities(events) -> list[tuple[str, int]]:
    return [(type(e).__name__, e.event_id) for e in events]


def _count_statements(session: so.Session):
    statements: list[str] = []

    def capture(_connection, _cursor, statement, *_args):
        statements.append(statement)

    engine = session.get_bind()
    event.listen(engine, "before_cursor_execute", capture)
    return statements, lambda: event.remove(engine, "before_cursor_execute", capture)


def test_load_cohort_returns_the_same_events_as_loading_each_person(cohort_session):
    expected = {
        person_id: _identities(cohort_session.get(Person_Timeline, person_id).events)
        for person_id in COHORT
    }
    cohort_session.expunge_all()

    timelines = Person_Timeline.load_cohort(cohort_session, COHORT)

    assert {t.person_id: _identities(t.events) for t in timelines} == expected
    assert len(expected[COHORT[1]]) == 4


def test_load_cohort_keeps_request_order_and_skips_missing_and_duplicate_ids(cohort_session):
    timelines = Person_Timeline.load_cohort(
        cohort_session, [COHORT[2], 99, COHORT[0], COHORT[2], COHORT[1]]
    )
    assert [t.person_id for t in timelines] == [COHORT[2], COHORT[0], COHORT[1]]


def test_load_cohort_of_nothing_runs_no_query(cohort_session):
    statements, stop = _count_statements(cohort_session)
    try:
        assert Person_Timeline.load_cohort(cohort_session, []) == []
    finally:
        stop()
    assert statements == []


@pytest.mark.parametrize("size", [1, 3])
def test_load_cohort_runs_one_query_per_table_whatever_the_size(cohort_session, size):
    statements, stop = _count_statements(cohort_session)
    try:
        timelines = Person_Timeline.load_cohort(cohort_session, COHORT[:size])
        assert len(statements) == 1 + len(Person_Timeline.EVENT_TABLES)
        for timeline in timelines:
            list(timeline.events)
            list(timeline.timeline)
    finally:
        stop()
    assert len(statements) == 1 + len(Person_Timeline.EVENT_TABLES)


def test_loaded_timeline_is_ordered_by_event_start(cohort_session):
    timeline = {t.person_id: t for t in Person_Timeline.load_cohort(cohort_session, COHORT)}[
        COHORT[1]
    ]
    starts = [e.event_time.start for e in timeline.timeline]
    assert starts == sorted(starts)
    assert len(starts) == 4


def test_load_events_fills_people_already_in_hand_with_one_query_per_table(cohort_session):
    people = [cohort_session.get(Person_Timeline, person_id) for person_id in COHORT]
    expected = {t.person_id: _identities(t.events) for t in people}
    cohort_session.expire_all()

    statements, stop = _count_statements(cohort_session)
    try:
        filled = Person_Timeline.load_events(cohort_session, [*people, people[0]])
        queries = len(statements)
        loaded = [_identities(t.events) for t in filled]
        queries_after_reading = len(statements)
    finally:
        stop()
    assert queries == len(Person_Timeline.EVENT_TABLES)
    assert queries_after_reading == queries
    assert loaded == [expected[person_id] for person_id in COHORT]


def test_load_events_of_nobody_runs_no_query(cohort_session):
    statements, stop = _count_statements(cohort_session)
    try:
        assert Person_Timeline.load_events(cohort_session, []) == []
    finally:
        stop()
    assert statements == []


def test_load_events_rejects_a_transient_timeline(cohort_session):
    with pytest.raises(ValueError, match="persistent"):
        Person_Timeline.load_events(cohort_session, [Person_Timeline(person_id=1)])

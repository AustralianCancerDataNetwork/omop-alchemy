"""Person_Timeline serialises the person and its ordered events as one record."""

from __future__ import annotations

import json
from datetime import date

import pytest
import sqlalchemy.orm as so
from sqlalchemy import event

from omop_alchemy.cdm.model.clinical import Condition_Occurrence, Measurement, Person
from omop_alchemy.toolkit.core.timeline import Person_Timeline

PERSON_ID = 9101
CONCEPT_ID = 100
TYPE_CONCEPT_ID = 1


@pytest.fixture
def person(session: so.Session) -> Person_Timeline:
    """A person with a measurement on 2020-01-01 and a condition on 2020-03-01. Nothing is committed."""
    session.add(
        Person(
            person_id=PERSON_ID,
            year_of_birth=1980,
            gender_concept_id=CONCEPT_ID,
            race_concept_id=CONCEPT_ID,
            ethnicity_concept_id=CONCEPT_ID,
        )
    )
    session.add_all(
        [
            Condition_Occurrence(
                condition_occurrence_id=PERSON_ID,
                person_id=PERSON_ID,
                condition_concept_id=CONCEPT_ID,
                condition_start_date=date(2020, 3, 1),
                condition_type_concept_id=TYPE_CONCEPT_ID,
            ),
            Measurement(
                measurement_id=PERSON_ID,
                person_id=PERSON_ID,
                measurement_concept_id=CONCEPT_ID,
                measurement_date=date(2020, 1, 1),
                measurement_type_concept_id=TYPE_CONCEPT_ID,
            ),
        ]
    )
    session.flush()
    session.expire_all()
    return session.get_one(Person_Timeline, PERSON_ID)


def test_to_dict_adds_the_events_in_timeline_order(person: Person_Timeline):
    data = person.to_dict()

    assert data["person_id"] == PERSON_ID
    assert data["timeline"] == [event.to_dict() for event in person.timeline]
    assert [event["event_source_table"] for event in data["timeline"]] == [
        "measurement",
        "condition_occurrence",
    ]


def test_to_json_is_one_string_holding_the_person_and_timeline(person: Person_Timeline):
    payload = json.loads(person.to_json())

    assert isinstance(person.to_json(), str)
    assert payload["person_id"] == PERSON_ID
    assert [event["event_start"] for event in payload["timeline"]] == [
        "2020-01-01T00:00:00",
        "2020-03-01T00:00:00",
    ]


def test_only_and_exclude_apply_to_the_top_level_keys(person: Person_Timeline):
    assert set(person.to_dict(only={"timeline"})) == {"timeline"}
    assert set(person.to_dict(only={"person_id"})) == {"person_id"}
    assert "timeline" not in person.to_dict(exclude={"timeline"})
    assert "person_id" not in person.to_dict(exclude={"person_id"})


def test_excluding_the_timeline_runs_no_event_query(person: Person_Timeline, session: so.Session):
    engine = session.get_bind()
    statements: list[str] = []

    def record(conn, cursor, statement, parameters, context, executemany) -> None:
        statements.append(statement)

    event.listen(engine, "before_cursor_execute", record)
    try:
        person.to_dict(exclude={"timeline"})
        assert not any("measurement" in sql for sql in statements)
        person.to_dict()
        assert any("measurement" in sql for sql in statements)
    finally:
        event.remove(engine, "before_cursor_execute", record)


def test_a_person_without_events_has_an_empty_timeline(session: so.Session):
    session.add(
        Person(
            person_id=PERSON_ID + 1,
            year_of_birth=1980,
            gender_concept_id=CONCEPT_ID,
            race_concept_id=CONCEPT_ID,
            ethnicity_concept_id=CONCEPT_ID,
        )
    )
    session.flush()

    assert session.get_one(Person_Timeline, PERSON_ID + 1).to_dict()["timeline"] == []

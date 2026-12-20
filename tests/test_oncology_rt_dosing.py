from __future__ import annotations

from datetime import date

from sqlalchemy.orm import Session

from omop_alchemy.cdm.base import ModifierFieldConcepts
from omop_alchemy.cdm.model.clinical import (
    Measurement,
    Procedure_Occurrence,
)
from omop_alchemy.toolkit.analytics.oncology import (
    OncologyProcedure,
    RTDoseMeasurement,
    RTDoseSummary,
    read_rt_dose_measurements,
    summarize_rt_procedures_by,
)
from omop_alchemy.toolkit.analytics.oncology.oncology_rt_dosing import OncologyRTDosingMixin
from omop_alchemy.toolkit.core.units import (
    RadiationDoseUnitConcepts,
    RadiationDoseUnitConversionRules,
)
from tests.conftest import table_of


def _dose(
    procedure_id: int,
    measurement_id: int,
    value: float | None,
    unit: int | None,
    *,
    person_id: int = 11,
) -> RTDoseMeasurement:
    return RTDoseMeasurement(procedure_id, person_id, measurement_id, value, unit)


def _procedure(procedure_id: int) -> OncologyProcedure:
    return OncologyProcedure(
        procedure_occurrence_id=procedure_id,
        person_id=11,
        procedure_concept_id=50,
        procedure_date=date(2026, 1, 1),
        procedure_type_concept_id=1,
        quantity=1,
    )


def _insert_rows(engine, measurements: list[dict]) -> None:
    with engine.begin() as connection:
        connection.execute(
            table_of(Procedure_Occurrence).insert(),
            [
                {
                    "procedure_occurrence_id": 1,
                    "person_id": 11,
                    "procedure_concept_id": 50,
                    "procedure_date": date(2026, 1, 1),
                    "procedure_type_concept_id": 1,
                },
                {
                    "procedure_occurrence_id": 2,
                    "person_id": 22,
                    "procedure_concept_id": 50,
                    "procedure_date": date(2026, 1, 2),
                    "procedure_type_concept_id": 1,
                },
            ],
        )
        connection.execute(table_of(Measurement).insert(), measurements)


def _measurement(
    measurement_id: int,
    *,
    procedure_id: int = 1,
    person_id: int = 11,
    field_id: int = ModifierFieldConcepts.PROCEDURE_OCCURRENCE,
    value: float | None = 200.0,
    unit_id: int | None = 32_666,
    concept_id: int = 4_160_593,
) -> dict:
    return {
        "measurement_id": measurement_id,
        "person_id": person_id,
        "measurement_concept_id": concept_id,
        "measurement_date": date(2026, 1, 1),
        "measurement_type_concept_id": 1,
        "value_as_number": value,
        "unit_concept_id": unit_id,
        "measurement_event_id": procedure_id,
        "meas_event_field_concept_id": field_id,
    }


def test_reader_normalizes_cgy_and_gy_and_filters_invalid_links(fresh_engine):
    engine = fresh_engine
    from orm_loader.helpers import Base

    Base.metadata.create_all(
        engine,
        tables=[table_of(Procedure_Occurrence), table_of(Measurement)],
    )
    _insert_rows(
        engine,
        [
            _measurement(101),
            _measurement(102, procedure_id=2, person_id=22, value=3, unit_id=9_519),
            _measurement(103, person_id=99),
            _measurement(104, field_id=ModifierFieldConcepts.MEASUREMENT),
            _measurement(105, concept_id=100),
            _measurement(106, procedure_id=3),
        ],
    )
    with Session(engine) as session:
        rows = read_rt_dose_measurements(session, {1, 2})

    assert [
        (
            row.procedure_id,
            row.measurement_id,
            row.value_as_number,
            row.unit_concept_id,
            row.dose_gy,
        )
        for row in rows
    ] == [
        (1, 101, 200.0, 32_666, 2.0),
        (2, 102, 3.0, 9_519, 3.0),
    ]


def test_reader_preserves_invalid_value_and_unit_for_summary_diagnostics(fresh_engine):
    from orm_loader.helpers import Base

    Base.metadata.create_all(
        fresh_engine,
        tables=[table_of(Procedure_Occurrence), table_of(Measurement)],
    )
    _insert_rows(
        fresh_engine,
        [
            _measurement(201, value=None),
            _measurement(202, procedure_id=2, person_id=22, value=float("nan"), unit_id=9_519),
            _measurement(203, unit_id=123),
        ],
    )
    with Session(fresh_engine) as session:
        rows = read_rt_dose_measurements(session, {1, 2})

    assert [row.measurement_id for row in rows] == [201, 203, 202]
    assert rows[0].value_as_number is None and rows[0].dose_gy is None
    assert rows[1].value_as_number == 200 and rows[1].unit_concept_id == 123
    assert rows[1].dose_gy is None
    # SQLite stores NaN as NULL; the summary's pure-value test below exercises
    # rejection of an actual non-finite Python float.


def test_dose_summary_reports_coverage_and_requires_comparable_complete_group():
    procedures = [_procedure(1), _procedure(2), _procedure(1)]
    doses = [
        _dose(1, 101, 200, 32_666),
        _dose(1, 102, 300, 32_666),
    ]

    ambiguous = RTDoseSummary.from_procedures(
        procedures,
        group_key="care-plan-7",
        dose_measurements=doses,
        dose_group_comparable=True,
    )
    assert ambiguous.n_procedures == 3
    assert ambiguous.total_quantity == 3
    assert ambiguous.dose_coverage is not None
    assert ambiguous.dose_coverage.n_distinct_procedures == 2
    assert ambiguous.dose_coverage.n_ambiguous_dose == 1
    assert ambiguous.dose_coverage.n_missing_dose == 1
    assert ambiguous.total_dose_gy is None
    assert ambiguous.dose_evaluability.reason == "multiple_dose_measurements"


def test_dose_summary_reports_missing_nonfinite_unsupported_and_complete_coverage():
    procedures = [_procedure(1), _procedure(2), _procedure(3), _procedure(4)]
    doses = [
        _dose(1, 101, None, 32_666),
        _dose(2, 102, float("inf"), 9_519),
        _dose(3, 103, 5, 123),
    ]
    incomplete = RTDoseSummary.from_procedures(
        procedures,
        group_key="explicit-target-group",
        dose_measurements=doses,
        dose_group_comparable=True,
    )
    assert incomplete.dose_coverage is not None
    assert incomplete.dose_coverage.n_missing_dose == 1
    assert incomplete.dose_coverage.n_missing_numeric_values == 1
    assert incomplete.dose_coverage.n_invalid_numeric_values == 1
    assert incomplete.dose_coverage.n_unsupported_units == 1
    assert incomplete.total_dose_gy is None

    complete = RTDoseSummary.from_procedures(
        [_procedure(1), _procedure(2)],
        group_key="explicit-target-group",
        dose_measurements=[
            _dose(1, 101, 200, 32_666),
            _dose(2, 102, 3, 9_519),
        ],
        dose_group_comparable=True,
    )
    assert complete.dose_evaluability.evaluable
    assert complete.total_dose_gy == 5.0

    care_plan_only = RTDoseSummary.from_procedures(
        [_procedure(1)],
        group_key="care-plan-7",
        dose_measurements=[_dose(1, 101, 200, 32_666)],
    )
    assert care_plan_only.dose_coverage is not None
    assert care_plan_only.dose_coverage.n_with_one_valid_dose == 1
    assert care_plan_only.dose_evaluability.reason == "dose_group_not_comparable"
    assert care_plan_only.total_dose_gy is None


def test_null_negative_zero_and_wrong_person_doses_cannot_produce_totals():
    for dose, reason in [
        (_dose(1, 100, None, 32_666), "missing_numeric_value"),
        (_dose(1, 100, -300, 32_666), "invalid_numeric_value"),
        (_dose(1, 100, 0, 9_519), "invalid_numeric_value"),
        (_dose(1, 100, 200, 32_666, person_id=22), "missing_dose_measurement"),
    ]:
        summary = RTDoseSummary.from_procedures(
            [_procedure(1)],
            group_key="verified-target",
            dose_measurements=[dose],
            dose_group_comparable=True,
        )

        assert summary.dose_evaluability.reason == reason
        assert summary.total_dose_gy is None


def test_quantity_only_summary_retains_legacy_counts():
    row = _procedure(1)
    summary = RTDoseSummary.from_procedures([row, row], group_key="legacy")

    assert (summary.n_procedures, summary.total_quantity) == (2, 2)
    assert summary.dose_coverage is None
    assert summary.dose_evaluability.reason == "not_evaluated"


def test_episode_dose_queries_are_explicit_and_share_one_cached_read(monkeypatch):
    class Episode(OncologyRTDosingMixin):
        def __init__(self):
            self.rt_procedures = [_procedure(1), _procedure(2)]
            for procedure in self.rt_procedures:
                procedure.procedure_source_value = "verified-target"

    calls = []
    session = object()

    def read(attached_session, procedure_ids):
        calls.append((attached_session, procedure_ids))
        return [_dose(1, 100, 200, 32_666), _dose(2, 101, 300, 32_666)]

    path = "omop_alchemy.toolkit.analytics.oncology.oncology_rt_dosing"
    monkeypatch.setattr(f"{path}.read_rt_dose_measurements", read)
    monkeypatch.setattr(f"{path}.require_session", lambda _episode: session)
    episode = Episode()

    assert episode.rt_dose_summary.dose_coverage is None
    (legacy_group,) = episode.rt_dose_summaries_by_site
    assert legacy_group.dose_coverage is None
    assert calls == []

    (grouped,) = episode.summarize_rt_dose_by_site()
    assert grouped.dose_coverage is not None
    assert grouped.dose_coverage.n_with_one_valid_dose == 2
    assert grouped.total_dose_gy is None

    (verified,) = episode.summarize_rt_dose_by_site(comparable_groups={"verified-target"})
    assert verified.total_dose_gy == 5.0
    assert calls == [(session, {1, 2})]


def test_custom_unit_rules_reuse_cached_readings(monkeypatch):
    class Episode(OncologyRTDosingMixin):
        def __init__(self):
            self.rt_procedures = [_procedure(1), _procedure(2)]
            for procedure in self.rt_procedures:
                procedure.procedure_source_value = "verified-target"

    calls = []

    def read(attached_session, procedure_ids):
        calls.append(procedure_ids)
        return [_dose(1, 100, 200, 101), _dose(2, 101, 300, 101)]

    path = "omop_alchemy.toolkit.analytics.oncology.oncology_rt_dosing"
    monkeypatch.setattr(f"{path}.read_rt_dose_measurements", read)
    monkeypatch.setattr(f"{path}.require_session", lambda _episode: object())
    episode = Episode()
    rules = RadiationDoseUnitConversionRules(units=RadiationDoseUnitConcepts(gy=100, cgy=101))

    (default,) = episode.summarize_rt_dose_by_site(comparable_groups={"verified-target"})
    assert default.total_dose_gy is None

    (custom,) = episode.summarize_rt_dose_by_site(
        comparable_groups={"verified-target"}, unit_rules=rules
    )
    assert custom.total_dose_gy == 5.0
    assert calls == [{1, 2}]


def test_reader_accepts_custom_unit_concepts(fresh_engine):
    from orm_loader.helpers import Base

    Base.metadata.create_all(
        fresh_engine,
        tables=[table_of(Procedure_Occurrence), table_of(Measurement)],
    )
    _insert_rows(fresh_engine, [_measurement(201, unit_id=101)])
    rules = RadiationDoseUnitConversionRules(units=RadiationDoseUnitConcepts(gy=100, cgy=101))

    with Session(fresh_engine) as session:
        (reading,) = read_rt_dose_measurements(session, {1}, unit_rules=rules)

    assert reading.dose_gy == 2.0
    assert rules.normalize_dose_gy(0, 101) == 0.0
    assert rules.normalize_dose_gy(-200, 101) == -2.0
    assert rules.normalize_dose_gy(200, 32666) is None


def test_finite_inputs_that_overflow_the_total_remain_unevaluable():
    summary = RTDoseSummary.from_procedures(
        [_procedure(1), _procedure(2)],
        group_key="verified-target",
        dose_measurements=[_dose(1, 100, 1e308, 9519), _dose(2, 101, 1e308, 9519)],
        dose_group_comparable=True,
    )
    assert summary.dose_evaluability.reason == "dose_total_overflow"
    assert summary.total_dose_gy is None


def test_only_explicitly_comparable_keys_receive_group_totals():
    summaries = summarize_rt_procedures_by(
        [_procedure(1), _procedure(2)],
        key=lambda procedure: procedure.procedure_occurrence_id,
        dose_measurements=[_dose(1, 101, 200, 32666), _dose(2, 102, 300, 32666)],
        comparable_groups={1},
    )
    assert [(summary.group_key, summary.total_dose_gy) for summary in summaries] == [
        (1, 2.0),
        (2, None),
    ]
    assert summaries[1].dose_evaluability.reason == "dose_group_not_comparable"

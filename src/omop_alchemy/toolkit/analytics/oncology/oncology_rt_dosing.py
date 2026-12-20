from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Collection, Hashable, Sequence
from dataclasses import dataclass
from datetime import date
from functools import cached_property
from math import fsum, isfinite
from typing import Any, Self

from omop_alchemy.toolkit.core._grouping import group_and_summarize
from omop_alchemy.toolkit.core.units import RadiationDoseUnitConversionRules
from omop_alchemy.toolkit.episodes.handling import DoseEvaluability

from .oncology_procedure_occurrence import OncologyProcedure
from .rt_dose_measurements import RTDoseMeasurement, read_rt_dose_measurements
from .session_guard import require_session

_NOT_EVALUATED = DoseEvaluability(False, "not_evaluated")


@dataclass(frozen=True)
class RTDoseCoverage:
    """Counts at the distinct procedure grain for linked delivered doses."""

    n_distinct_procedures: int
    n_with_one_valid_dose: int
    n_missing_dose: int
    n_ambiguous_dose: int
    n_missing_numeric_values: int
    n_invalid_numeric_values: int
    n_unsupported_units: int


@dataclass(frozen=True)
class RTDoseSummary:
    """
    Radiotherapy procedure summary for one caller-chosen site/group key.

    OMOP procedure rows do not provide one universal RT dose model. This summary
    exposes dates, procedure concepts, modifiers, counts, and evaluability so a
    site-specific RT policy can decide what is clinically meaningful.
    """

    group_key: object
    n_procedures: int
    first_date: date | None
    last_date: date | None
    total_quantity: int | None
    procedure_concept_ids: frozenset[int]
    modifier_concept_ids: frozenset[int]
    evaluability: DoseEvaluability
    dose_coverage: RTDoseCoverage | None = None
    dose_evaluability: DoseEvaluability = _NOT_EVALUATED
    total_dose_gy: float | None = None

    @classmethod
    def from_procedures(
        cls,
        procedures: Sequence[OncologyProcedure],
        *,
        group_key: object,
        dose_measurements: Sequence[RTDoseMeasurement] | None = None,
        dose_group_comparable: bool = False,
    ) -> Self:
        """Summarize radiotherapy procedure rows for one grouping key."""
        dates = [
            procedure.procedure_date
            for procedure in procedures
            if procedure.procedure_date is not None
        ]
        quantities = [
            procedure.quantity for procedure in procedures if procedure.quantity is not None
        ]
        coverage, dose_evaluability, total_dose_gy = _summarize_delivered_dose(
            procedures,
            dose_measurements,
            dose_group_comparable=dose_group_comparable,
        )
        return cls(
            group_key=group_key,
            n_procedures=len(procedures),
            first_date=min(dates) if dates else None,
            last_date=max(dates) if dates else None,
            total_quantity=sum(quantities) if quantities else None,
            procedure_concept_ids=frozenset(
                procedure.procedure_concept_id for procedure in procedures
            ),
            modifier_concept_ids=frozenset(
                procedure.modifier_concept_id
                for procedure in procedures
                if procedure.modifier_concept_id is not None
            ),
            evaluability=rt_dose_evaluability(procedures),
            dose_coverage=coverage,
            dose_evaluability=dose_evaluability,
            total_dose_gy=total_dose_gy,
        )


def _summarize_delivered_dose(
    procedures: Sequence[OncologyProcedure],
    measurements: Sequence[RTDoseMeasurement] | None,
    *,
    dose_group_comparable: bool,
) -> tuple[RTDoseCoverage | None, DoseEvaluability, float | None]:
    if measurements is None:
        return None, _NOT_EVALUATED, None

    procedure_keys = {(p.person_id, p.procedure_occurrence_id) for p in procedures}
    by_procedure: dict[tuple[int, int], dict[int, RTDoseMeasurement]] = defaultdict(dict)
    for measurement in measurements:
        key = measurement.person_id, measurement.procedure_id
        by_procedure[key][measurement.measurement_id] = measurement

    missing = ambiguous = missing_numeric = invalid_numeric = unsupported = 0
    doses: list[float] = []
    for key in procedure_keys:
        rows = by_procedure.get(key, {})
        if not rows:
            missing += 1
        elif len(rows) != 1:
            ambiguous += 1
        else:
            measurement = next(iter(rows.values()))
            if measurement.value_as_number is None:
                missing_numeric += 1
            elif not isfinite(measurement.value_as_number) or measurement.value_as_number <= 0:
                invalid_numeric += 1
            elif (dose := measurement.dose_gy) is None:
                unsupported += 1
            else:
                doses.append(dose)

    coverage = RTDoseCoverage(
        n_distinct_procedures=len(procedure_keys),
        n_with_one_valid_dose=len(doses),
        n_missing_dose=missing,
        n_ambiguous_dose=ambiguous,
        n_missing_numeric_values=missing_numeric,
        n_invalid_numeric_values=invalid_numeric,
        n_unsupported_units=unsupported,
    )
    reason = next(
        (
            reason
            for condition, reason in (
                (not procedure_keys, "no_rt_procedures"),
                (ambiguous, "multiple_dose_measurements"),
                (missing, "missing_dose_measurement"),
                (missing_numeric, "missing_numeric_value"),
                (invalid_numeric, "invalid_numeric_value"),
                (unsupported, "unsupported_unit"),
                (not dose_group_comparable, "dose_group_not_comparable"),
            )
            if condition
        ),
        None,
    )
    if reason is not None:
        return coverage, DoseEvaluability(False, reason), None
    try:
        total = fsum(doses)
    except OverflowError:
        return coverage, DoseEvaluability(False, "dose_total_overflow"), None
    return coverage, DoseEvaluability(True), total


def rt_dose_evaluability(
    procedures: Sequence[OncologyProcedure],
) -> DoseEvaluability:
    if not procedures:
        return DoseEvaluability(False, "no_rt_procedures")
    if any(procedure.quantity is None for procedure in procedures):
        return DoseEvaluability(False, "missing_quantity")
    return DoseEvaluability(True)


def summarize_rt_procedures_by(
    procedures: Sequence[OncologyProcedure],
    key: Callable[[OncologyProcedure], Hashable],
    *,
    dose_measurements: Sequence[RTDoseMeasurement] | None = None,
    comparable_groups: Collection[Hashable] = (),
) -> list[RTDoseSummary]:
    """Summarize groups and total dose only for explicitly comparable keys."""
    if dose_measurements is None:
        return group_and_summarize(procedures, key, RTDoseSummary.from_procedures)

    by_procedure: dict[int, list[RTDoseMeasurement]] = defaultdict(list)
    for measurement in dose_measurements:
        by_procedure[measurement.procedure_id].append(measurement)

    comparable_keys = set(comparable_groups)

    def summarize(group: Sequence[OncologyProcedure], *, group_key: Hashable) -> RTDoseSummary:
        procedure_ids = {procedure.procedure_occurrence_id for procedure in group}
        return RTDoseSummary.from_procedures(
            group,
            group_key=group_key,
            dose_measurements=[
                row for procedure_id in procedure_ids for row in by_procedure[procedure_id]
            ],
            dose_group_comparable=group_key in comparable_keys,
        )

    return group_and_summarize(procedures, key, summarize)


def rt_site_key(procedure: OncologyProcedure) -> object:
    if procedure.modifier_concept_id is not None:
        return procedure.modifier_concept_id
    if procedure.procedure_source_value is not None:
        return procedure.procedure_source_value
    return "unknown_site"


class OncologyRTDosingMixin:
    """
    RT dose/site summary interface for oncology treatment episodes.
    """

    @property
    def _linked_oncology_events(self) -> list[Any]:
        raise NotImplementedError

    @cached_property
    def rt_procedures(self) -> list[OncologyProcedure]:
        procedures = [
            event
            for event in self._linked_oncology_events
            if isinstance(event, OncologyProcedure) and event.is_radiotherapy
        ]
        procedures.sort(key=lambda procedure: procedure.procedure_date)
        return procedures

    @cached_property
    def rt_dose_measurements(self) -> list[RTDoseMeasurement]:
        procedure_ids = {procedure.procedure_occurrence_id for procedure in self.rt_procedures}
        if not procedure_ids:
            return []
        return read_rt_dose_measurements(require_session(self), procedure_ids)

    def summarize_rt_dose_by_site(
        self,
        *,
        comparable_groups: Collection[Hashable] = (),
        unit_rules: RadiationDoseUnitConversionRules | None = None,
    ) -> list[RTDoseSummary]:
        """Load linked readings and total only caller-verified site groups.

        Deployments with local dose unit concepts can pass matching conversion
        rules. The default rules use the cached episode readings.
        """
        if unit_rules is None:
            dose_measurements = self.rt_dose_measurements
        else:
            procedure_ids = {
                procedure.procedure_occurrence_id for procedure in self.rt_procedures
            }
            dose_measurements = (
                read_rt_dose_measurements(
                    require_session(self), procedure_ids, unit_rules=unit_rules
                )
                if procedure_ids
                else []
            )
        return summarize_rt_procedures_by(
            self.rt_procedures,
            rt_site_key,
            dose_measurements=dose_measurements,
            comparable_groups=comparable_groups,
        )

    @cached_property
    def rt_dose_summaries_by_site(self) -> list[RTDoseSummary]:
        return summarize_rt_procedures_by(self.rt_procedures, rt_site_key)

    @cached_property
    def rt_dose_summary(self) -> RTDoseSummary:
        return RTDoseSummary.from_procedures(self.rt_procedures, group_key="all_rt")

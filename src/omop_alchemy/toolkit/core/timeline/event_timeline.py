import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import date, datetime, time
from types import EllipsisType
from typing import Any, Literal, Protocol, Unpack, cast

from oa_configurator import Role
from orm_loader.tables.typing import ToDictKwargs
from sqlalchemy import inspect, select
from sqlalchemy.orm import Session, object_session

from omop_alchemy.cdm.model.clinical import (
    Condition_Occurrence,
    Drug_Exposure,
    Measurement,
    Observation,
    Person,
)
from omop_alchemy.cdm.model.clinical.event_metadata import clinical_event_model_spec
from omop_alchemy.statements import in_values
from omop_alchemy.toolkit.core.events import ClinicalEventRow

TemporalKind = Literal["point", "interval"]

EventValueType = Literal["numeric", "concept", "string", "none"]


@dataclass(frozen=True)
class EventValue:
    type: EventValueType
    value: float | int | str | None

    @property
    def is_numeric(self) -> bool:
        return self.type == "numeric"

    @property
    def is_concept(self) -> bool:
        return self.type == "concept"


@dataclass(frozen=True)
class EventTime:
    """
    Canonical temporal representation for an event.
    """

    start: datetime
    end: datetime | None = None

    @property
    def kind(self) -> TemporalKind:
        return "interval" if self.end is not None else "point"


class ClinicalEventProtocol(ClinicalEventRow, Protocol):
    """
    Interface for ORM rows that can be projected into a patient timeline.
    """

    """Primary clinical concept driving the event"""

    @property
    def concept_id(self) -> int: ...

    """
    Canonical event time.
    Handles date vs datetime, start-only vs start+end.
    """

    @property
    def event_time(self) -> EventTime: ...

    """
    Numeric or categorical values associated with the event.
    Used for feature construction (e.g. value_as_number).
    """

    def event_value(self) -> EventValue: ...

    """
    Non-feature metadata (units, source value, modifiers).
    """

    def event_metadata(self) -> Mapping[str, Any]: ...

    def to_dict(
        self,
        *,
        include_nulls: bool = False,
        only: set[str] | None = None,
        exclude: set[str] | None = None,
    ) -> dict[str, Any]: ...
    def to_json(self, **kwargs: Unpack[ToDictKwargs]) -> str: ...


@dataclass
class EventMapping:
    event_id_field: str
    event_field_concept_id: int
    event_source_table: str
    concept_field: str
    start_date_field: str
    start_datetime_field: str | None = None
    end_date_field: str | None = None
    end_datetime_field: str | None = None
    value_fields: list[str] | None = None

    @classmethod
    def from_model(
        cls,
        model: type[Any],
        *,
        end_date_field: str | None | EllipsisType = ...,
        end_datetime_field: str | None | EllipsisType = ...,
        value_fields: list[str] | None = None,
    ) -> "EventMapping":
        """Build event fields from shared CDM metadata, including intervals.

        Equal start/end column declarations denote a point event. Omitted
        endpoint arguments infer independent end columns; a string overrides
        the corresponding column, and explicit None disables that endpoint.
        """
        spec = clinical_event_model_spec(model)
        return cls(
            event_id_field=spec.event_id_column,
            event_field_concept_id=spec.event_field_concept_id,
            event_source_table=spec.event_source_table,
            concept_field=spec.event_concept_id_column,
            start_date_field=spec.event_date_column,
            start_datetime_field=spec.event_datetime_column,
            end_date_field=(
                spec.event_end_date_column
                if isinstance(end_date_field, EllipsisType)
                else end_date_field
            ),
            end_datetime_field=(
                spec.event_end_datetime_column
                if isinstance(end_datetime_field, EllipsisType)
                else end_datetime_field
            ),
            value_fields=value_fields,
        )


def _as_datetime(d: date | datetime | None, *, end: bool = False) -> datetime | None:
    if d is None:
        return None
    if isinstance(d, datetime):
        return d
    return datetime.combine(d, time.max if end else time.min)


class ClinicalEvent:
    _mapping: EventMapping

    @property
    def event_id(self) -> int:
        """Primary key value within the mapped source table."""
        return getattr(self, self._mapping.event_id_field)

    @property
    def concept_id(self) -> int:
        return getattr(self, self._mapping.concept_field)

    @property
    def event_concept_id(self) -> int:
        """Canonical projection name for the timeline event's clinical concept."""
        return self.concept_id

    @property
    def event_source_table(self) -> str:
        """OMOP source table that scopes ``event_id``."""
        return self._mapping.event_source_table

    @property
    def event_field_concept_id(self) -> int:
        """OMOP Field concept identifying the source event ID column."""
        return self._mapping.event_field_concept_id

    @property
    def event_date(self) -> date:
        """Date component used by canonical event projections."""
        value = getattr(self, self._mapping.start_date_field)
        return value.date() if isinstance(value, datetime) else value

    @property
    def event_datetime(self) -> datetime | None:
        """Source datetime when the event table carries one, otherwise ``None``."""
        field = self._mapping.start_datetime_field
        return getattr(self, field) if field else None

    def event_value(self) -> EventValue:

        fields = self._mapping.value_fields or []

        for field in fields:
            value = getattr(self, field, None)
            if value is None:
                continue

            if (
                "concept" in field.lower()
                and "number" not in field.lower()
                and isinstance(value, int)
                and value != 0
            ):
                return EventValue(type="concept", value=value)

            # OMOP quantity fields are numeric even though their names do not
            # contain ``number``. Keep the mapping semantic here so callers do
            # not need table-specific special cases when serialising timelines.
            if ("number" in field.lower() or field.lower() == "quantity") and isinstance(
                value, (int, float)
            ):
                return EventValue(type="numeric", value=value)

            if "string" in field.lower() and isinstance(value, str) and value.strip():
                return EventValue(type="string", value=value)

        return EventValue(type="none", value=None)

    @property
    def event_time(self) -> EventTime:
        m = self._mapping
        start = None
        if m.start_datetime_field:
            start = getattr(self, m.start_datetime_field)
        if start is None:
            start = _as_datetime(getattr(self, m.start_date_field), end=False)
        if start is None:
            raise ValueError(f"{self.__class__.__name__}: could not resolve event start time")
        end = None
        if m.end_datetime_field:
            end = getattr(self, m.end_datetime_field)
        if end is None and m.end_date_field:
            end = _as_datetime(getattr(self, m.end_date_field), end=True)
        if end is not None and end <= start:
            end = None
        return EventTime(start=start, end=end)

    def event_metadata(self) -> Mapping[str, Any]:
        return {}

    def __repr__(self) -> str:
        # The ORM event subclasses provide the row fields described by the
        # protocol; the base class keeps that relationship structural so it
        # does not need to inherit from a mapped row class.
        event = cast(ClinicalEventProtocol, self)
        et = event.event_time
        ev = event.event_value()

        # time string
        if et.end is None:
            time_str = et.start.isoformat()
        else:
            time_str = f"{et.start.isoformat()} → {et.end.isoformat()}"

        # value string
        if ev.type == "numeric":
            value_str = f"{ev.value}"
        elif ev.type == "concept":
            value_str = f"concept:{ev.value}"
        elif ev.type == "string":
            value_str = f"'{ev.value}'"
        else:
            value_str = "∅"

        return (
            f"<{event.__class__.__name__} "
            f"person={event.person_id} "
            f"concept={event.concept_id} "
            f"time={time_str} "
            f"value={value_str}>"
        )

    def to_dict(
        self,
        *,
        include_nulls: bool = False,
        only: set[str] | None = None,
        exclude: set[str] | None = None,
    ) -> dict[str, Any]:
        event = cast(ClinicalEventProtocol, self)
        et = event.event_time
        ev = event.event_value()

        data = {
            "person_id": event.person_id,
            "event_id": event.event_id,
            "event_source_table": event.event_source_table,
            "event_field_concept_id": event.event_field_concept_id,
            "event_concept_id": event.concept_id,
            "event_start": et.start.isoformat(),
            "event_end": et.end.isoformat() if et.end else None,
            "value": {
                "type": ev.type,
                "value": ev.value,
            },
            "metadata": dict(event.event_metadata() or {}),
        }
        # Fields other than `event_end` are never null, and `event_end` being
        # None is itself meaningful (a point rather than an interval event),
        # so `include_nulls` has no bearing on this fixed-shape dict. It is
        # accepted only to satisfy SerialisableTableInterface's signature.
        if only is not None:
            data = {k: v for k, v in data.items() if k in only}
        if exclude is not None:
            data = {k: v for k, v in data.items() if k not in exclude}
        return data

    def to_json(self, **kwargs: Unpack[ToDictKwargs]) -> str:
        return json.dumps(self.to_dict(**kwargs), ensure_ascii=False)


class Condition_Event(ClinicalEvent, Condition_Occurrence):
    _mapping = EventMapping.from_model(Condition_Occurrence)


class Measurement_Event(ClinicalEvent, Measurement):
    # Measurement's ModifierSourceMixin carries __abstract__ = True; without
    # redeclaring these, SQLAlchemy silently builds a second, unlinked Table
    # object for a subclass that doesn't otherwise declare its own table.
    __tablename__ = "measurement"
    __table_args__ = ({"schema": Role.PRIMARY.value},)

    _mapping = EventMapping.from_model(
        Measurement,
        value_fields=[
            "value_as_concept_id",
            "value_as_number",
        ],
    )

    def event_metadata(self) -> dict[str, int | None]:
        metadata = {"unit_concept_id": self.unit_concept_id}
        return metadata


class Drug_Exposure_Event(ClinicalEvent, Drug_Exposure):
    _mapping = EventMapping.from_model(
        Drug_Exposure,
        value_fields=["quantity"],
    )

    def event_metadata(self) -> Mapping[str, Any]:
        metadata = {
            "route_source_value": self.route_source_value,
            "dose_unit_source_value": self.dose_unit_source_value,
        }
        return metadata


class Observation_Event(ClinicalEvent, Observation):
    # Observation's ModifierSourceMixin carries __abstract__ = True; without
    # redeclaring these, SQLAlchemy silently builds a second, unlinked Table
    # object for a subclass that doesn't otherwise declare its own table.
    __tablename__ = "observation"
    __table_args__ = ({"schema": Role.PRIMARY.value},)

    _mapping = EventMapping.from_model(
        Observation,
        value_fields=["value_as_concept_id", "value_as_number", "value_as_string"],
    )


class Person_Timeline(Person):
    __allow_unmapped__ = True

    EVENT_TABLES = (
        Measurement_Event,
        Condition_Event,
        Drug_Exposure_Event,
        Observation_Event,
    )
    _loaded_events: list[ClinicalEvent] | None = None

    @classmethod
    def load_cohort(cls, session: Session, person_ids: Iterable[int]) -> list["Person_Timeline"]:
        """Load the timelines of many people with their events in one pass.

        Runs one query for the people, then :meth:`load_events` for their
        events: one query per event table, however many people are requested.

        Parameters
        ----------
        session : sqlalchemy.orm.Session
            Session to load through.
        person_ids : collections.abc.Iterable[int]
            People to load. Duplicates are ignored and ids without a person
            row are skipped.

        Returns
        -------
        list[Person_Timeline]
            One timeline per found person, in the order of ``person_ids``.
        """
        ids = list(dict.fromkeys(person_ids))
        if not ids:
            return []

        found = session.execute(select(cls).where(in_values(cls.person_id, ids))).scalars()
        people = {person.person_id: person for person in found}
        return cls.load_events(session, [people[i] for i in ids if i in people])

    @classmethod
    def load_events(
        cls, session: Session, timelines: Iterable["Person_Timeline"]
    ) -> list["Person_Timeline"]:
        """Load the events of timelines already in hand, one query per event table.

        The timelines keep their events, so ``events`` and ``timeline`` run no
        further queries.

        Parameters
        ----------
        session : sqlalchemy.orm.Session
            Session to load the events through.
        timelines : collections.abc.Iterable[Person_Timeline]
            Persistent timelines to fill. A person given more than once is
            filled once. Expired timelines are not refreshed.

        Returns
        -------
        list[Person_Timeline]
            The distinct timelines, in the order given.

        Raises
        ------
        ValueError
            If a timeline has no database identity yet.
        """
        people: dict[int, Person_Timeline] = {}
        for timeline in timelines:
            identity = inspect(timeline).identity
            if identity is None:
                raise ValueError("load_events needs timelines that are persistent in a session")
            people.setdefault(identity[0], timeline)
        if not people:
            return []

        loaded: dict[int, list[ClinicalEvent]] = {person_id: [] for person_id in people}
        for EventCls in cls.EVENT_TABLES:
            stmt = select(EventCls).where(in_values(EventCls.person_id, loaded))
            for event in session.execute(stmt).scalars():
                loaded[event.person_id].append(event)

        for person_id, events in loaded.items():
            people[person_id]._loaded_events = events
        return list(people.values())

    @property
    def events(self) -> list[ClinicalEvent]:
        """Events of every table in ``EVENT_TABLES``, grouped by table.

        Read from the session on each access, unless the timeline came from
        :meth:`load_cohort` or :meth:`load_events`, which keep the events they loaded.
        """
        if self._loaded_events is not None:
            return list(self._loaded_events)

        session = object_session(self)
        if session is None:
            return []

        events: list[ClinicalEvent] = []

        for EventCls in self.EVENT_TABLES:
            stmt = select(EventCls).where(EventCls.person_id == self.person_id)
            events.extend(session.execute(stmt).scalars())

        return events

    @property
    def timeline(self) -> list[ClinicalEvent]:
        return sorted(
            self.events,
            key=lambda e: e.event_time.start,
        )

    def to_json(self) -> list[str]:  # ty: ignore[invalid-method-override]
        """Return one JSON string per event, in timeline order.

        The return type differs from the single-string ``to_json`` of the serialisable
        table interface this class inherits.
        """
        return [e.to_json() for e in self.timeline]

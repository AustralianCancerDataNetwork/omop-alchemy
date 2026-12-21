from __future__ import annotations

from collections.abc import Sequence

from sqlalchemy import select
from sqlalchemy.orm import object_session

from omop_alchemy.cdm.model import Drug_Exposure
from omop_alchemy.statements import in_values


def _episode_date_bounds(episode):
    """Return the closed fallback window used only by opt-in recovery."""
    start = episode.episode_start_date
    end = episode.episode_end_date or start
    return start, end


def resolve_drug_exposure_series(
    episode,
    concept_ids: Sequence[int] | None = None,
    *,
    include_window: bool = False,
) -> list[Drug_Exposure]:
    """
    Resolve drug exposures linked to an episode.

    Explicit ``Episode_Event`` links are always honoured. A bounded episode-date
    fallback can be enabled by callers that have a meaningful concept set and
    want to recover unlinked rows. The default stays explicit-only to avoid
    accidentally attributing unrelated same-person medications to a drug
    episode.
    """
    concept_id_set = set(concept_ids) if concept_ids is not None else None
    seen_ids: set[int] = set()
    exposures: list[Drug_Exposure] = []

    # Explicit Episode_Event links are authoritative. They remain usable
    # without a session and are not replaced by a broader date-based guess.
    for event in episode.events:
        if not isinstance(event, Drug_Exposure):
            continue
        if concept_id_set is not None and event.drug_concept_id not in concept_id_set:
            continue
        exposures.append(event)
        seen_ids.add(event.drug_exposure_id)

    session = object_session(episode)
    if include_window and session is not None:
        # Date fallback is deliberately opt-in because same-person, same-date
        # exposure is not sufficient evidence of episode membership. The ID
        # set prevents an explicitly linked row from being returned twice.
        start, end = _episode_date_bounds(episode)
        stmt = select(Drug_Exposure).where(
            Drug_Exposure.person_id == episode.person_id,
            Drug_Exposure.drug_exposure_start_date.between(start, end),
        )
        if concept_id_set is not None:
            stmt = stmt.where(in_values(Drug_Exposure.drug_concept_id, concept_id_set))

        for row in session.execute(stmt).scalars():
            if row.drug_exposure_id in seen_ids:
                continue
            exposures.append(row)
            seen_ids.add(row.drug_exposure_id)

    exposures.sort(key=lambda e: e.drug_exposure_start_date)
    return exposures

"""omop-semantics' ``VocabularyOracle``, answered from the CDM vocabulary tables.

omop-semantics projection asks six vocabulary questions and holds no vocabulary
of its own. This answers them with the omop-alchemy models, so projection runs
against any OMOP database with nothing else installed. The rules for each answer
are on ``omop_semantics.projection.VocabularyOracle``; the tests run
``check_vocabulary_oracle`` against this class.

omop-semantics is only needed for ``closed_answer_concept_ids``' deferred value
and for type checking; the class itself imports nothing from it until then.
"""

from __future__ import annotations

from collections.abc import Callable, Generator
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any

import sqlalchemy as sa
import sqlalchemy.exc as sa_exc
import sqlalchemy.orm as so

from omop_alchemy.cdm.model.vocabulary import (
    Concept,
    Concept_Ancestor,
    Concept_Relationship,
    Domain,
    Relationship,
)

if TYPE_CHECKING:
    from omop_semantics.projection import ClosedAnswerList

__all__ = ["AlchemyVocabularyOracle"]

HAS_ANSWER = "Has Answer"


class AlchemyVocabularyOracle:
    """Answer omop-semantics projection's vocabulary questions from a CDM session.

    *sessions* is a session factory (``sessionmaker``, or any callable returning
    a new ``Session``), used once per question and closed after it, or a
    ``Session`` the caller owns, which is used as it is and never closed.
    Vocabulary tables are read through the session's bind for ``Concept``, so a
    session that binds the vocabulary to its own engine works.

    The answers are not cached here: omop-semantics' ``ShapeRuntime`` caches
    every oracle answer itself.
    """

    def __init__(self, sessions: so.Session | Callable[[], so.Session]) -> None:
        self._sessions = sessions

    @contextmanager
    def _session(self) -> Generator[so.Session]:
        if isinstance(self._sessions, so.Session):
            yield self._sessions
            return
        with self._sessions() as session:
            yield session

    def _scalar(self, statement: sa.Select[Any]) -> Any:
        with self._session() as session:
            return session.execute(statement).scalar()

    def is_descendant(self, concept_id: int, ancestor_id: int) -> bool:
        """A ``concept_ancestor`` row with this ancestor and descendant, self rows included."""
        return bool(
            self._scalar(
                sa.select(
                    sa.exists().where(
                        Concept_Ancestor.ancestor_concept_id == ancestor_id,
                        Concept_Ancestor.descendant_concept_id == concept_id,
                    )
                )
            )
        )

    def is_standard(self, concept_id: int) -> bool:
        """``standard_concept = 'S'`` and valid."""
        return bool(
            self._scalar(
                sa.select(
                    sa.exists().where(
                        Concept.concept_id == concept_id,
                        Concept.is_standard_expr(),
                        Concept.is_valid_expr(),
                    )
                )
            )
        )

    def domain_of(self, concept_id: int) -> str | None:
        """The concept's ``domain_id``; None if unknown or invalid."""
        return self._scalar(
            sa.select(Concept.domain_id).where(
                Concept.concept_id == concept_id, Concept.is_valid_expr()
            )
        )

    def reverse_relationship_concept_id(self, concept_id: int) -> int | None:
        """The reverse relationship's concept ID; None if not a relationship concept."""
        reverse = so.aliased(Relationship)
        return self._scalar(
            sa.select(reverse.relationship_concept_id)
            .select_from(Relationship)
            .join(reverse, Relationship.reverse_relationship_id == reverse.relationship_id)
            .where(Relationship.relationship_concept_id == concept_id)
            .limit(1)
        )

    def domain_concept_id(self, domain_id: str) -> int | None:
        """The domain's ``domain_concept_id``; None if there is no such domain."""
        return self._scalar(
            sa.select(Domain.domain_concept_id).where(Domain.domain_id == domain_id)
        )

    def closed_answer_concept_ids(self, question_concept_id: int) -> ClosedAnswerList:
        """Targets of valid ``Has Answer`` rows; None if none; deferred if unreadable."""
        statement = sa.select(Concept_Relationship.concept_id_2).where(
            Concept_Relationship.concept_id_1 == question_concept_id,
            Concept_Relationship.relationship_id == HAS_ANSWER,
            Concept_Relationship.is_valid_expr(),
        )
        try:
            with self._session() as session:
                answers = frozenset(session.execute(statement).scalars())
        except sa_exc.SQLAlchemyError:
            from omop_semantics.projection import CheckStatus

            return CheckStatus.deferred
        return answers or None

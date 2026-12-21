from datetime import date

import sqlalchemy as sa
import sqlalchemy.orm as so
from oa_configurator import Role
from orm_loader.helpers import Base

from omop_alchemy.cdm.base import (
    CDMTableBase,
    IndexTier,
    ReferenceTable,
    cdm_table,
    merge_table_args,
    omop_index,
    role_fk,
)
from omop_alchemy.cdm.model.flags import InvalidReasonMixin


@cdm_table
class Concept_Relationship(ReferenceTable, CDMTableBase, InvalidReasonMixin, Base):
    __tablename__ = "concept_relationship"
    __table_args__ = merge_table_args(
        {"schema": Role.VOCAB.value},
        omop_index(__tablename__, "concept_id_1", cluster=True),
        omop_index(__tablename__, "concept_id_2"),
        omop_index(__tablename__, "relationship_id"),
        omop_index(
            __tablename__,
            "concept_id_1",
            "relationship_id",
            tier=IndexTier.OPTIONAL,
            purpose="Lookups from a source concept by relationship, such as roots by Is a edges.",
        ),
        omop_index(
            __tablename__,
            "concept_id_2",
            "relationship_id",
            tier=IndexTier.OPTIONAL,
            purpose="Walks down a relationship from the target concept, such as descendants by Is a.",
        ),
    )
    concept_id_1: so.Mapped[int] = so.mapped_column(
        sa.ForeignKey(role_fk(Role.VOCAB, "concept.concept_id")), primary_key=True
    )
    concept_id_2: so.Mapped[int] = so.mapped_column(
        sa.ForeignKey(role_fk(Role.VOCAB, "concept.concept_id")), primary_key=True
    )
    relationship_id: so.Mapped[str] = so.mapped_column(
        sa.ForeignKey(role_fk(Role.VOCAB, "relationship.relationship_id")), primary_key=True
    )
    valid_start_date: so.Mapped[date] = so.mapped_column(nullable=False)
    valid_end_date: so.Mapped[date] = so.mapped_column(nullable=False)

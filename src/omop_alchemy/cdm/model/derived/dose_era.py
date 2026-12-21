from datetime import date

import sqlalchemy as sa
import sqlalchemy.orm as so
from oa_configurator import Role
from orm_loader.helpers import Base

from omop_alchemy.cdm.base import (
    CDMTableBase,
    cdm_table,
    merge_table_args,
    omop_index,
    required_concept_fk,
    role_fk,
)


@cdm_table
class Dose_Era(CDMTableBase, Base):
    __tablename__ = "dose_era"
    __table_args__ = merge_table_args(
        {"schema": Role.PRIMARY.value},
        omop_index(__tablename__, "person_id", cluster=True),
        omop_index(__tablename__, "drug_concept_id"),
        omop_index(__tablename__, "unit_concept_id"),
    )

    dose_era_id: so.Mapped[int] = so.mapped_column(primary_key=True, autoincrement=False)
    person_id: so.Mapped[int] = so.mapped_column(
        sa.ForeignKey(role_fk(Role.PRIMARY, "person.person_id")), nullable=False
    )
    drug_concept_id: so.Mapped[int] = required_concept_fk()
    unit_concept_id: so.Mapped[int] = required_concept_fk()
    dose_value: so.Mapped[float] = so.mapped_column(nullable=False)
    dose_era_start_date: so.Mapped[date] = so.mapped_column(nullable=False)
    dose_era_end_date: so.Mapped[date] = so.mapped_column(nullable=False)

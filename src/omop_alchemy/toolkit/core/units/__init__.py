"""Convert measurement values to canonical units.

Measurement rows carry whatever unit the source system recorded.  Before
values can be compared, trended, or fed into a calculation they need to
agree on a unit, and that conversion must be explicit about what it will
and will not accept.

``BodyUnitConversionRules`` converts anthropometric measurements to
kilograms and centimetres, driven by the unit concept on each row rather
than by guesswork.  ``default_body_unit_conversion_rules`` supplies the
standard rule set; ``INCH_TO_CM`` and ``LB_US_TO_KG`` are the underlying
factors where a caller needs them directly. ``RadiationDoseUnitConversionRules``
converts physical absorbed dose in gray and centigray to gray.

A reading whose unit concept is unrecognised is not converted and not
silently passed through — callers are told the value could not be
normalised, so an unconvertible unit never reaches a calculation
disguised as a valid one.
"""

from .body_units import (
    INCH_TO_CM,
    LB_US_TO_KG,
    BodySizeUnitConcepts,
    BodyUnitConversionRules,
    default_body_size_unit_concepts,
    default_body_unit_conversion_rules,
)
from .radiation_dose import (
    CGY_TO_GY,
    RadiationDoseUnitConcepts,
    RadiationDoseUnitConversionRules,
    default_radiation_dose_unit_concepts,
    default_radiation_dose_unit_conversion_rules,
)

__all__ = [
    "CGY_TO_GY",
    "INCH_TO_CM",
    "LB_US_TO_KG",
    "BodySizeUnitConcepts",
    "BodyUnitConversionRules",
    "RadiationDoseUnitConcepts",
    "RadiationDoseUnitConversionRules",
    "default_body_size_unit_concepts",
    "default_body_unit_conversion_rules",
    "default_radiation_dose_unit_concepts",
    "default_radiation_dose_unit_conversion_rules",
]

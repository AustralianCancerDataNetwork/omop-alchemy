from oa_configurator.migrations import SchemaRevisionError


class CDMValidationError(RuntimeError):
    pass


class SchemaVersionError(SchemaRevisionError, RuntimeError):
    """A CDM database records a schema revision other than the one this version expects.

    Parameters
    ----------
    message : str
        Full message, including how to resolve the mismatch.
    current : str or None
        Revision recorded in the database, or ``None`` when it records none.
    expected : str
        Revision the installed omop-alchemy expects.
    """

"""Exceptions that the CLI turns into a readable message and a non-zero exit code."""


class MdpError(Exception):
    """Base class for expected failures."""


class SchemaError(MdpError):
    """Bars do not match the storage schema."""


class ProviderError(MdpError):
    """A provider failed or broke the paging contract."""


class StateError(MdpError):
    """A checkpoint file cannot be read."""


class CsvFormatError(MdpError):
    """A CSV export cannot be interpreted without guessing."""


class ContinuousError(MdpError):
    """A continuous contract cannot be built from the available data."""


class QueryError(MdpError):
    """A query failed or its result does not fit the Bars contract."""

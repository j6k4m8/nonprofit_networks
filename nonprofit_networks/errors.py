"""Exceptions raised by nonprofit_networks."""


class NonprofitNetworksError(Exception):
    """Base class for errors this library raises on purpose."""


class FilingNotFoundError(NonprofitNetworksError, ValueError):
    """
    The IRS index lists no return for that EIN, tax period and form type.

    Permanent for a given index snapshot: asking again gives the same answer
    until the index is refreshed.
    """


class AmbiguousFilingError(NonprofitNetworksError, ValueError):
    """The request matches several tax periods; the caller has to pick one."""


class FilingUnavailableError(NonprofitNetworksError):
    """
    The IRS index lists the return but its XML could not be fetched.

    Possibly transient (network trouble, IRS outage), so worth retrying.
    """


class IndexUnavailableError(NonprofitNetworksError):
    """An IRS index file could not be downloaded, or is not an index file."""


class SourceBlockedError(NonprofitNetworksError):
    """A website refused an automated request (ProPublica's bot check)."""


__all__ = [
    "NonprofitNetworksError",
    "FilingNotFoundError",
    "AmbiguousFilingError",
    "FilingUnavailableError",
    "IndexUnavailableError",
    "SourceBlockedError",
]

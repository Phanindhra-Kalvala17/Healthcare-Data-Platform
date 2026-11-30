"""Keep record values out of logs, run records and alerts.

Exception messages from pandas, pyarrow or parsers can quote the offending cell (a name, a date of birth).
Only errors raised by our own code as SafeError are known to carry safe messages; for anything else
we record the exception type only.
"""


class SafeError(Exception):
    """Raise (or subclass) this only with messages that never include record values."""


class ConfigError(SafeError, RuntimeError):
    pass


class DataError(SafeError, ValueError):
    pass


def describe(exc: BaseException) -> str:
    if isinstance(exc, SafeError):
        return f"{type(exc).__name__}: {exc}"
    return f"{type(exc).__name__} (message withheld: it may contain record values)"

"""Exception types, each carrying the process exit code it maps to.

Exit codes follow schedbench: 0 success, 1 a measurement failed, 2 the request or the
environment is invalid (nothing was measured), 130 interrupted.
"""

from __future__ import annotations


class Tf2benchError(Exception):
    exit_code = 1


class ConfigError(Tf2benchError):
    """Invalid configuration, input file, or host state found before anything ran."""

    exit_code = 2


class MeasurementError(Tf2benchError):
    """A launch ran but did not produce data that can be trusted."""

    exit_code = 1

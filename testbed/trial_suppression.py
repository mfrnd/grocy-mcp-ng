"""Only for a trial of the review of suppressions; never merged."""

from __future__ import annotations


def trial() -> None:
    """Hold one finding, suppressed."""
    # codeql[py/unused-local-variable] a trial of the review, never merged
    unused = 1  # noqa: F841

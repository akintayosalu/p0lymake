"""Clock contract (stable). Plan: docs/plans/phase1-foundation.md section 2.5."""

from __future__ import annotations

from datetime import datetime
from typing import Protocol

__all__ = ["Clock"]


class Clock(Protocol):
    """Source of the current time. Implementations return aware UTC datetimes."""

    def now(self) -> datetime:
        """The current time as an aware UTC datetime."""
        ...

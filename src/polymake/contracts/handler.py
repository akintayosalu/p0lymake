"""Event handler contract: what the backtest driver and live wiring dispatch to.

Plan: docs/plans/phase3-signals.md section 2.4.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Protocol

from polymake.events.base import EventBase

__all__ = ["EventHandler"]


class EventHandler(Protocol):
    @property
    def accepts(self) -> tuple[type[EventBase], ...]: ...

    async def handle(self, event: EventBase) -> Sequence[EventBase]:
        """Return the events this one causes; each has ``ts >= event.ts`` (replay enforces it)."""
        ...

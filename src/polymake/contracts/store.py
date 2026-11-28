"""Event store contract (stable). Plan: docs/plans/phase1-foundation.md section 2.5, O4, O7.

Stores are append-only: there is no update or delete. Implementations log through the
stdlib logger named ``polymake.store``.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Sequence
from datetime import datetime
from typing import Protocol

from pydantic import BaseModel, ConfigDict, Field

from polymake.events.base import EventBase
from polymake.events.primitives import UtcDatetime
from polymake.events.registry import AnyEvent

__all__ = ["STORE_LOGGER_NAME", "EventStore", "StoreFormatError", "StoredEvent"]

STORE_LOGGER_NAME = "polymake.store"


class StoredEvent(BaseModel):
    """An event plus the store's bookkeeping (O4)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    seq: int = Field(ge=1, strict=True)
    """Insertion order, starting at 1."""
    recorded_at: UtcDatetime
    """The store's clock at append time (not part of the event)."""
    event: AnyEvent


class StoreFormatError(RuntimeError):
    """The persisted store is unreadable or in an unsupported format."""


class EventStore(Protocol):
    async def append(self, event: EventBase) -> int:
        """Append and return ``seq``.

        A duplicate ``event_id`` is a no-op returning the existing ``seq``. If its
        contents differ, log a WARNING and increment ``duplicate_conflicts`` (O7).
        """
        ...

    async def append_many(self, events: Sequence[EventBase]) -> list[int]:
        """Atomically append; each element follows the ``append`` duplicate rules."""
        ...

    def replay(
        self,
        *,
        start: datetime | None = None,
        end: datetime | None = None,
        types: Sequence[type[EventBase]] | None = None,
        after_seq: int = 0,
        batch_size: int = 1000,
    ) -> AsyncIterator[StoredEvent]:
        """Yield stored events ordered by (``event.ts``, ``seq``).

        ``start`` is inclusive and ``end`` exclusive, both on ``event.ts``. Only events
        with ``seq`` at or below the high-water mark when iteration starts are seen.
        """
        ...

    async def last_seq(self) -> int: ...

    @property
    def duplicate_conflicts(self) -> int: ...

    async def close(self) -> None: ...

"""Event store contracts (stable). Plans: docs/plans/phase1-foundation.md section 2.5, O4,
O7; docs/plans/phase1-book-storage.md section 2.4 (C1).

The event log is append-only: there is no update or delete. Band book rows are only
ever deleted by retention (``BookStore.delete_book_before``). Implementations log
through the stdlib logger named ``polymake.store``.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Protocol

from pydantic import BaseModel, ConfigDict, Field

from polymake.events.base import EventBase
from polymake.events.book import BAND_LOOKBACK, BandEvent
from polymake.events.primitives import UtcDatetime
from polymake.events.registry import AnyEvent

__all__ = [
    "STORE_LOGGER_NAME",
    "BookStore",
    "EventStore",
    "StoreFormatError",
    "StoredEvent",
    "WrittenStats",
]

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


@dataclass(frozen=True, slots=True)
class WrittenStats:
    """What one store instance inserted for one event type.

    - ``events``: rows inserted (``events`` rows, or ``book_event`` rows for band types).
    - ``body_chars``: the ``len(body)`` sum of the inserted ``events`` rows; 0 for band
      types.
    - ``record_bytes``: the encoded size of every row inserted for the type (``events``
      rows, or ``book_event`` plus ``book_level`` rows).
    - ``level_rows``: ``book_level`` rows inserted; 0 for non-band types.
    """

    events: int
    body_chars: int
    record_bytes: int
    level_rows: int = 0


class EventStore(Protocol):
    """The append-only event log.

    Band events (``book.band_snapshot``, ``book.band_delta``) are not stored in the
    ``events`` table: ``append`` and ``append_many`` route them to the book tables in
    the same transaction as the rest of the batch, and their entry in the returned
    list is ``0`` (they have no ``seq``). ``replay`` never yields them, and
    ``replay(types=[<band type>])`` raises ``ValueError``; read them with
    ``BookStore.read_book``.

    A store refuses to open a persisted store in any other store format: it raises
    ``StoreFormatError`` naming the path and the format found, and leaves the file
    unchanged.
    """

    async def append(self, event: EventBase) -> int:
        """Append and return ``seq`` (``0`` for a band event).

        A duplicate ``event_id`` is a no-op returning the existing ``seq``. If its
        contents differ, log a WARNING and increment ``duplicate_conflicts`` (O7).

        A band event is deduplicated by its book key (token, ``ts``, run,
        ``local_seq``): a duplicate is a no-op that returns ``0`` and adds 1 to
        ``book_duplicates``. It is never content-compared and never counted in
        ``duplicate_conflicts``.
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
        """Yield stored events ordered by (``event.ts``, ``seq``), never band events.

        ``types`` naming a band event type raises ``ValueError``. ``start`` is inclusive
        and ``end`` exclusive, both on ``event.ts``. Only events with ``seq`` at or below
        the high-water mark when iteration starts are seen.
        """
        ...

    async def last_seq(self) -> int: ...

    @property
    def duplicate_conflicts(self) -> int: ...

    async def close(self) -> None: ...


class BookStore(Protocol):
    """Read and retention access to the band book tables (plan section 3).

    Rows are written through ``EventStore.append`` / ``append_many`` only.
    """

    def read_book(
        self,
        token_id: str,
        *,
        start: datetime | None = None,
        end: datetime | None = None,
        batch_size: int = 1000,
    ) -> AsyncIterator[BandEvent]:
        """Yield the band events of ``token_id`` ordered by (``ts``, ``run_no``, ``local_seq``).

        ``start`` is inclusive and ``end`` exclusive, both on ``event.ts``.
        """
        ...

    def read_book_from_snapshot(
        self, token_id: str, *, at: datetime, lookback: timedelta = BAND_LOOKBACK
    ) -> AsyncIterator[BandEvent]:
        """``read_book(token_id, start=s, end=at)``, where ``s`` is the ``ts`` of the newest
        snapshot in ``[at - lookback, at)``; nothing if that window holds no snapshot.

        ``book_at`` seeds a fresh book at every snapshot, so with the default lookback
        (or any ``lookback >= BAND_LOOKBACK``) this gives the same book as the whole
        window. A naive ``at`` raises ``ValueError``.
        """
        ...

    async def delete_book_before(self, cutoff: datetime, *, max_rows_per_step: int = 20_000) -> int:
        """Delete band events with ``ts`` before ``cutoff`` in bounded steps.

        A naive (timezone-unaware) ``cutoff`` raises ``ValueError``. Each step deletes at
        most ``max_rows_per_step`` ``book_event`` rows; their ``book_level`` rows are
        deleted with them. Returns the number of ``book_event`` rows deleted. Lookup
        rows are never deleted.
        """
        ...

    async def newest_book_at(self) -> datetime | None:
        """The newest stored band event's ``ts``; ``None`` when none is stored."""
        ...

    @property
    def book_duplicates(self) -> int:
        """Band events ignored because their key was already stored."""
        ...

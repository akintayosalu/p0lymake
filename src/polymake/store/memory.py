"""In-memory ``EventStore`` for tests and backtests (plan S13, O4, O7)."""

from __future__ import annotations

from collections.abc import AsyncIterator, Sequence
from datetime import datetime
from typing import cast
from uuid import UUID

from polymake.contracts.clock import Clock
from polymake.contracts.store import StoredEvent
from polymake.events.base import EventBase
from polymake.events.registry import AnyEvent, dump_event, event_type_of
from polymake.store._common import (
    check_batch_size,
    check_registered,
    log_conflict,
    type_names,
    utc_bound,
)

__all__ = ["MemoryEventStore"]


class MemoryEventStore:
    """Append-only, process-local store. ``recorded_at`` comes from the injected clock."""

    def __init__(self, clock: Clock) -> None:
        self._clock = clock
        self._rows: list[StoredEvent] = []
        self._bodies: list[str] = []
        self._by_id: dict[UUID, int] = {}
        self._conflicts = 0
        self._closed = False

    @property
    def duplicate_conflicts(self) -> int:
        return self._conflicts

    def _check_open(self) -> None:
        if self._closed:
            raise RuntimeError("MemoryEventStore is closed")

    async def append(self, event: EventBase) -> int:
        (seq,) = await self.append_many([event])
        return seq

    async def append_many(self, events: Sequence[EventBase]) -> list[int]:
        self._check_open()
        batch = list(events)
        check_registered(batch)
        # Stage everything first so a failure leaves the store unchanged (atomic).
        new_rows: list[StoredEvent] = []
        new_bodies: list[str] = []
        staged_ids: dict[UUID, int] = {}
        conflicts: list[tuple[UUID, int]] = []
        seqs: list[int] = []
        next_seq = len(self._rows) + 1
        for event in batch:
            body = dump_event(event)
            existing = self._by_id.get(event.event_id)
            if existing is None:
                existing = staged_ids.get(event.event_id)
            if existing is not None:
                stored_body = (
                    self._bodies[existing - 1]
                    if existing <= len(self._bodies)
                    else new_bodies[existing - len(self._bodies) - 1]
                )
                if stored_body != body:
                    conflicts.append((event.event_id, existing))
                seqs.append(existing)
                continue
            seq = next_seq
            next_seq += 1
            new_rows.append(
                StoredEvent(seq=seq, recorded_at=self._clock.now(), event=cast("AnyEvent", event))
            )
            new_bodies.append(body)
            staged_ids[event.event_id] = seq
            seqs.append(seq)
        self._rows.extend(new_rows)
        self._bodies.extend(new_bodies)
        self._by_id.update(staged_ids)
        for event_id, seq in conflicts:
            self._conflicts += 1
            log_conflict(event_id, seq)
        return seqs

    def replay(
        self,
        *,
        start: datetime | None = None,
        end: datetime | None = None,
        types: Sequence[type[EventBase]] | None = None,
        after_seq: int = 0,
        batch_size: int = 1000,
    ) -> AsyncIterator[StoredEvent]:
        self._check_open()
        start = utc_bound(start, "start")
        end = utc_bound(end, "end")
        check_batch_size(batch_size)
        names = type_names(types)
        return self._replay(start=start, end=end, names=names, after_seq=after_seq)

    async def _replay(
        self,
        *,
        start: datetime | None,
        end: datetime | None,
        names: frozenset[str] | None,
        after_seq: int,
    ) -> AsyncIterator[StoredEvent]:
        # Snapshot when iteration starts (matching SQLite): rows appended after the
        # first ``__anext__`` are not seen.
        snapshot = [
            row
            for row in self._rows
            if row.seq > after_seq
            and (start is None or row.event.ts >= start)
            and (end is None or row.event.ts < end)
            and (names is None or event_type_of(type(row.event)) in names)
        ]
        snapshot.sort(key=lambda row: (row.event.ts, row.seq))
        for row in snapshot:
            yield row

    async def last_seq(self) -> int:
        return len(self._rows)

    async def close(self) -> None:
        self._closed = True

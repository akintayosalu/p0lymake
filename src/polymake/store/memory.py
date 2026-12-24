"""In-memory ``EventStore`` for tests and backtests (plan S13, O4, O7; plan
phase1-book-storage section 2.4, T2).

Band events (``book.band_snapshot``, ``book.band_delta``) are kept apart from the
event log, as the SQLite store keeps them in its book tables: they get ``seq`` ``0``,
consume no ``seq`` and no ``recorded_at`` clock reading, are never replayed, and are
deduplicated by their book key (token, ``ts``, run, ``local_seq``) without any content
comparison. Runs are numbered in the order this store first sees them, like SQLite's
``run_no``, and ``read_book`` orders by (``ts``, run number, ``local_seq``).
``delete_book_before`` removes band events in bounded steps, yielding to the event loop
between steps as the SQLite store does (plan T3).
"""

from __future__ import annotations

import asyncio
from bisect import bisect_left, bisect_right, insort
from collections.abc import AsyncIterator, Sequence
from datetime import datetime, timedelta
from typing import cast
from uuid import UUID

from polymake.contracts.clock import Clock
from polymake.contracts.store import StoredEvent
from polymake.events.base import EventBase
from polymake.events.book import BAND_LOOKBACK, BandDelta, BandEvent, BandSnapshot
from polymake.events.registry import AnyEvent, dump_event, event_type_of
from polymake.store._book import reject_band_types
from polymake.store._common import (
    I64_MIN,
    check_batch_size,
    check_max_rows_per_step,
    check_registered,
    log_conflict,
    logger,
    retention_cutoff_us,
    to_us,
    type_names,
    utc_aware,
    utc_bound,
)

_BookKey = tuple[int, int, int]
"""(ts_us, run number, local_seq) of a band event within its token."""


class _TokenBook:
    """The band events of one token, by book key, with the keys kept sorted."""

    def __init__(self) -> None:
        self.keys: list[_BookKey] = []
        self.events: dict[_BookKey, BandEvent] = {}

    def add(self, key: _BookKey, event: BandEvent) -> None:
        insort(self.keys, key)
        self.events[key] = event

    def newest_snapshot_us(self, start_us: int, end_us: int) -> int | None:
        i = bisect_left(self.keys, (end_us, 0, 0)) - 1
        while i >= 0 and self.keys[i][0] >= start_us:
            if isinstance(self.events[self.keys[i]], BandSnapshot):
                return self.keys[i][0]
            i -= 1
        return None

    def delete_before(self, cutoff_us: int, limit: int) -> int:
        """Delete up to ``limit`` of the oldest events with ``ts_us < cutoff_us``."""
        # Every run number and local_seq is >= 1, so this is the count of ts_us < cutoff_us.
        n = min(bisect_left(self.keys, (cutoff_us, 0, 0)), limit)
        for key in self.keys[:n]:
            del self.events[key]
        del self.keys[:n]
        return n


__all__ = ["MemoryEventStore"]


class MemoryEventStore:
    """Append-only, process-local store. ``recorded_at`` comes from the injected clock."""

    def __init__(self, clock: Clock) -> None:
        self._clock = clock
        self._rows: list[StoredEvent] = []
        self._bodies: list[str] = []
        self._by_id: dict[UUID, int] = {}
        self._conflicts = 0
        self._books: dict[str, _TokenBook] = {}
        self._run_nos: dict[UUID, int] = {}
        self._book_duplicates = 0
        self._closed = False

    @property
    def duplicate_conflicts(self) -> int:
        return self._conflicts

    @property
    def book_duplicates(self) -> int:
        """Band events ignored because their book key was already stored."""
        return self._book_duplicates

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
        new_runs: dict[UUID, int] = {}
        new_band: dict[tuple[str, _BookKey], BandEvent] = {}
        book_duplicates = 0
        for event in batch:
            if isinstance(event, BandSnapshot | BandDelta):
                key = self._book_key(event, new_runs)
                if self._has_band(key) or key in new_band:
                    book_duplicates += 1
                else:
                    new_band[key] = event
                seqs.append(0)
                continue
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
        self._run_nos.update(new_runs)
        for (token_id, key), band in new_band.items():
            self._books.setdefault(token_id, _TokenBook()).add(key, band)
        self._book_duplicates += book_duplicates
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
        reject_band_types(names)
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

    def _book_key(self, event: BandEvent, new_runs: dict[UUID, int]) -> tuple[str, _BookKey]:
        """(token, book key); a run seen for the first time is numbered in ``new_runs``."""
        p = event.payload
        run_no = self._run_nos.get(p.run_id)
        if run_no is None:
            run_no = new_runs.setdefault(p.run_id, len(self._run_nos) + len(new_runs) + 1)
        return p.token_id, (to_us(event.ts), run_no, p.local_seq)

    def _has_band(self, key: tuple[str, _BookKey]) -> bool:
        book = self._books.get(key[0])
        return book is not None and key[1] in book.events

    def read_book(
        self,
        token_id: str,
        *,
        start: datetime | None = None,
        end: datetime | None = None,
        batch_size: int = 1000,
    ) -> AsyncIterator[BandEvent]:
        """Yield the band events of ``token_id`` ordered by (``ts``, run number, ``local_seq``).

        ``start`` is inclusive and ``end`` exclusive (aware datetimes only). Pages of
        ``batch_size`` follow a key cursor, as in the SQLite store, so events appended
        during iteration after the cursor are seen. An unknown token yields nothing.
        """
        self._check_open()
        start = utc_bound(start, "start")
        end = utc_bound(end, "end")
        check_batch_size(batch_size)
        return self._read_book(
            token_id,
            start_us=None if start is None else to_us(start),
            end_us=None if end is None else to_us(end),
            batch_size=batch_size,
        )

    async def _read_book(
        self, token_id: str, *, start_us: int | None, end_us: int | None, batch_size: int
    ) -> AsyncIterator[BandEvent]:
        # Every run number and local_seq is >= 1, so this cursor is "ts_us >= start_us".
        cursor: _BookKey = (I64_MIN if start_us is None else start_us, 0, 0)
        while True:
            self._check_open()
            book = self._books.get(token_id)
            if book is None:
                return
            at = bisect_right(book.keys, cursor)
            page = [
                key for key in book.keys[at : at + batch_size] if end_us is None or key[0] < end_us
            ]
            for key in page:
                cursor = key
                yield book.events[key]
            if len(page) < batch_size:
                return

    def read_book_from_snapshot(
        self, token_id: str, *, at: datetime, lookback: timedelta = BAND_LOOKBACK
    ) -> AsyncIterator[BandEvent]:
        """Band events in ``[s, at)``, ``s`` the ``ts`` of the newest snapshot in
        ``[at - lookback, at)``; nothing without one. An unknown token yields nothing."""
        self._check_open()
        end = utc_aware(at, "at")
        return self._read_book_from_snapshot(
            token_id, start_us=to_us(end - lookback), end_us=to_us(end)
        )

    async def _read_book_from_snapshot(
        self, token_id: str, *, start_us: int, end_us: int
    ) -> AsyncIterator[BandEvent]:
        book = self._books.get(token_id)
        snapshot_us = None if book is None else book.newest_snapshot_us(start_us, end_us)
        if snapshot_us is None:
            return
        async for event in self._read_book(
            token_id, start_us=snapshot_us, end_us=end_us, batch_size=1000
        ):
            yield event

    async def delete_book_before(self, cutoff: datetime, *, max_rows_per_step: int = 20_000) -> int:
        """Delete band events with ``ts`` before ``cutoff`` (exclusive) in bounded steps.

        A naive ``cutoff`` or a ``max_rows_per_step`` below 1 raises ``ValueError``
        before anything is touched. Each step deletes at most ``max_rows_per_step``
        events, walking the tokens in the order first seen, and the store yields to the
        event loop between steps. Returns the number of band events deleted. Run
        numbers are kept, and the event log is untouched.
        """
        cutoff_us = retention_cutoff_us(cutoff)
        check_max_rows_per_step(max_rows_per_step)
        self._check_open()
        total = 0
        position = 0  # index into the tokens in first-seen order
        while True:
            self._check_open()
            tokens = list(self._books.values())
            if position >= len(tokens):
                break
            deleted = 0
            while deleted < max_rows_per_step and position < len(tokens):
                budget = max_rows_per_step - deleted
                n = tokens[position].delete_before(cutoff_us, budget)
                deleted += n
                if n < budget:
                    position += 1  # this token has nothing older left
            total += deleted
            await asyncio.sleep(0)  # between steps: let appends and reads run
        for token_id in [k for k, book in self._books.items() if not book.keys]:
            del self._books[token_id]  # fully purged: later passes skip it
        logger.debug("deleted %d band events before %s", total, cutoff.isoformat())
        return total

    async def newest_book_at(self) -> datetime | None:
        self._check_open()
        newest = [b.events[b.keys[-1]].ts for b in self._books.values() if b.keys]
        return max(newest, default=None)

    async def last_seq(self) -> int:
        return len(self._rows)

    async def close(self) -> None:
        self._closed = True

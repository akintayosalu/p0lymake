"""SQLite ``EventStore`` (plan S14, S15; ADR 0001; decisions O1, O2, O4, O7).

All database work runs on one dedicated thread: a single-worker executor that owns the
only connection (O2). The database is in WAL mode, every write batch is one
transaction, and triggers make the ``events`` table append-only.

``sqlite3.connect`` and ``dump_event`` are looked up as module attributes at call time
so tests can wrap them.
"""

from __future__ import annotations

import asyncio
import sqlite3
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime
from functools import partial
from pathlib import Path
from types import MappingProxyType
from typing import Any, TypeVar, cast
from uuid import UUID

from polymake.contracts.clock import Clock
from polymake.contracts.store import StoredEvent, StoreFormatError
from polymake.events.base import EventBase
from polymake.events.registry import AnyEvent, dump_event, parse_event
from polymake.store._common import (
    check_batch_size,
    check_registered,
    from_us,
    log_conflict,
    to_us,
    type_names,
    utc_bound,
)

__all__ = ["STORE_FORMAT_VERSION", "SqliteEventStore", "WrittenStats"]

STORE_FORMAT_VERSION = "1"

_T = TypeVar("_T")

_SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS events (
        seq INTEGER PRIMARY KEY AUTOINCREMENT,
        event_id TEXT NOT NULL UNIQUE,
        type TEXT NOT NULL,
        ts_us INTEGER NOT NULL,
        recorded_at_us INTEGER NOT NULL,
        source TEXT NOT NULL,
        schema_version INTEGER NOT NULL,
        correlation_id TEXT NULL,
        causation_id TEXT NULL,
        body TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS events_ts_seq ON events (ts_us, seq)",
    "CREATE INDEX IF NOT EXISTS events_type_ts_seq ON events (type, ts_us, seq)",
    """
    CREATE TRIGGER IF NOT EXISTS events_no_update BEFORE UPDATE ON events
    BEGIN SELECT RAISE(ABORT, 'events is append-only'); END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS events_no_delete BEFORE DELETE ON events
    BEGIN SELECT RAISE(ABORT, 'events is append-only'); END
    """,
    "CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
)

_INSERT = (
    "INSERT INTO events (event_id, type, ts_us, recorded_at_us, source, schema_version,"
    " correlation_id, causation_id, body) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)"
)

_Row = tuple[int, int, str, int]
"""(seq, recorded_at_us, body, ts_us) as fetched for replay."""

_I64_MIN = -(2**63)
_I64_MAX = 2**63 - 1

_PAGE_COLUMNS = "seq, recorded_at_us, body, ts_us"

# ``+seq`` stops the planner from choosing a rowid range over the (ts_us, seq) or
# (type, ts_us, seq) index, so rows come out of the index already in replay order.
# The row-value comparison is the keyset cursor: strictly after the last row yielded.
# It also carries the start bound: the first page seeds the cursor with
# ``(start_us, 0)``, and because every seq is >= 1, ``(ts_us, seq) > (start_us, 0)`` is
# exactly ``ts_us >= start_us``. A separate ``ts_us >= ?`` term would be redundant.
_PAGE_FILTER = "+seq <= ? AND +seq > ? AND ts_us < ? AND (ts_us, seq) > (?, ?)"


def _page_sql(types_count: int) -> str:
    """The replay page query, with ``?`` placeholders (see ``_page_params``).

    ``types_count == 0`` means no type filter and reads the (ts_us, seq) index. With
    one or more types, each type gets its own ``type = ?`` arm reading the
    (type, ts_us, seq) index in order, and the arms are combined with ``UNION ALL``,
    which SQLite runs as an ordered merge, so no temporary sort b-tree is needed.

    Parameters, in order: for each arm, ``[type,] hwm, after_seq, end_us, cursor_ts_us,
    cursor_seq``; then ``limit``. The start bound travels in the cursor.
    """
    if types_count < 0:
        raise ValueError(f"types_count must be >= 0, got {types_count}")
    if types_count == 0:
        arms = [f"SELECT {_PAGE_COLUMNS} FROM events WHERE {_PAGE_FILTER}"]
    else:
        arm = f"SELECT {_PAGE_COLUMNS} FROM events WHERE type = ? AND {_PAGE_FILTER}"
        arms = [arm] * types_count
    return " UNION ALL ".join(arms) + " ORDER BY ts_us, seq LIMIT ?"


def _page_params(
    *,
    hwm: int,
    after_seq: int,
    start_us: int | None,
    end_us: int | None,
    names: Sequence[str] | None,
    cursor: tuple[int, int] | None,
    limit: int,
) -> list[Any]:
    """Bind values for ``_page_sql``; open bounds become int64 sentinels.

    With no cursor yet (the first page), the cursor is seeded with ``(start_us, 0)``,
    which, since seq >= 1, selects exactly the rows with ``ts_us >= start_us``.
    """
    cursor_ts, cursor_seq = (
        cursor if cursor is not None else (_I64_MIN if start_us is None else start_us, 0)
    )
    filter_params: list[Any] = [
        hwm,
        after_seq,
        _I64_MAX if end_us is None else end_us,
        cursor_ts,
        cursor_seq,
    ]
    params: list[Any] = []
    if names is None:
        params.extend(filter_params)
    else:
        for name in names:
            params.append(name)
            params.extend(filter_params)
    params.append(limit)
    return params


@dataclass(frozen=True, slots=True)
class WrittenStats:
    """Rows inserted for one event type by one store instance, and their ``len(body)`` sum."""

    events: int
    body_chars: int


@dataclass(frozen=True)
class _WriteResult:
    seqs: list[int]
    conflicts: list[tuple[UUID, int]]
    inserted: list[tuple[str, int]]
    """(type, len(body)) of each row actually inserted."""


def _uuid_text(value: UUID | None) -> str | None:
    return None if value is None else str(value)


class _Db:
    """Connection-owning logic. Every method runs on the store's dedicated thread."""

    def __init__(self, path: Path, clock: Clock) -> None:
        self._path = path
        self._clock = clock
        self._con: sqlite3.Connection | None = None

    @property
    def con(self) -> sqlite3.Connection:
        if self._con is None:
            raise RuntimeError("SQLite connection is not open")
        return self._con

    def open(self) -> None:
        con = sqlite3.connect(self._path, isolation_level=None)
        self._con = con
        try:
            mode = con.execute("PRAGMA journal_mode=WAL").fetchone()
            if mode is None or str(mode[0]).lower() != "wal":
                raise StoreFormatError(f"could not enable WAL mode on {self._path}")
            con.execute("BEGIN IMMEDIATE")
            try:
                for statement in _SCHEMA:
                    con.execute(statement)
                con.execute(
                    "INSERT OR IGNORE INTO meta (key, value) VALUES (?, ?)",
                    ("store_format_version", STORE_FORMAT_VERSION),
                )
                row = con.execute(
                    "SELECT value FROM meta WHERE key = ?", ("store_format_version",)
                ).fetchone()
                version = None if row is None else str(row[0])
                if version != STORE_FORMAT_VERSION:
                    raise StoreFormatError(
                        f"unsupported store_format_version {version!r} in {self._path}"
                        f" (expected {STORE_FORMAT_VERSION!r})"
                    )
                con.execute("COMMIT")
            except BaseException:
                if con.in_transaction:
                    con.execute("ROLLBACK")
                raise
        except BaseException:
            self.close()
            raise

    def close(self) -> None:
        if self._con is not None:
            con, self._con = self._con, None
            con.close()

    def last_seq(self) -> int:
        row = self.con.execute("SELECT COALESCE(MAX(seq), 0) FROM events").fetchone()
        return 0 if row is None else int(row[0])

    def append_many(self, events: Sequence[EventBase]) -> _WriteResult:
        con = self.con
        seqs: list[int] = []
        conflicts: list[tuple[UUID, int]] = []
        inserted: list[tuple[str, int]] = []
        con.execute("BEGIN IMMEDIATE")
        try:
            for event in events:
                body = dump_event(event)
                existing = con.execute(
                    "SELECT seq, body FROM events WHERE event_id = ?", (str(event.event_id),)
                ).fetchone()
                if existing is not None:
                    seq = int(existing[0])
                    if str(existing[1]) != body:
                        conflicts.append((event.event_id, seq))
                    seqs.append(seq)
                    continue
                cursor = con.execute(
                    _INSERT,
                    (
                        str(event.event_id),
                        event.type,
                        to_us(event.ts),
                        to_us(self._clock.now()),
                        str(event.source),
                        event.schema_version,
                        _uuid_text(event.correlation_id),
                        _uuid_text(event.causation_id),
                        body,
                    ),
                )
                seq = cursor.lastrowid
                if seq is None:
                    raise RuntimeError("SQLite returned no rowid for an insert")
                seqs.append(seq)
                inserted.append((event.type, len(body)))
            con.execute("COMMIT")
        except BaseException:
            if con.in_transaction:
                con.execute("ROLLBACK")
            raise
        return _WriteResult(seqs=seqs, conflicts=conflicts, inserted=inserted)

    def fetch_page(
        self,
        *,
        hwm: int,
        after_seq: int,
        start_us: int | None,
        end_us: int | None,
        names: Sequence[str] | None,
        cursor: tuple[int, int] | None,
        limit: int,
    ) -> list[_Row]:
        sql = _page_sql(0 if names is None else len(names))
        params = _page_params(
            hwm=hwm,
            after_seq=after_seq,
            start_us=start_us,
            end_us=end_us,
            names=names,
            cursor=cursor,
            limit=limit,
        )
        rows = self.con.execute(sql, params).fetchall()
        return [(int(r[0]), int(r[1]), str(r[2]), int(r[3])) for r in rows]


class SqliteEventStore:
    """Append-only event store in a single SQLite file. Build with ``await open(...)``.

    Thread safety: the injected ``Clock``'s ``now()`` is called on the store's worker
    thread (once per inserted row, to stamp ``recorded_at``), not on the event loop
    thread. The clock must therefore be safe to call from another thread.
    """

    def __init__(self, db: _Db, executor: ThreadPoolExecutor) -> None:
        self._db = db
        self._executor = executor
        self._conflicts = 0
        self._written: dict[str, WrittenStats] = {}
        self._closed = False

    @classmethod
    async def open(cls, path: Path | str, *, clock: Clock) -> SqliteEventStore:
        executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="polymake-store")
        db = _Db(Path(path), clock)
        try:
            await asyncio.get_running_loop().run_in_executor(executor, db.open)
        except BaseException:
            executor.shutdown(wait=True)
            raise
        return cls(db, executor)

    async def _run(self, fn: Callable[[], _T]) -> _T:
        if self._closed:
            raise RuntimeError("SqliteEventStore is closed")
        return await asyncio.get_running_loop().run_in_executor(self._executor, fn)

    @property
    def duplicate_conflicts(self) -> int:
        return self._conflicts

    @property
    def written_by_type(self) -> Mapping[str, WrittenStats]:
        """Read-only snapshot: rows this instance inserted since ``open``, by event type.

        Duplicates, conflicts and rolled-back batches are not counted (RN6).
        """
        return MappingProxyType(dict(self._written))

    async def append(self, event: EventBase) -> int:
        (seq,) = await self.append_many([event])
        return seq

    async def append_many(self, events: Sequence[EventBase]) -> list[int]:
        batch = list(events)
        if self._closed:
            raise RuntimeError("SqliteEventStore is closed")
        if not batch:
            return []
        check_registered(batch)
        result = await self._run(lambda: self._db.append_many(batch))
        for event_id, seq in result.conflicts:
            self._conflicts += 1
            log_conflict(event_id, seq)
        for type_name, chars in result.inserted:
            old = self._written.get(type_name, WrittenStats(events=0, body_chars=0))
            self._written[type_name] = WrittenStats(old.events + 1, old.body_chars + chars)
        return result.seqs

    def replay(
        self,
        *,
        start: datetime | None = None,
        end: datetime | None = None,
        types: Sequence[type[EventBase]] | None = None,
        after_seq: int = 0,
        batch_size: int = 1000,
    ) -> AsyncIterator[StoredEvent]:
        if self._closed:
            raise RuntimeError("SqliteEventStore is closed")
        start = utc_bound(start, "start")
        end = utc_bound(end, "end")
        check_batch_size(batch_size)
        names = type_names(types)
        return self._replay(
            after_seq=after_seq,
            start_us=None if start is None else to_us(start),
            end_us=None if end is None else to_us(end),
            names=None if names is None else sorted(names),
            batch_size=batch_size,
        )

    async def _replay(
        self,
        *,
        after_seq: int,
        start_us: int | None,
        end_us: int | None,
        names: list[str] | None,
        batch_size: int,
    ) -> AsyncIterator[StoredEvent]:
        if names is not None and not names:
            return
        # Snapshot the high-water mark from the database when iteration starts, so
        # rows written by any connection before then are seen and later ones are not.
        hwm = await self._run(self._db.last_seq)
        cursor: tuple[int, int] | None = None
        while True:
            fetch = partial(
                self._db.fetch_page,
                hwm=hwm,
                after_seq=after_seq,
                start_us=start_us,
                end_us=end_us,
                names=names,
                cursor=cursor,
                limit=batch_size,
            )
            rows = await self._run(fetch)
            for seq, recorded_at_us, body, ts_us in rows:
                cursor = (ts_us, seq)
                # Decode on the loop thread, row by row, so rows before a bad one are
                # still yielded (S15.3).
                event = parse_event(body)
                yield StoredEvent(
                    seq=seq,
                    recorded_at=from_us(recorded_at_us),
                    event=cast("AnyEvent", event),
                )
            if len(rows) < batch_size:
                return

    async def last_seq(self) -> int:
        return await self._run(self._db.last_seq)

    async def close(self) -> None:
        if self._closed:
            return
        try:
            await self._run(self._db.close)
        finally:
            self._closed = True
            self._executor.shutdown(wait=True)
